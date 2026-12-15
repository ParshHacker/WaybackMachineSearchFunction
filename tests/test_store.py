"""Tests for pastsearch.store: SQLite + FTS5, the WARC day files, caches, queue, budgets."""

from __future__ import annotations

import gzip
import importlib.util
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest
from warcio.archiveiterator import ArchiveIterator

from pastsearch.config import Config
from pastsearch.models import Page
from pastsearch.store import QUEUE_STATES, Store, fts_query
from pastsearch.util import sha1_b32
from tests.helpers import DAY, FakeClock

FIXTURES = Path(__file__).parent / "fixtures"
TINY_WARC = FIXTURES / "tiny.warc.gz"


def html(title: str, body: str) -> bytes:
    return f"<html><head><title>{title}</title></head><body><p>{body}</p></body></html>".encode()


def add(
    store: Store,
    url: str,
    text: str,
    *,
    title: str | None = None,
    raw: bytes | None = None,
    capture_ts: str | None = None,
    dateline: str | None = None,
    source: str = "wayback",
    **kw: object,
) -> tuple[int, bool]:
    page = Page(
        url=url, host="", title=title, source=source, capture_ts=capture_ts, dateline=dateline
    )
    return store.add_page(page, text, raw=raw, **kw)  # type: ignore[arg-type]


def warc_dates(path: Path, offset: int) -> list[str]:
    """Every WARC-Date header of the record at ``offset`` (to prove there is exactly one)."""
    with open(path, "rb") as handle:
        handle.seek(offset)
        record = next(iter(ArchiveIterator(handle)))
        return [value for name, value in record.rec_headers.headers if name == "WARC-Date"]


# ----------------------------------------------------------------- schema


def test_schema_creation_is_idempotent(cfg: Config, clock: FakeClock) -> None:
    first = Store(cfg, clock=clock)
    page_id, created = add(first, "http://example.com/a", "kept across reopen", title="Kept")
    assert created
    first.close()
    first.close()  # closing twice is harmless

    second = Store(cfg, clock=clock)  # the schema runs again over the existing file
    try:
        page = second.get_page(page_id)
        assert page is not None and page.title == "Kept"
        assert [p.url for p in second.search_fts("reopen")] == ["http://example.com/a"]
        names = {
            row[0]
            for row in second._conn.execute(  # noqa: SLF001 - checking the schema itself
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger')"
            )
        }
        for table in ("pages", "pages_fts", "links", "cdx_cache", "queue", "budget", "meta"):
            assert table in names
        assert {"pages_fts_ai", "pages_fts_ad", "pages_fts_au"} <= names
        assert second.meta_get("schema_version") == 1
        mode = second._conn.execute("PRAGMA journal_mode").fetchone()[0]  # noqa: SLF001
        assert mode.lower() == "wal"
    finally:
        second.close()


def test_store_creates_its_folders(cfg: Config, clock: FakeClock) -> None:
    assert not cfg.data_root.exists()
    with Store(cfg, clock=clock):
        assert cfg.data_root.is_dir()
        assert cfg.warc_root.is_dir()
        assert cfg.db_path.is_file()


def test_pages_table_has_the_contract_columns(store: Store) -> None:
    columns = [row[1] for row in store._conn.execute("PRAGMA table_info(pages)")]  # noqa: SLF001
    assert columns == [
        "id", "url", "url_key", "host", "title", "text", "capture_ts", "dateline", "date_basis",
        "digest", "source", "warc_path", "warc_offset", "question", "added_at", "depth", "seeded",
        "useful", "origin_replay_url",
    ]  # fmt: skip


# ------------------------------------------------------------ WARC round trip


def test_add_page_round_trip_through_the_warc(store: Store, cfg: Config) -> None:
    raw = html("Netscape memories", "I installed Netscape Navigator from a floppy disk.")
    question = "Qué pensaban de Netscape?\r\nX-Injected: no"
    page = Page(
        url="http://www.Example.com/2009/netscape.html",
        host="",
        title="Netscape memories",
        source="wayback",
        capture_ts="20090415123000",
        dateline="2009-04-01",
        replay_url="https://web.archive.org/web/20090415123000/http://www.example.com/2009/netscape.html",
    )
    headers = [
        ("Content-Type", "text/html; charset=utf-8"),
        ("Content-Encoding", "gzip"),
        ("Transfer-Encoding", "chunked"),
        ("Content-Length", "12"),
        ("Last-Modified", "Wed, 01 Apr 2009 08:00:00 GMT"),
    ]
    page_id, created = store.add_page(
        page,
        "I installed Netscape Navigator from a floppy disk.",
        raw=raw,
        http_status=200,
        http_headers=headers,
        question=question,
        depth=1,
        useful=0.8,
    )
    assert created

    row = store._conn.execute(  # noqa: SLF001
        "SELECT * FROM pages WHERE id = ?", (page_id,)
    ).fetchone()
    # The day file is the UTC day of writing (the fake clock), not the capture day.
    assert row["warc_path"] == "wayback/2026/03/01.warc.gz"
    assert (cfg.warc_root / "wayback" / "2026" / "03" / "01.warc.gz").is_file()
    assert row["capture_ts"] == "2009-04-15T12:30:00Z"
    assert row["dateline"] == "2009-04-01"
    assert row["date_basis"] == "dateline"
    assert row["digest"] == sha1_b32(raw)
    assert row["url_key"] == "com,example)/2009/netscape.html"
    assert row["host"] == "example.com"
    assert row["depth"] == 1 and row["useful"] == pytest.approx(0.8) and row["seeded"] == 0
    assert row["question"] == "Qué pensaban de Netscape? X-Injected: no"
    assert row["origin_replay_url"] == page.replay_url

    record = store.read_warc_record(row["warc_path"], row["warc_offset"])
    assert record["body"] == raw
    assert record["status"] == 200
    wh = record["warc_headers"]
    assert wh["WARC-Type"] == "response"
    assert wh["WARC-Target-URI"] == page.url  # the original URL, untouched
    assert wh["WARC-Date"] == "2009-04-15T12:30:00Z"  # the capture, not the day of writing
    assert wh["WARC-Payload-Digest"] == "sha1:" + sha1_b32(raw)
    assert wh["X-Pastsearch-Question"] == "Qué pensaban de Netscape? X-Injected: no"
    assert "X-Injected" not in wh  # a newline in the question cannot forge a header
    assert wh["X-Pastsearch-Source"] == "wayback"
    assert wh["X-Pastsearch-Origin-Replay-URL"] == page.replay_url
    names = [name.lower() for name, _ in record["http_headers"]]
    assert "content-type" in names and "last-modified" in names
    for dropped in ("content-encoding", "transfer-encoding", "content-length"):
        assert dropped not in names

    absolute = cfg.warc_root / row["warc_path"]
    assert warc_dates(absolute, row["warc_offset"]) == ["2009-04-15T12:30:00Z"]

    back = store.get_page(page_id)
    assert back is not None
    assert back.url == page.url and back.source == "wayback" and back.title == page.title
    assert back.capture_ts == "2009-04-15T12:30:00Z" and back.dateline == "2009-04-01"
    assert back.replay_url == page.replay_url  # no pywb configured
    assert back.digest == sha1_b32(raw)
    assert store.get_text(page_id) == "I installed Netscape Navigator from a floppy disk."
    assert store.has_digest(sha1_b32(raw))
    assert store.has_digest("sha1:" + sha1_b32(raw).lower())
    assert not store.has_digest("AAAA") and not store.has_digest(None)
    assert store.get_page(9999) is None and store.get_text(9999) == ""


def test_raw_without_capture_time_is_captured_now(store: Store) -> None:
    raw = html("Live", "a page fetched from the live web today")
    page_id, _ = add(store, "https://live.example.com/", "today", raw=raw, source="live")
    page = store.get_page(page_id)
    assert page is not None
    assert page.capture_ts == "2026-03-01T12:00:00Z"
    assert page.date_basis == "capture"
    row = store._conn.execute("SELECT * FROM pages WHERE id = ?", (page_id,)).fetchone()  # noqa: SLF001
    assert row["warc_path"] == "live/2026/03/01.warc.gz"
    record = store.read_warc_record(row["warc_path"], row["warc_offset"])
    assert record["warc_headers"]["WARC-Date"] == "2026-03-01T12:00:00Z"


def test_text_only_page_has_no_warc_record(store: Store, cfg: Config) -> None:
    page_id, created = add(store, "http://example.com/t", "just text", capture_ts="2009-01-02")
    assert created
    row = store._conn.execute("SELECT * FROM pages WHERE id = ?", (page_id,)).fetchone()  # noqa: SLF001
    assert row["warc_path"] is None and row["warc_offset"] is None
    assert row["digest"] == sha1_b32(b"just text")
    assert row["capture_ts"] == "2009-01-02T00:00:00Z"
    assert list(cfg.warc_root.rglob("*.warc.gz")) == []


def test_given_digest_is_kept_and_unreadable_dates_are_dropped(store: Store) -> None:
    page = Page(
        url="http://example.com/d",
        host="",
        digest="sha1:abcdefghijklmnopqrstuvwxyz234567",
        capture_ts="not a date",
        dateline="sometime",
        date_basis="dateline",
    )
    page_id, _ = store.add_page(page, "text")
    back = store.get_page(page_id)
    assert back is not None
    assert back.digest == "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
    assert back.capture_ts is None and back.dateline is None
    assert back.date_basis == "unknown"  # the claimed basis had no date behind it


def test_duplicate_digest_returns_existing_id_and_writes_nothing(store: Store, cfg: Config) -> None:
    raw = html("Same", "identical payload")
    first_id, created = add(store, "http://example.com/one", "identical payload", raw=raw)
    assert created
    day_file = cfg.warc_root / "wayback" / "2026" / "03" / "01.warc.gz"
    size = day_file.stat().st_size

    second_id, created_again = add(
        store, "http://mirror.example.net/copy", "identical payload", raw=raw,
        outlinks=["http://new.example.org/"], question="another question",
    )  # fmt: skip
    assert (second_id, created_again) == (first_id, False)
    assert day_file.stat().st_size == size  # no second WARC record
    assert store.stats()["pages"] == 1
    assert store.links_for(first_id) == []  # nothing from the second call was written
    assert store.has_digest(sha1_b32(raw))


def test_two_records_in_one_day_file_are_both_readable(store: Store, cfg: Config) -> None:
    raw_a = html("A", "first page body")
    raw_b = html("B", "second page body")
    id_a, _ = add(
        store, "http://a.example.com/", "first", raw=raw_a, capture_ts="2008-01-01T00:00:00Z"
    )
    id_b, _ = add(
        store, "http://b.example.com/", "second", raw=raw_b, capture_ts="2009-02-02T02:02:02Z"
    )
    rows = {
        r["id"]: r
        for r in store._conn.execute("SELECT id, warc_path, warc_offset FROM pages")  # noqa: SLF001
    }
    assert rows[id_a]["warc_path"] == rows[id_b]["warc_path"]
    # A warcinfo record opens the file, so even the first response is past offset 0.
    assert rows[id_b]["warc_offset"] > rows[id_a]["warc_offset"] > 0

    rec_a = store.read_warc_record(rows[id_a]["warc_path"], rows[id_a]["warc_offset"])
    rec_b = store.read_warc_record(rows[id_b]["warc_path"], rows[id_b]["warc_offset"])
    assert (
        rec_a["body"] == raw_a
        and rec_a["warc_headers"]["WARC-Target-URI"] == "http://a.example.com/"
    )
    assert rec_b["body"] == raw_b and rec_b["warc_headers"]["WARC-Date"] == "2009-02-02T02:02:02Z"

    # warcio can walk the whole day file, and its offsets agree with ours.
    day_file = cfg.warc_root / rows[id_a]["warc_path"]
    seen = []
    with open(day_file, "rb") as handle:
        iterator = ArchiveIterator(handle)
        for record in iterator:
            seen.append((record.rec_type, iterator.get_record_offset()))
            if record.rec_type == "response":
                record.content_stream().read()
    assert seen == [
        ("warcinfo", 0),
        ("response", rows[id_a]["warc_offset"]),
        ("response", rows[id_b]["warc_offset"]),
    ]
    # Each record is its own gzip member, so the file is a valid multi-member gzip.
    assert b"first page body" in gzip.decompress(day_file.read_bytes())


def test_a_new_utc_day_starts_a_new_file(store: Store, clock: FakeClock, cfg: Config) -> None:
    add(store, "http://example.com/1", "one", raw=b"<p>one</p>")
    clock.advance(DAY)
    add(store, "http://example.com/2", "two", raw=b"<p>two</p>", source="commoncrawl")
    files = sorted(
        p.relative_to(cfg.warc_root).as_posix() for p in cfg.warc_root.rglob("*.warc.gz")
    )
    assert files == ["commoncrawl/2026/03/02.warc.gz", "wayback/2026/03/01.warc.gz"]


def test_failed_database_write_leaves_no_warc_record(
    store: Store, cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    add(store, "http://example.com/ok", "fine", raw=b"<p>fine</p>")
    day_file = cfg.warc_root / "wayback" / "2026" / "03" / "01.warc.gz"
    size = day_file.stat().st_size

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(store, "_insert_links", boom)
    with pytest.raises(RuntimeError):
        add(store, "http://example.com/bad", "bad", raw=b"<p>bad</p>")
    assert day_file.stat().st_size == size  # the appended record was cut off again
    assert store.stats()["pages"] == 1
    assert not store.has_digest(sha1_b32(b"<p>bad</p>"))


def test_read_warc_record_refuses_paths_outside_the_root(store: Store) -> None:
    with pytest.raises(ValueError):
        store.read_warc_record("../../outside.warc.gz", 0)


# ------------------------------------------------------------------ fixture


def _load_generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("make_tiny_warc", FIXTURES / "make_tiny_warc.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_fixture_warc_is_readable(store: Store) -> None:
    generator = _load_generator()
    with open(TINY_WARC, "rb") as handle:
        iterator = ArchiveIterator(handle)
        found = []
        for record in iterator:
            found.append((record.rec_type, iterator.get_record_offset()))
            record.content_stream().read()
    assert [kind for kind, _ in found] == ["warcinfo", "response", "response"]

    blog = store.read_warc_record(TINY_WARC, found[1][1])  # an absolute path is read as is
    assert blog["status"] == 200
    assert blog["body"] == generator.BLOG_HTML
    assert blog["warc_headers"]["WARC-Target-URI"] == generator.BLOG_URL
    assert blog["warc_headers"]["WARC-Date"] == generator.BLOG_DATE
    assert blog["warc_headers"]["X-Pastsearch-Question"] == generator.BLOG_QUESTION
    assert blog["warc_headers"]["WARC-Payload-Digest"] == "sha1:" + sha1_b32(generator.BLOG_HTML)
    assert warc_dates(TINY_WARC, found[1][1]) == [generator.BLOG_DATE]

    home = store.read_warc_record(TINY_WARC, found[2][1])
    assert home["body"] == generator.HOME_HTML
    assert home["warc_headers"]["WARC-Date"] == generator.HOME_DATE

    with pytest.raises(ValueError):
        store.read_warc_record(TINY_WARC, TINY_WARC.stat().st_size)  # past the last record


def test_fixture_matches_its_generator(tmp_path: Path) -> None:
    generator = _load_generator()
    fresh = tmp_path / "fresh.warc.gz"
    offsets = generator.build(fresh)
    assert offsets[0] == 0 and len(offsets) == 3
    # Compare decompressed bytes: the gzip header's OS byte differs between systems.
    assert gzip.decompress(fresh.read_bytes()) == gzip.decompress(TINY_WARC.read_bytes())


# ---------------------------------------------------------------------- FTS


@pytest.fixture
def corpus(store: Store) -> dict[str, int]:
    ids = {}
    ids["both"], _ = add(
        store, "http://zebra.example.com/quantum", "A zebra explains quantum physics to a horse.",
        title="Zebra quantum", capture_ts="2015-06-01T00:00:00Z", dateline="2009-05-01",
    )  # fmt: skip
    ids["zebra"], _ = add(
        store, "http://zoo.example.com/", "Notes from the zoo: the zebra paddock was busy today.",
        capture_ts="2009-06-01T08:00:00Z",
    )  # fmt: skip
    ids["quantum"], _ = add(
        store, "http://physics.example.org/", "Quantum computing will change everything, they said.",
        capture_ts="2012-03-03T00:00:00Z", dateline="2012-03-01",
    )  # fmt: skip
    ids["late_day"], _ = add(
        store, "http://late.example.net/", "A zebra seen late in the evening.",
        capture_ts="2009-12-31T23:30:00Z",
    )  # fmt: skip
    ids["undated"], _ = add(store, "http://undated.example.net/", "An undated zebra page.")
    return ids


def test_fts_finds_pages_with_snippet_and_relevance(store: Store, corpus: dict[str, int]) -> None:
    hits = store.search_fts("zebra quantum")
    urls = [h.url for h in hits]
    assert urls[0] == "http://zebra.example.com/quantum"  # both words beat one word
    assert set(urls) == {
        "http://zebra.example.com/quantum",
        "http://zoo.example.com/",
        "http://physics.example.org/",
        "http://late.example.net/",
        "http://undated.example.net/",
    }  # OR semantics
    relevances = [h.relevance for h in hits]
    assert all(r is not None and r > 0 for r in relevances)
    assert relevances == sorted(relevances, reverse=True)  # type: ignore[type-var]
    zoo = next(h for h in hits if h.url == "http://zoo.example.com/")
    assert zoo.snippet is not None and "zebra" in zoo.snippet
    assert zoo.source == "wayback" and zoo.host == "zoo.example.com"
    assert store.search_fts("zebra", limit=2) == store.search_fts("zebra")[:2]
    assert store.search_fts("zebra", limit=0) == []


def test_fts_stems_and_folds_case(store: Store, corpus: dict[str, int]) -> None:
    assert [h.url for h in store.search_fts("ZEBRAS")]  # porter stemming: zebras -> zebra
    assert store.search_fts("giraffe") == []


@pytest.mark.parametrize(
    "hostile",
    [
        '"', '""', '"unclosed zebra', "(", ")", "(zebra", "zebra)", "AND", "OR", "NOT", "NEAR",
        "zebra AND", "OR zebra", "NEAR(zebra quantum, 2)", "*", "zebra*", "*zebra", "title:zebra",
        "-zebra", "^zebra", "zebra + quantum", "{title text}: zebra", "'", "\\", ";", "--", "",
        "   ", "\x00", "zebra\x00quantum", "😀 zebra", "a" * 5000, " ".join(["zebra"] * 500),
    ],
)  # fmt: skip
def test_fts_survives_hostile_queries(store: Store, corpus: dict[str, int], hostile: str) -> None:
    hits = store.search_fts(hostile)
    assert isinstance(hits, list)
    if "zebra" in hostile.lower():
        assert "http://zoo.example.com/" in [h.url for h in hits]


def test_fts_query_quotes_every_token() -> None:
    assert fts_query('zebra "AND" (quantum) NEAR*') == '"zebra" OR "and" OR "quantum" OR "near"'
    assert fts_query("") == "" and fts_query(None) == "" and fts_query('()*"') == ""
    assert fts_query("Zebra zebra ZEBRA") == '"zebra"'


def test_fts_date_window_uses_dateline_then_capture(store: Store, corpus: dict[str, int]) -> None:
    def urls(**window: object) -> set[str]:
        return {h.url for h in store.search_fts("zebra quantum", **window)}  # type: ignore[arg-type]

    in_2009 = urls(date_from="2009-01-01", date_to="2009-12-31")
    # dateline 2009-05-01 (captured 2015) is in; capture 2009-06-01 is in; the
    # 23:30 capture on the last day is in (date_to covers the whole day);
    # dateline 2012 is out; the undated page is out.
    assert in_2009 == {
        "http://zebra.example.com/quantum",
        "http://zoo.example.com/",
        "http://late.example.net/",
    }
    assert urls(date_from="2009", date_to="2009") == in_2009
    assert urls(date_from="20090501", date_to="20090501") == {"http://zebra.example.com/quantum"}
    assert urls(date_from="2012-01-01") == {"http://physics.example.org/"}
    assert urls(date_to="2009-05-31") == {"http://zebra.example.com/quantum"}
    assert urls(date_from="2010-01-01", date_to="2011-12-31") == set()
    assert urls(date_from="last spring") == set()  # an unreadable bound matches nothing
    assert "http://undated.example.net/" in urls(date_from="", date_to=None)  # blank = open


# ------------------------------------------------------------- find_capture


def test_find_capture_picks_the_nearest_or_the_newest(store: Store) -> None:
    for ts, body in [("2005-01-01", "v1"), ("2009-06-01", "v2"), ("2012-01-01", "v3")]:
        add(store, "http://www.example.com/page", body, raw=body.encode(), capture_ts=ts)
    add(store, "http://other.example.com/page", "other", capture_ts="2009-06-01")

    def text_of(page: Page | None) -> str:
        assert page is not None
        return {"2005": "v1", "2009": "v2", "2012": "v3"}[page.capture_ts[:4]]  # type: ignore[index]

    # http, https, www, case and a trailing slash all name the same page.
    assert text_of(store.find_capture("https://EXAMPLE.com/page/")) == "v3"
    assert text_of(store.find_capture("http://example.com/page", "2008-01-01")) == "v2"
    assert text_of(store.find_capture("http://example.com/page", "20060101")) == "v1"
    assert text_of(store.find_capture("http://example.com/page", "2030")) == "v3"
    assert text_of(store.find_capture("http://example.com/page", "garbage")) == "v3"
    assert store.find_capture("http://example.com/missing") is None
    assert store.find_capture("") is None


# -------------------------------------------------------------------- cache


def test_cdx_cache_honours_the_ttl(store: Store, clock: FakeClock) -> None:
    key = "cdx?url=example.com&from=2009&to=2010&matchType=exact"
    assert store.cache_get(key, 7) is None
    rows = [["timestamp", "original"], ["20090101000000", "http://example.com/"]]
    store.cache_put(key, rows)
    assert store.cache_get(key, 7) == rows
    clock.advance(6.9 * DAY)
    assert store.cache_get(key, 7) == rows
    clock.advance(0.2 * DAY)
    assert store.cache_get(key, 7) is None  # expired is missing
    assert store.cache_get(key, 30) == rows  # a longer TTL still accepts it
    store.cache_put(key, {"fresh": True})  # refreshing restarts the clock
    assert store.cache_get(key, 7) == {"fresh": True}
    assert store.stats()["cache_rows"] == 1


# -------------------------------------------------------------------- queue


def test_queue_ordering_scores_states_and_counts(store: Store, clock: FakeClock) -> None:
    assert store.enqueue("http://a.example.com/", reason="outlink", score=0.5, depth=1)
    clock.advance(10)
    assert store.enqueue("http://b.example.com/", reason="wishlist", score=1.0, depth=0)
    clock.advance(10)
    assert store.enqueue(
        "http://c.example.com/", reason="outlink", score=0.5, depth=1, when_ts="2009-05-01",
        question="netscape",
    )  # fmt: skip
    order = [row["url"] for row in store.next_queued(10)]
    assert order == ["http://b.example.com/", "http://a.example.com/", "http://c.example.com/"]
    first = store.next_queued()[0]
    assert first["url"] == "http://b.example.com/" and first["state"] == "queued"
    assert first["host"] == "b.example.com" and first["reason"] == "wishlist"
    c_row = store.next_queued(10)[2]
    assert c_row["when_ts"] == "2009-05-01T00:00:00Z" and c_row["question"] == "netscape"

    # Known URL: False. A lower score never lowers; a higher one raises it.
    assert not store.enqueue("http://c.example.com/", reason="outlink", score=0.25, depth=2)
    assert store.next_queued(10)[2]["score"] == pytest.approx(0.5)
    assert not store.enqueue("http://c.example.com/", reason="host", score=0.8, depth=0)
    order = [(row["url"], row["score"], row["reason"]) for row in store.next_queued(10)]
    assert order == [
        ("http://b.example.com/", 1.0, "wishlist"),
        ("http://c.example.com/", 0.8, "host"),
        ("http://a.example.com/", 0.5, "outlink"),
    ]

    store.mark_queue("http://b.example.com/", "done")
    store.mark_queue("http://c.example.com/", "failed", note="404 and no capture")
    assert [row["url"] for row in store.next_queued(10)] == ["http://a.example.com/"]
    # A URL that is no longer waiting is not revived or re-scored.
    assert not store.enqueue("http://b.example.com/", reason="wishlist", score=2.0, depth=0)
    assert store.queue_counts() == {"queued": 1, "done": 1, "alive": 0, "failed": 1, "skipped": 0}
    assert set(store.queue_counts()) == set(QUEUE_STATES)

    store.mark_queue("http://a.example.com/", "alive")
    store.mark_queue("http://nowhere.example.com/", "skipped")  # unknown URL: ignored
    assert store.queue_counts()["alive"] == 1 and store.queue_counts()["skipped"] == 0
    assert store.next_queued(10) == []
    with pytest.raises(ValueError):
        store.mark_queue("http://a.example.com/", "exploded")
    with pytest.raises(ValueError):
        store.enqueue("http://d.example.com/", reason="x", score=0.1, depth=0, when_ts="whenever")
    with pytest.raises(ValueError):
        store.enqueue("  ", reason="x", score=0.1, depth=0)


# ------------------------------------------------------------------- budget


def test_budget_is_per_utc_day_and_never_negative(cfg: Config, clock: FakeClock) -> None:
    clock.now = datetime(2026, 3, 1, 23, 59, 58, tzinfo=UTC).timestamp()
    with Store(cfg, clock=clock) as store:
        full = {"cdx_rows": cfg.daily_cdx_rows, "fetches": cfg.daily_fetches}
        assert store.budget_remaining() == full
        store.budget_spend(cdx_rows=150, fetches=3)
        store.budget_spend(fetches=2)
        assert store.budget_remaining() == {
            "cdx_rows": cfg.daily_cdx_rows - 150,
            "fetches": cfg.daily_fetches - 5,
        }
        assert store.budget_remaining("2026-03-01") == store.budget_remaining()
        clock.advance(4)  # 00:00:02 on the next UTC day
        assert store.budget_remaining() == full
        assert store.budget_remaining(day="2026-03-01")["fetches"] == cfg.daily_fetches - 5

        store.budget_spend(cdx_rows=cfg.daily_cdx_rows + 999, fetches=cfg.daily_fetches * 3)
        assert store.budget_remaining() == {"cdx_rows": 0, "fetches": 0}
        store.budget_spend(cdx_rows=1, day="2026-01-15")
        assert store.budget_remaining("2026-01-15")["cdx_rows"] == cfg.daily_cdx_rows - 1
        with pytest.raises(ValueError):
            store.budget_spend(cdx_rows=-1)
        with pytest.raises(ValueError):
            store.budget_remaining("someday")


def test_host_fetches_today(store: Store, clock: FakeClock) -> None:
    add(store, "http://www.blog.example.com/1", "one", raw=b"1")
    add(store, "http://blog.example.com/2", "two", raw=b"2")
    add(store, "http://other.example.com/", "three", raw=b"3")
    assert store.host_fetches_today("blog.example.com") == 2
    assert store.host_fetches_today("https://www.blog.example.com/any") == 2
    assert store.host_fetches_today("other.example.com") == 1
    assert store.host_fetches_today("nobody.example.com") == 0
    assert store.host_fetches_today("") == 0
    clock.advance(DAY)
    assert store.host_fetches_today("blog.example.com") == 0
    add(store, "http://blog.example.com/3", "four", raw=b"4")
    assert store.host_fetches_today("blog.example.com") == 1


# ------------------------------------------------------- links, seeds, meta


def test_links_are_stored_by_kind_in_order(store: Store) -> None:
    page_id, _ = add(
        store, "http://blog.example.com/", "post",
        outlinks=["http://a.example.org/", "http://b.example.org/", "http://a.example.org/", " ", ""],
        blogroll=["http://friend.example.net/"],
    )  # fmt: skip
    assert store.links_for(page_id, "outlink") == ["http://a.example.org/", "http://b.example.org/"]
    assert store.links_for(page_id, "blogroll") == ["http://friend.example.net/"]
    assert store.links_for(page_id) == [
        "http://a.example.org/",
        "http://b.example.org/",
        "http://friend.example.net/",
    ]
    assert store.links_for(9999) == []
    with pytest.raises(ValueError):
        store.links_for(page_id, "sidebar")


def test_unseeded_pages_and_mark_seeded(store: Store) -> None:
    a, _ = add(store, "http://a.example.com/", "a", depth=0)
    b, _ = add(store, "http://www.b.example.com/", "b", depth=2)
    assert store.unseeded_pages(10) == [
        {"id": a, "url": "http://a.example.com/", "host": "a.example.com", "depth": 0},
        {"id": b, "url": "http://www.b.example.com/", "host": "b.example.com", "depth": 2},
    ]
    assert [p["id"] for p in store.unseeded_pages(1)] == [a]
    store.mark_seeded(a)
    assert [p["id"] for p in store.unseeded_pages(10)] == [b]
    store.mark_seeded(b)
    assert store.unseeded_pages(10) == []
    assert store.unseeded_pages(0) == []


def test_meta_round_trips_json_values(store: Store) -> None:
    assert store.meta_get("last_worker_run") is None
    assert store.meta_get("last_worker_run", "never") == "never"
    store.meta_set("last_worker_run", "2026-03-01T12:00:00Z")
    store.meta_set("counts", {"pages": 3, "hosts": ["a", "b"]})
    store.meta_set("count", 7)
    assert store.meta_get("last_worker_run") == "2026-03-01T12:00:00Z"
    assert store.meta_get("counts") == {"pages": 3, "hosts": ["a", "b"]}
    assert store.meta_get("count") == 7
    store.meta_set("count", 8)
    assert store.meta_get("count") == 8


def test_stats(store: Store) -> None:
    empty = store.stats()
    assert empty["pages"] == 0 and empty["hosts"] == 0 and empty["warc_bytes"] == 0
    assert empty["cache_rows"] == 0 and empty["db_bytes"] > 0
    assert empty["queue"] == dict.fromkeys(QUEUE_STATES, 0)

    add(store, "http://a.example.com/1", "one", raw=b"<p>one</p>")
    add(store, "http://www.a.example.com/2", "two", raw=b"<p>two</p>")
    add(store, "http://b.example.com/", "three")
    store.cache_put("k", [1])
    store.enqueue("http://c.example.com/", reason="model", score=0.5, depth=1)
    stats = store.stats()
    assert stats["pages"] == 3 and stats["hosts"] == 2
    assert stats["warc_bytes"] == sum(
        p.stat().st_size for p in store.cfg.warc_root.rglob("*.warc.gz")
    )
    assert stats["warc_bytes"] > 0
    assert stats["cache_rows"] == 1
    assert stats["queue"]["queued"] == 1


# --------------------------------------------------------------------- pywb


def test_replay_url_points_at_pywb_when_configured(tmp_path: Path, clock: FakeClock) -> None:
    cfg = Config(
        archive_root=tmp_path / "archive",
        pywb_url="http://pywb:8080/",
        pywb_collection="wayback",
    )
    origin = "https://web.archive.org/web/20090415123000/http://example.com/x"
    with Store(cfg, clock=clock) as store:
        page = Page(
            url="http://example.com/x", host="", capture_ts="2009-04-15T12:30:00Z",
            replay_url=origin,
        )  # fmt: skip
        stored_id, _ = store.add_page(page, "zebra text", raw=b"<p>zebra text</p>")
        assert store.get_page(stored_id).replay_url == (  # type: ignore[union-attr]
            "http://pywb:8080/wayback/20090415123000/http://example.com/x"
        )
        assert store.search_fts("zebra")[0].replay_url == (
            "http://pywb:8080/wayback/20090415123000/http://example.com/x"
        )
        found = store.find_capture("http://example.com/x")
        assert found is not None and found.replay_url.startswith("http://pywb:8080/wayback/")  # type: ignore[union-attr]

        # A page with no WARC record is not in pywb: it keeps the archive's own link.
        text_only, _ = store.add_page(
            Page(url="http://example.com/y", host="", replay_url=origin + "y"), "no raw"
        )
        assert store.get_page(text_only).replay_url == origin + "y"  # type: ignore[union-attr]

    with Store(Config(archive_root=tmp_path / "archive"), clock=clock) as plain:
        assert plain.get_page(stored_id).replay_url == origin  # type: ignore[union-attr]


# ------------------------------------------------------------ thread safety


def test_concurrent_adds_from_many_threads(store: Store, cfg: Config) -> None:
    threads_n, per_thread = 8, 12
    results: list[tuple[int, bool]] = []
    errors: list[BaseException] = []
    results_lock = threading.Lock()
    start = threading.Barrier(threads_n)

    def worker(n: int) -> None:
        try:
            start.wait()
            for i in range(per_thread):
                body = f"<p>thread {n} page {i} zebra</p>".encode()
                result = add(
                    store, f"http://t{n}.example.com/{i}", f"thread {n} page {i} zebra", raw=body,
                    outlinks=[f"http://out.example.org/{n}/{i}"], capture_ts="2009-01-01",
                )  # fmt: skip
                # Every thread also re-adds one shared payload: exactly one may win.
                shared = add(store, "http://shared.example.com/", "shared", raw=b"<p>shared</p>")
                with results_lock:
                    results.append(result)
                    results.append(shared)
                store.enqueue(f"http://q.example.com/{n}/{i}", reason="outlink", score=0.5, depth=1)
                store.budget_spend(fetches=1)
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(threads_n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []

    total = threads_n * per_thread
    created_ids = [page_id for page_id, created in results if created]
    assert len(created_ids) == total + 1  # every unique page once, the shared one once
    assert len(set(created_ids)) == len(created_ids)
    shared_ids = {page_id for page_id, _ in results} - set(created_ids)
    assert shared_ids == set()  # every duplicate add returned the winner's id
    assert store.stats()["pages"] == total + 1
    assert store.queue_counts()["queued"] == total
    assert store.budget_remaining()["fetches"] == cfg.daily_fetches - total

    rows = store._conn.execute("SELECT id, warc_path, warc_offset, url FROM pages").fetchall()  # noqa: SLF001
    for row in rows:
        record = store.read_warc_record(row["warc_path"], row["warc_offset"])
        assert record["warc_headers"]["WARC-Target-URI"] == row["url"]
    day_file = cfg.warc_root / "wayback" / "2026" / "03" / "01.warc.gz"
    with open(day_file, "rb") as handle:
        responses = sum(1 for r in ArchiveIterator(handle) if r.rec_type == "response")
    assert responses == total + 1  # no duplicate, torn or lost record
    assert len(store.search_fts("zebra", limit=1000)) == total


def test_store_survives_a_second_connection_writing(cfg: Config, clock: FakeClock) -> None:
    """Two Store objects on one file (as the server and the worker would be) share the digest guard."""
    with Store(cfg, clock=clock) as one, Store(cfg, clock=clock) as two:
        first = add(one, "http://example.com/", "same", raw=b"<p>same</p>")
        again = add(two, "http://example.com/", "same", raw=b"<p>same</p>")
        assert first[1] and again == (first[0], False)
        add(two, "http://example.com/other", "other", raw=b"<p>other</p>")
        rows = one._conn.execute("SELECT warc_path, warc_offset FROM pages ORDER BY id").fetchall()  # noqa: SLF001
        bodies = [one.read_warc_record(r[0], r[1])["body"] for r in rows]
        assert bodies == [b"<p>same</p>", b"<p>other</p>"]


def test_closed_store_refuses_work(cfg: Config, clock: FakeClock) -> None:
    store = Store(cfg, clock=clock)
    store.close()
    with pytest.raises(sqlite3.ProgrammingError):
        store.get_page(1)


def test_utc_day_follows_the_injected_clock(cfg: Config) -> None:
    fixed = FakeClock(datetime(1999, 12, 31, 23, 0, tzinfo=UTC).timestamp())
    with Store(cfg, clock=fixed) as store:
        add(store, "http://y2k.example.com/", "party", raw=b"<p>party</p>")
        assert store.host_fetches_today("y2k.example.com") == 1
        assert (cfg.warc_root / "wayback" / "1999" / "12" / "31.warc.gz").is_file()
        fixed.advance(timedelta(hours=2).total_seconds())
        assert store.host_fetches_today("y2k.example.com") == 0


def test_locate_leads_from_a_page_to_its_row_text_and_warc_record(store: Store) -> None:
    raw = html("Located", "a page found again by its digest")
    page_id, _ = add(store, "http://found.example.com/", "found by digest", raw=raw)
    text_id, _ = add(store, "http://found.example.com/text", "text only, no record")

    found = store.find_capture("http://found.example.com/")
    assert found is not None and found.digest is not None
    where = store.locate(found.digest)
    assert where == {
        "id": page_id,
        "warc_path": "wayback/2026/03/01.warc.gz",
        "warc_offset": where["warc_offset"],
    }
    assert isinstance(where["warc_offset"], int) and where["warc_offset"] > 0  # after the warcinfo
    assert store.get_text(where["id"]) == "found by digest"
    assert store.read_warc_record(where["warc_path"], where["warc_offset"])["body"] == raw

    assert store.locate(sha1_b32(b"text only, no record")) == {
        "id": text_id, "warc_path": None, "warc_offset": None,
    }  # fmt: skip
    assert store.locate("sha1:" + sha1_b32(raw).lower())["id"] == page_id  # type: ignore[index]
    assert store.locate("NOSUCHDIGEST") is None and store.locate(None) is None
