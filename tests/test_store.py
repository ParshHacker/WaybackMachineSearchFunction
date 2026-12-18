"""Tests for pastsearch.store: SQLite + FTS5, the WARC day files, caches, queue, budgets,
asks (questions kept out of WARC files), purge, the schema migrations (2 to 4, 3 to 4),
and the schema-4 additions: declared inputs, the answers log and the read helpers.

External WARC and ARC files indexed in place are tested in test_store_external.py.
"""

from __future__ import annotations

import gzip
import importlib.util
import math
import os
import re
import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest
from warcio.archiveiterator import ArchiveIterator

from pastsearch.config import Config
from pastsearch.models import Page
from pastsearch.store import (
    ANSWER_RETENTION_S,
    ARCHIVE_SOURCES,
    QUEUE_STATES,
    SCHEMA_VERSION,
    Store,
    fts_query,
)
from pastsearch.util import host_of, sha1_b32, to_iso, url_key
from tests.helpers import DAY, T0, FakeClock

FIXTURES = Path(__file__).parent / "fixtures"
TINY_WARC = FIXTURES / "tiny.warc.gz"
DEFAULT_CAPTURE = "2009-06-15T00:00:00Z"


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
    if raw is not None and capture_ts is None and source in ARCHIVE_SOURCES:
        # An archive capture always has a capture time (add_page refuses one
        # without); tests that do not care about it get a fixed one.
        capture_ts = DEFAULT_CAPTURE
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
        tables = (
            "pages", "pages_fts", "links", "cdx_cache", "queue", "budget", "meta", "captures",
            "host_fetches", "asks", "warc_roots", "inputs", "answers",
        )  # fmt: skip
        for table in tables:
            assert table in names
        assert {"pages_fts_ai", "pages_fts_ad", "pages_fts_au"} <= names
        assert second.meta_get("schema_version") == SCHEMA_VERSION == 4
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


# The columns of the pages table, in order (schema 4 adds input_id at the end).
PAGES_COLUMNS = [
    "id", "url", "url_key", "host", "title", "text", "capture_ts", "dateline", "date_basis",
    "digest", "source", "warc_path", "warc_offset", "question", "added_at", "depth", "seeded",
    "useful", "origin_replay_url", "ask_id", "input_id",
]  # fmt: skip


def test_pages_table_has_the_contract_columns(store: Store) -> None:
    columns = [row[1] for row in store._conn.execute("PRAGMA table_info(pages)")]  # noqa: SLF001
    assert columns == PAGES_COLUMNS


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
    # The question is not on the row: it is an ask the row points at.
    assert row["question"] is None
    ask = store.asks.get(row["ask_id"])
    assert ask is not None and ask["question"] == "Qué pensaban de Netscape? X-Injected: no"
    assert row["origin_replay_url"] == page.replay_url

    record = store.read_warc_record(row["warc_path"], row["warc_offset"])
    assert record["body"] == raw
    assert record["status"] == 200
    wh = record["warc_headers"]
    assert wh["WARC-Type"] == "response"
    assert wh["WARC-Target-URI"] == page.url  # the original URL, untouched
    assert wh["WARC-Date"] == "2009-04-15T12:30:00Z"  # the capture, not the day of writing
    assert wh["WARC-Payload-Digest"] == "sha1:" + sha1_b32(raw)
    assert "X-Pastsearch-Question" not in wh  # questions never reach a WARC file
    assert "X-Injected" not in wh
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
    assert row["digest"] is None  # no payload, so no payload digest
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
    assert store.links_for(first_id) == []  # no page row or links from the second call
    assert store.has_digest(sha1_b32(raw))
    # Only the sighting is kept: the same bytes were also at the mirror.
    mirror = store.find_capture("http://mirror.example.net/copy")
    assert mirror is not None and mirror.url == "http://mirror.example.net/copy"
    assert mirror.digest == sha1_b32(raw)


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

    # An absolute path is read when it lies under warc_root (or an external root).
    held = store.cfg.warc_root / "fixture" / TINY_WARC.name
    held.parent.mkdir(parents=True, exist_ok=True)
    held.write_bytes(TINY_WARC.read_bytes())
    blog = store.read_warc_record(held, found[1][1])
    assert blog["status"] == 200
    assert blog["body"] == generator.BLOG_HTML
    assert blog["warc_headers"]["WARC-Target-URI"] == generator.BLOG_URL
    assert blog["warc_headers"]["WARC-Date"] == generator.BLOG_DATE
    assert "X-Pastsearch-Question" not in blog["warc_headers"]
    assert blog["warc_headers"]["X-Pastsearch-Source"] == "wayback"
    assert blog["warc_headers"]["WARC-Payload-Digest"] == "sha1:" + sha1_b32(generator.BLOG_HTML)
    assert warc_dates(TINY_WARC, found[1][1]) == [generator.BLOG_DATE]

    home = store.read_warc_record(held, found[2][1])
    assert home["body"] == generator.HOME_HTML
    assert home["warc_headers"]["WARC-Date"] == generator.HOME_DATE

    with pytest.raises(ValueError):
        store.read_warc_record(held, held.stat().st_size)  # past the last record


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
        full = {
            "cdx_rows": cfg.daily_cdx_rows,
            "fetches": cfg.daily_fetches,
            "wayback_requests": cfg.daily_wayback_requests,
        }
        assert store.budget_remaining() == full
        store.budget_spend(cdx_rows=150, fetches=3)
        store.budget_spend(fetches=2, wayback_requests=7)
        store.budget_spend(wayback_requests=3)
        assert store.budget_remaining() == {
            "cdx_rows": cfg.daily_cdx_rows - 150,
            "fetches": cfg.daily_fetches - 5,
            "wayback_requests": cfg.daily_wayback_requests - 10,
        }
        assert store.budget_remaining("2026-03-01") == store.budget_remaining()
        clock.advance(4)  # 00:00:02 on the next UTC day
        assert store.budget_remaining() == full
        assert store.budget_remaining(day="2026-03-01")["fetches"] == cfg.daily_fetches - 5

        store.budget_spend(
            cdx_rows=cfg.daily_cdx_rows + 999,
            fetches=cfg.daily_fetches * 3,
            wayback_requests=cfg.daily_wayback_requests + 1,
        )
        assert store.budget_remaining() == {"cdx_rows": 0, "fetches": 0, "wayback_requests": 0}
        store.budget_spend(cdx_rows=1, day="2026-01-15")
        assert store.budget_remaining("2026-01-15")["cdx_rows"] == cfg.daily_cdx_rows - 1
        store.budget_spend(wayback_requests=4, day="2026-01-15")
        assert store.budget_remaining("2026-01-15")["wayback_requests"] == (
            cfg.daily_wayback_requests - 4
        )
        for bad in ({"cdx_rows": -1}, {"wayback_requests": -1}, {"fetches": 1.5},
                    {"wayback_requests": True}):  # fmt: skip
            with pytest.raises(ValueError):
                store.budget_spend(**bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            store.budget_remaining("someday")


def test_host_fetches_today(store: Store, clock: FakeClock) -> None:
    store.record_fetch("http://www.blog.example.com/1")
    store.record_fetch("http://blog.example.com/2")
    store.record_fetch("other.example.com")
    store.record_fetch("", 5)  # no host: nothing to count
    assert store.host_fetches_today("blog.example.com") == 2
    assert store.host_fetches_today("https://www.blog.example.com/any") == 2
    assert store.host_fetches_today("other.example.com") == 1
    assert store.host_fetches_today("nobody.example.com") == 0
    assert store.host_fetches_today("") == 0
    clock.advance(DAY)
    assert store.host_fetches_today("blog.example.com") == 0
    store.record_fetch("http://blog.example.com/3", 3)
    assert store.host_fetches_today("blog.example.com") == 3
    with pytest.raises(ValueError):
        store.record_fetch("blog.example.com", -1)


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
    shared_results: list[tuple[int, bool]] = []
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
                    shared_results.append(shared)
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
    shared_ids = {page_id for page_id, _ in shared_results}
    assert len(shared_ids) == 1  # every add of the shared payload returned one id...
    (shared_id,) = shared_ids
    shared_page = store.get_page(shared_id)
    assert shared_page is not None and shared_page.url == "http://shared.example.com/"  # ...its own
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
        store.record_fetch("http://y2k.example.com/")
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

    text_page = store.get_page(text_id)
    assert text_page is not None and text_page.digest is None  # no payload, no digest
    assert store.locate(None) is None
    assert store.locate(sha1_b32(b"text only, no record")) is None
    assert store.locate("sha1:" + sha1_b32(raw).lower())["id"] == page_id  # type: ignore[index]
    assert store.locate("NOSUCHDIGEST") is None and store.locate(None) is None


# ------------------------------------------- fixes from the adversarial review


DAY_FILE = Path("wayback") / "2026" / "03" / "01.warc.gz"


def _rows(store: Store) -> list[sqlite3.Row]:
    return store._conn.execute(  # noqa: SLF001
        "SELECT id, url, warc_path, warc_offset FROM pages ORDER BY id"
    ).fetchall()


def _walk(day_file: Path) -> list[tuple[str, str | None]]:
    """(type, target URI) of every record, read front to back as pywb's indexer does."""
    out = []
    with open(day_file, "rb") as handle:
        for record in ArchiveIterator(handle):
            out.append((record.rec_type, record.rec_headers.get_header("WARC-Target-URI")))
            record.content_stream().read()
    return out


def test_a_failed_append_is_undone_while_the_write_lock_is_held(
    store: Store, cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    add(store, "http://example.com/ok", "fine", raw=b"<p>fine</p>")
    size = (cfg.warc_root / DAY_FILE).stat().st_size
    seen: list[bool] = []
    undo = store._undo_append  # noqa: SLF001

    def watched(appended: object) -> None:
        seen.append(store._conn.in_transaction)  # noqa: SLF001 - BEGIN IMMEDIATE still held?
        undo(appended)  # type: ignore[arg-type]

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(store, "_undo_append", watched)
    monkeypatch.setattr(store, "_insert_links", boom)
    with pytest.raises(RuntimeError):
        add(store, "http://example.com/bad", "bad", raw=b"<p>bad</p>")
    assert seen == [True]  # no other process could append before the cut
    assert (cfg.warc_root / DAY_FILE).stat().st_size == size


class _CommitThenInterrupt:
    """A connection whose COMMIT succeeds and is then followed by a Ctrl-C."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def execute(self, sql: str, *args: object) -> sqlite3.Cursor:
        cursor = self._conn.execute(sql, *args)
        if sql == "COMMIT":
            raise KeyboardInterrupt
        return cursor

    def __getattr__(self, name: str) -> object:
        return getattr(self._conn, name)


def test_an_interrupt_after_commit_keeps_the_warc_record(store: Store) -> None:
    real = store._conn  # noqa: SLF001
    store._conn = _CommitThenInterrupt(real)  # type: ignore[assignment]  # noqa: SLF001
    try:
        with pytest.raises(KeyboardInterrupt):
            add(store, "http://example.com/kept", "kept", raw=b"<p>kept</p>")
    finally:
        store._conn = real  # noqa: SLF001
    (row,) = _rows(store)
    assert store.read_warc_record(row["warc_path"], row["warc_offset"])["body"] == b"<p>kept</p>"
    assert add(store, "http://example.com/kept", "kept", raw=b"<p>kept</p>") == (row["id"], False)


def test_the_first_failed_add_of_a_day_leaves_no_day_file(
    store: Store, cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(store, "_insert_links", boom)
    with pytest.raises(RuntimeError):
        add(store, "http://example.com/bad", "bad", raw=b"<p>bad</p>")
    assert not (cfg.warc_root / DAY_FILE).exists()
    monkeypatch.undo()
    page_id, _ = add(store, "http://example.com/good", "good", raw=b"<p>good</p>")
    assert _walk(cfg.warc_root / DAY_FILE) == [
        ("warcinfo", None),
        ("response", "http://example.com/good"),
    ]
    (row,) = _rows(store)
    assert store.read_warc_record(row["warc_path"], row["warc_offset"])["body"] == b"<p>good</p>"


def test_a_failed_write_of_the_record_cuts_the_file_back(
    store: Store, cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pastsearch.store as store_module

    add(store, "http://example.com/ok", "fine", raw=b"<p>fine</p>")
    size = (cfg.warc_root / DAY_FILE).stat().st_size

    def failing_fsync(fd: int) -> None:
        raise OSError("I/O error")

    monkeypatch.setattr(store_module.os, "fsync", failing_fsync)
    with pytest.raises(OSError):
        add(store, "http://example.com/bad", "bad", raw=b"<p>bad</p>")
    monkeypatch.undo()
    assert (cfg.warc_root / DAY_FILE).stat().st_size == size
    assert store.stats()["pages"] == 1


def test_a_torn_tail_is_cut_off_before_the_next_append(store: Store, cfg: Config) -> None:
    add(store, "http://example.com/first", "first", raw=b"<p>first</p>")
    day_file = cfg.warc_root / DAY_FILE
    good = day_file.stat().st_size
    # A kill during the write of the next record: the start of a gzip member, no end.
    whole = gzip.compress(b"WARC/1.0\r\nWARC-Type: response\r\n" + b"x" * 4000)
    with open(day_file, "ab") as handle:
        handle.write(whole[: len(whole) // 2])
    add(store, "http://example.com/second", "second", raw=b"<p>second</p>")
    rows = _rows(store)
    assert rows[1]["warc_offset"] == good  # written where the committed data ended
    assert _walk(day_file) == [
        ("warcinfo", None),
        ("response", "http://example.com/first"),
        ("response", "http://example.com/second"),
    ]


def test_a_torn_tail_of_an_older_store_is_found_by_reading_the_file(
    store: Store, cfg: Config
) -> None:
    add(store, "http://example.com/first", "first", raw=b"<p>first</p>")
    day_file = cfg.warc_root / DAY_FILE
    good = day_file.stat().st_size
    with store._tx() as conn:  # noqa: SLF001 - a store written before the length was kept
        conn.execute("DELETE FROM meta WHERE key LIKE 'warc_end:%'")
    with open(day_file, "ab") as handle:
        handle.write(b"\x1f\x8b\x08\x00garbage from a crash")
    add(store, "http://example.com/second", "second", raw=b"<p>second</p>")
    assert _rows(store)[1]["warc_offset"] == good
    assert [uri for _, uri in _walk(day_file)] == [
        None,
        "http://example.com/first",
        "http://example.com/second",
    ]


def test_an_archive_capture_without_a_capture_time_is_refused(store: Store, cfg: Config) -> None:
    for capture_ts in (None, "2009-02-30T00:00:00Z", "someday"):
        page = Page(url="http://example.com/", host="", source="wayback", capture_ts=capture_ts)
        with pytest.raises(ValueError, match="capture_ts"):
            store.add_page(page, "text", raw=b"<p>text</p>")
    assert store.stats()["pages"] == 0
    assert list(cfg.warc_root.rglob("*.warc.gz")) == []
    # A live fetch with no time is a capture of now, as before.
    live = Page(url="http://example.com/", host="", source="live")
    page_id, _ = store.add_page(live, "text", raw=b"<p>text</p>")
    assert store.get_page(page_id).capture_ts == "2026-03-01T12:00:00Z"  # type: ignore[union-attr]


def test_a_dateline_after_the_capture_is_dropped(store: Store) -> None:
    page_id, _ = add(
        store, "http://example.com/zebra", "zebra stripes", raw=b"<p>zebra</p>",
        capture_ts="20090101000000", dateline="2012-06-01",
    )  # fmt: skip
    page = store.get_page(page_id)
    assert page is not None and page.dateline is None and page.date_basis == "capture"
    assert store.search_fts("zebra", date_from="2012", date_to="2012") == []
    assert [p.url for p in store.search_fts("zebra", date_from="2009", date_to="2009")] == [
        "http://example.com/zebra"
    ]
    same_day, _ = add(
        store, "http://example.com/same-day", "posted and crawled", raw=b"<p>same day</p>",
        capture_ts="2009-01-01T08:00:00Z", dateline="2009-01-01",
    )  # fmt: skip
    assert store.get_page(same_day).dateline == "2009-01-01"  # type: ignore[union-attr]


def test_the_same_bytes_from_an_earlier_capture_are_remembered(store: Store) -> None:
    raw = html("Home", "Welcome to my homepage.")
    first = add(store, "http://example.com/", "Welcome to my homepage.", raw=raw,
                capture_ts="2012-01-01T00:00:00Z")  # fmt: skip
    again = add(store, "http://example.com/", "Welcome to my homepage.", raw=raw,
                capture_ts="2005-01-01T00:00:00Z")  # fmt: skip
    mirror = add(store, "http://mirror.example.org/", "Welcome to my homepage.", raw=raw,
                 capture_ts="2007-07-07T00:00:00Z", source="arquivo")  # fmt: skip
    assert first[1] and again == (first[0], False) and mirror == (first[0], False)
    assert store.stats()["pages"] == 1  # still one body, one WARC record

    found = store.find_capture("http://example.com/", "2005")
    assert found is not None and found.capture_ts == "2005-01-01T00:00:00Z"
    newest = store.find_capture("http://example.com/")
    assert newest is not None and newest.capture_ts == "2012-01-01T00:00:00Z"
    copy = store.find_capture("http://mirror.example.org/")
    assert copy is not None and copy.url == "http://mirror.example.org/"
    assert copy.source == "arquivo" and copy.capture_ts == "2007-07-07T00:00:00Z"

    hits = store.search_fts("homepage", date_from="2005", date_to="2005")
    assert [h.capture_ts for h in hits] == ["2005-01-01T00:00:00Z"]  # dated by its 2005 capture
    assert hits[0].url == "http://example.com/" and hits[0].date_basis == "capture"
    # Recording the same sighting twice changes nothing.
    add(store, "http://example.com/", "Welcome to my homepage.", raw=raw,
        capture_ts="2005-01-01T00:00:00Z")  # fmt: skip
    count = store._conn.execute("SELECT COUNT(*) FROM captures").fetchone()[0]  # noqa: SLF001
    assert count == 2


def test_a_text_only_row_is_completed_when_its_body_arrives(store: Store, cfg: Config) -> None:
    raw = html("Post", "the full post about netbooks and their keyboards")
    digest = sha1_b32(raw)
    snippet = Page(url="http://blog.example.com/post", host="", source="arquivo", digest=digest)
    snippet_id, created = store.add_page(snippet, "short search snippet")
    assert created and not store.has_digest(digest)  # no body yet: the fetch must not skip it

    body = Page(url="http://blog.example.com/post", host="", source="wayback",
                capture_ts="2009-05-12T00:00:00Z")  # fmt: skip
    page_id, created = store.add_page(body, "the full post about netbooks", raw=raw)
    assert (page_id, created) == (snippet_id, True)
    assert store.has_digest(digest)
    assert store.get_text(page_id) == "the full post about netbooks"
    where = store.locate(digest)
    assert where is not None and where["warc_path"] == "wayback/2026/03/01.warc.gz"
    assert store.read_warc_record(where["warc_path"], where["warc_offset"])["body"] == raw
    page = store.get_page(page_id)
    assert page is not None and page.source == "wayback"
    assert page.capture_ts == "2009-05-12T00:00:00Z"
    assert [h.url for h in store.search_fts("keyboards netbooks")] == [
        "http://blog.example.com/post"
    ]
    assert store.search_fts("snippet") == []  # the FTS index followed the update


def test_text_only_pages_of_different_urls_never_collapse(store: Store) -> None:
    one = add(store, "http://one.example.com/", "")
    two = add(store, "http://two.example.com/", "")
    assert one[1] and two[1] and one[0] != two[0]
    found = store.find_capture("http://two.example.com/")
    assert found is not None and found.url == "http://two.example.com/"
    assert add(store, "http://two.example.com/", "") == (two[0], False)  # same URL and text


def test_a_cache_row_from_the_future_is_not_fresh(cfg: Config) -> None:
    clock = FakeClock()
    with Store(cfg, clock=clock) as store:
        clock.advance(365 * DAY)  # the host booted with its clock a year ahead
        store.cache_put("k", [{"row": 1}])
        clock.advance(-365 * DAY)  # NTP steps it back
        clock.advance(300 * DAY)
        assert store.cache_get("k", 7) is None
        store.cache_put("k", [{"row": 2}])
        clock.advance(30.0)  # a little skew either way is fine
        assert store.cache_get("k", 7) == [{"row": 2}]


def test_every_fetch_of_a_host_counts_even_when_nothing_new_is_stored(store: Store) -> None:
    body = b"<p>This domain is parked.</p>"
    for i in range(5):
        url = f"http://spam-host.example.com/p{i}"
        store.record_fetch(url)  # what the fetch path does for every attempt
        add(store, url, "This domain is parked.", raw=body, source="live")
    assert store.stats()["pages"] == 1
    assert store.host_fetches_today("spam-host.example.com") == 5


def _link_folder(link: Path, target: Path) -> None:
    """A symlink to a folder, or on Windows without that privilege a junction; else skip."""
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        try:
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
            return
        except (ImportError, OSError):
            pass
    pytest.skip("cannot create a folder link here")


def test_a_source_folder_linked_to_another_disk_still_works(
    cfg: Config, clock: FakeClock, tmp_path: Path
) -> None:
    other_disk = tmp_path / "big-disk" / "wayback"
    other_disk.mkdir(parents=True)
    cfg.warc_root.mkdir(parents=True)
    _link_folder(cfg.warc_root / "wayback", other_disk)
    with Store(cfg, clock=clock) as store:
        add(store, "http://example.com/linked", "linked", raw=b"<p>linked</p>")
        (row,) = _rows(store)
        assert row["warc_path"] == "wayback/2026/03/01.warc.gz"
        assert (other_disk / "2026" / "03" / "01.warc.gz").is_file()
        record = store.read_warc_record(row["warc_path"], row["warc_offset"])
        assert record["body"] == b"<p>linked</p>"
        size = (other_disk / "2026" / "03" / "01.warc.gz").stat().st_size
        assert store.stats()["warc_bytes"] == size
        for bad in ("../outside.warc.gz", "wayback/../../outside.warc.gz", "C:evil.warc.gz"):
            with pytest.raises(ValueError):
                store.read_warc_record(bad, 0)


def test_fts_follows_updates_and_deletes(store: Store) -> None:
    page_id, _ = add(store, "http://example.com/a", "an aardvark at dawn", title="Aardvark")
    with store._tx() as conn:  # noqa: SLF001
        conn.execute(
            "UPDATE pages SET title = 'Zebra', text = 'a zebra at dusk' WHERE id = ?", (page_id,)
        )
    assert store.search_fts("aardvark") == []
    assert [p.url for p in store.search_fts("zebra")] == ["http://example.com/a"]
    with store._tx() as conn:  # noqa: SLF001
        conn.execute("INSERT INTO pages_fts(pages_fts, rank) VALUES ('integrity-check', 1)")
        conn.execute("DELETE FROM pages WHERE id = ?", (page_id,))
    assert store.search_fts("zebra") == []
    with store._tx() as conn:  # noqa: SLF001
        conn.execute("INSERT INTO pages_fts(pages_fts, rank) VALUES ('integrity-check', 1)")


def test_two_stores_writing_at_once_keep_every_record_whole(cfg: Config) -> None:
    frozen = FakeClock(frozen=True)  # both write the same day file
    per_store = 15
    errors: list[BaseException] = []
    start = threading.Barrier(2)

    def writer(store: Store, name: str) -> None:
        try:
            start.wait()
            for i in range(per_store):
                body = f"<p>{name} page {i} okapi</p>".encode()
                add(store, f"http://{name}.example.com/{i}", f"{name} {i} okapi", raw=body)
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    with Store(cfg, clock=frozen) as one, Store(cfg, clock=frozen) as two:
        threads = [
            threading.Thread(target=writer, args=(one, "server")),
            threading.Thread(target=writer, args=(two, "worker")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        rows = _rows(one)
        assert len(rows) == 2 * per_store
        for row in rows:
            record = one.read_warc_record(row["warc_path"], row["warc_offset"])
            assert record["warc_headers"]["WARC-Target-URI"] == row["url"]
        walked = _walk(cfg.warc_root / DAY_FILE)
        assert sum(1 for kind, _ in walked if kind == "response") == len(rows)


# --------------------------------------------------------------------- asks

QUESTION = "what did people think of netbooks in 2008? zanzibarquill"


def _day_files_decompressed(root: Path) -> bytes:
    """Every record of every day file, decompressed (each record is its own gzip member)."""
    return b"".join(gzip.decompress(path.read_bytes()) for path in sorted(root.rglob("*.warc.gz")))


def _count(store: Store, sql: str) -> int:
    return int(store._conn.execute(sql).fetchone()[0])  # noqa: SLF001


def test_no_warc_record_carries_the_question(store: Store, cfg: Config) -> None:
    raw = html("Netbooks", "an eee pc review")
    add(store, "http://a.example.com/eee", "an eee pc review", raw=raw, question=QUESTION)
    # The same bytes at a mirror (a sighting) and a text-only row completed by its body.
    add(store, "http://mirror.example.net/eee", "an eee pc review", raw=raw, question=QUESTION)
    late = html("Late", "a body that arrives later")
    snippet = Page(
        url="http://b.example.com/late", host="", source="arquivo", digest=sha1_b32(late)
    )
    store.add_page(snippet, "a search snippet", question=QUESTION)
    body = Page(url="http://b.example.com/late", host="", source="wayback", capture_ts="2008-02-02")
    store.add_page(body, "a body that arrives later", raw=late, question=QUESTION)
    add(store, "http://live.example.org/", "live", raw=b"<p>live</p>", source="live",
        question=QUESTION)  # fmt: skip

    data = _day_files_decompressed(cfg.warc_root)
    assert data.count(b"WARC-Type: response") == 3  # the records were read back...
    assert b"zanzibarquill" not in data  # ...and not one carries the question
    assert QUESTION.encode() not in data
    assert b"X-Pastsearch-Question" not in data
    # Nor does any page or sighting row: the rows point at asks instead.
    for table in ("pages", "captures"):
        assert _count(store, f"SELECT COUNT(*) FROM {table} WHERE question IS NOT NULL") == 0
    assert {ask["question"] for ask in store.asks.recent()} == {QUESTION}
    assert _count(store, "SELECT COUNT(*) FROM pages WHERE ask_id IS NOT NULL") == 3
    assert _count(store, "SELECT COUNT(*) FROM captures WHERE ask_id IS NOT NULL") == 1


def test_asks_are_recorded_with_their_time_and_tool(store: Store, clock: FakeClock) -> None:
    assert store.asks.retention_days == 30
    first = store.asks.record("  where did   people\nmeet online in 1999?  ", tool="search_past")
    clock.advance(60)
    second = store.asks.record("what was a webring?")
    assert isinstance(first, int) and isinstance(second, int) and second > first
    assert store.asks.get(first) == {
        "id": first,
        "asked_at": "2026-03-01T12:00:00Z",
        "tool": "search_past",
        "question": "where did   people meet online in 1999?",  # one line, no newline
    }
    assert store.asks.get(second)["tool"] is None  # type: ignore[index]
    assert [ask["id"] for ask in store.asks.recent()] == [second, first]  # newest first
    assert [ask["id"] for ask in store.asks.recent(1)] == [second]
    assert store.asks.recent(0) == [] and store.asks.get(9999) is None
    assert store.asks.count() == 2 and store.stats()["asks"] == 2
    for bad in (None, "", "   ", "\n\t", 42, b"bytes"):
        with pytest.raises(ValueError):
            store.asks.record(bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.asks.record("fine", tool=7)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.asks.get("1")  # type: ignore[arg-type]
    assert store.asks.count() == 2


def test_retention_zero_keeps_no_question_anywhere(tmp_path: Path, clock: FakeClock) -> None:
    cfg = Config(archive_root=tmp_path / "archive", asks_retention_days=0)
    secret = "a question nobody may keep quokkaflute"
    with Store(cfg, clock=clock) as store:
        assert store.asks.record(secret, tool="search_past") is None
        page_id, _ = add(store, "http://example.com/", "text", raw=b"<p>text</p>", question=secret)
        add(store, "http://mirror.example.com/", "text", raw=b"<p>text</p>", question=secret)
        store.enqueue("http://q.example.com/", reason="model", score=0.5, depth=0, question=secret)
        assert store.asks.count() == 0
        row = store._conn.execute(  # noqa: SLF001
            "SELECT ask_id, question FROM pages WHERE id = ?", (page_id,)
        ).fetchone()
        assert tuple(row) == (None, None)
        assert _count(store, "SELECT COUNT(*) FROM captures WHERE ask_id IS NOT NULL") == 0
        assert store.next_queued()[0]["question"] is None
        with pytest.raises(ValueError):
            store.asks.record("   ")  # bad input is still bad input
        assert b"quokkaflute" not in _day_files_decompressed(cfg.warc_root)
    # Not a byte of it in the database file or its write-ahead log either.
    for suffix in ("", "-wal"):
        stored = Path(f"{cfg.db_path}{suffix}")
        if stored.exists():
            assert b"quokkaflute" not in stored.read_bytes()


def test_asks_purge_forgets_old_questions_and_unlinks_rows(store: Store, clock: FakeClock) -> None:
    old = store.asks.record("an old question")
    old_page, _ = add(store, "http://example.com/old", "old", raw=b"<p>old</p>", ask_id=old)
    add(store, "http://mirror.example.com/old", "old", raw=b"<p>old</p>", ask_id=old)
    store.enqueue("http://q.example.com/old", reason="model", score=0.5, depth=0,
                  question="an old question")  # fmt: skip
    clock.advance(20 * DAY)
    recent = store.asks.record("a recent question")
    new_page, _ = add(store, "http://example.com/new", "new", raw=b"<p>new</p>", ask_id=recent)
    store.enqueue("http://q.example.com/new", reason="model", score=0.4, depth=0,
                  question="a recent question")  # fmt: skip
    clock.advance(11 * DAY)  # the old ask is 31 days old now, the recent one 11

    def ask_of(page_id: int) -> int | None:
        row = store._conn.execute("SELECT ask_id FROM pages WHERE id = ?", (page_id,)).fetchone()  # noqa: SLF001
        return row[0]

    def queued_questions() -> dict[str, str | None]:
        return {row["url"]: row["question"] for row in store.next_queued(10)}

    assert store.asks.purge() == 1  # the retention, 30 days, by default
    assert store.asks.get(old) is None and store.asks.get(recent) is not None
    assert ask_of(old_page) is None and ask_of(new_page) == recent
    assert _count(store, "SELECT COUNT(*) FROM captures WHERE ask_id IS NOT NULL") == 0
    assert queued_questions() == {
        "http://q.example.com/old": None,  # its text followed the retention
        "http://q.example.com/new": "a recent question",
    }
    assert store.asks.purge() == 0  # nothing else is that old
    assert store.asks.purge(older_than_days=12) == 0
    assert store.asks.purge(older_than_days=10.5) == 1
    assert store.asks.count() == 0 and ask_of(new_page) is None
    assert queued_questions()["http://q.example.com/new"] is None
    assert store.asks.purge(older_than_days=0) == 0
    for bad in (-1, math.nan, math.inf, "30", True):
        with pytest.raises(ValueError):
            store.asks.purge(bad)  # type: ignore[arg-type]
    # Ids are never reused, so a stale ask_id cannot point at a newer question.
    assert store.asks.record("a new question") > recent  # type: ignore[operator]


def test_add_page_links_a_recorded_ask_and_ignores_an_unknown_one(store: Store) -> None:
    ask = store.asks.record("one question, many pages", tool="search_past")
    assert ask is not None
    a, _ = add(store, "http://a.example.com/", "a", ask_id=ask, question="ignored: ask_id wins")
    b, _ = add(store, "http://b.example.com/", "b", ask_id=ask)
    c, _ = add(store, "http://c.example.com/", "c", ask_id=ask + 100)  # not on record
    rows = dict(store._conn.execute("SELECT id, ask_id FROM pages").fetchall())  # noqa: SLF001
    assert rows == {a: ask, b: ask, c: None}
    assert store.asks.count() == 1  # the question was recorded once
    for bad in ("1", 1.0, True):
        with pytest.raises(ValueError):
            add(store, "http://d.example.com/", "d", ask_id=bad)
    assert store.stats()["pages"] == 3


def test_the_store_forgets_expired_questions_when_it_opens(cfg: Config, clock: FakeClock) -> None:
    with Store(cfg, clock=clock) as store:
        ask = store.asks.record("forget me after thirty days")
        page_id, _ = add(store, "http://example.com/", "x", ask_id=ask)
    clock.advance(29 * DAY)
    with Store(cfg, clock=clock) as store:
        assert store.asks.count() == 1
    clock.advance(1 * DAY)  # exactly 30 days: expired
    with Store(cfg, clock=clock) as store:
        assert store.asks.count() == 0
        row = store._conn.execute("SELECT ask_id FROM pages WHERE id = ?", (page_id,)).fetchone()  # noqa: SLF001
        assert row[0] is None
        store.asks.record("kept for now")
    # Switching the retention to 0 forgets every question at the next start.
    with Store(replace(cfg, asks_retention_days=0), clock=clock) as store:
        assert store.asks.count() == 0


# ------------------------------------------------------------------- purge


def test_purge_removes_matching_rows_and_everything_that_points_at_them(
    store: Store, cfg: Config
) -> None:
    raw_bad = html("Excluded", "zebra secrets from an excluded site")
    bad_id, _ = add(
        store, "http://excluded.example.com/secret", "zebra secrets from an excluded site",
        raw=raw_bad, capture_ts="2009-01-01",
        outlinks=["http://a.example.org/", "http://b.example.org/"],
        blogroll=["http://friend.example.net/"],
    )  # fmt: skip
    # The same bytes at a mirror: a sighting of the excluded page, which goes with it.
    add(store, "http://mirror.example.org/secret", "zebra secrets", raw=raw_bad,
        capture_ts="2009-02-02")  # fmt: skip
    raw_ok = html("Kept", "zebra facts from a kept site")
    ok_id, _ = add(store, "http://kept.example.com/facts", "zebra facts from a kept site",
                   raw=raw_ok, capture_ts="2009-03-03", outlinks=["http://c.example.org/"])  # fmt: skip
    # The kept bytes were also seen on the excluded host: only that sighting goes.
    add(store, "http://excluded.example.com/copy", "zebra facts", raw=raw_ok,
        capture_ts="2009-04-04")  # fmt: skip
    text_id, _ = add(store, "http://excluded.example.com/text", "zebra text, no record")
    day_file = cfg.warc_root / DAY_FILE
    before = day_file.read_bytes()

    asked: list[tuple[str, str | None]] = []

    def excluded(url: str, capture_ts: str | None) -> bool:
        asked.append((url, capture_ts))
        return host_of(url) == "excluded.example.com"

    counts = store.purge(excluded)
    assert counts == {"pages": 2, "captures": 2, "links": 3, "warc_records_orphaned": 1,
                      "queue": 0, "cache_rows": 0}  # fmt: skip
    assert ("http://kept.example.com/facts", "2009-03-03T00:00:00Z") in asked  # stored ISO form
    assert ("http://excluded.example.com/copy", "2009-04-04T00:00:00Z") in asked

    assert day_file.read_bytes() == before  # the bytes stay in the day file, unreferenced
    for page_id in (bad_id, text_id):
        assert store.get_page(page_id) is None and store.get_text(page_id) == ""
        assert store.links_for(page_id) == []
    for gone in (
        "http://excluded.example.com/secret",
        "http://mirror.example.org/secret",
        "http://excluded.example.com/copy",
        "http://excluded.example.com/text",
    ):
        assert store.find_capture(gone) is None, gone
    kept = store.find_capture("http://kept.example.com/facts")
    assert kept is not None and kept.digest == sha1_b32(raw_ok)
    assert [p.url for p in store.search_fts("zebra")] == ["http://kept.example.com/facts"]
    assert store.search_fts("secrets") == [] and store.search_fts("text record") == []
    assert store.locate(sha1_b32(raw_bad)) is None and not store.has_digest(sha1_b32(raw_bad))
    assert store.has_digest(sha1_b32(raw_ok))
    assert store.links_for(ok_id) == ["http://c.example.org/"]
    assert [row["id"] for row in store.unseeded_pages(10)] == [ok_id]
    stats = store.stats()
    assert stats["pages"] == 1 and stats["hosts"] == 1
    with store._tx() as conn:  # noqa: SLF001 - the full-text index agrees with the table
        conn.execute("INSERT INTO pages_fts(pages_fts, rank) VALUES ('integrity-check', 1)")
    assert store.purge(excluded) == dict.fromkeys(counts, 0)  # nothing left to purge


def test_purge_by_capture_time_removes_only_the_matching_sighting(store: Store) -> None:
    raw = html("Home", "Welcome to my homepage.")
    page_id, _ = add(store, "http://example.com/", "Welcome to my homepage.", raw=raw,
                     capture_ts="2012-01-01T00:00:00Z")  # fmt: skip
    add(store, "http://example.com/", "Welcome to my homepage.", raw=raw,
        capture_ts="2005-01-01T00:00:00Z")  # fmt: skip
    in_2005 = store.search_fts("homepage", date_from="2005", date_to="2005")
    assert [hit.capture_ts for hit in in_2005] == ["2005-01-01T00:00:00Z"]

    counts = store.purge(lambda url, capture_ts: capture_ts is not None and capture_ts < "2006")
    assert counts == {"pages": 0, "captures": 1, "links": 0, "warc_records_orphaned": 0,
                      "queue": 0, "cache_rows": 0}  # fmt: skip
    assert store.search_fts("homepage", date_from="2005", date_to="2005") == []
    found = store.find_capture("http://example.com/", "2005")
    assert found is not None and found.capture_ts == "2012-01-01T00:00:00Z"
    assert store.get_page(page_id) is not None


def test_a_failing_match_purges_nothing(store: Store) -> None:
    add(store, "http://a.example.com/", "alpha", raw=b"<p>alpha</p>")
    add(store, "http://b.example.com/", "beta", raw=b"<p>beta</p>")
    calls: list[str] = []

    def flaky(url: str, capture_ts: str | None) -> bool:
        calls.append(url)
        if len(calls) == 2:
            raise RuntimeError("the ledger went away")
        return True

    with pytest.raises(RuntimeError):
        store.purge(flaky)
    assert store.stats()["pages"] == 2
    assert {p.url for p in store.search_fts("alpha beta")} == {
        "http://a.example.com/",
        "http://b.example.com/",
    }
    with pytest.raises(ValueError):
        store.purge("not a callable")  # type: ignore[arg-type]


# ------------------------------------------------------- schema 3 migration

# The schema of a version-2 store, exactly as M0 wrote it (pastsearch/store.py at
# commit 0d9aea5). The migration test builds a file with it, then opens it.
V2_SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL,
    url_key TEXT NOT NULL,
    host TEXT NOT NULL,
    title TEXT,
    text TEXT NOT NULL DEFAULT '',
    capture_ts TEXT,
    dateline TEXT,
    date_basis TEXT NOT NULL DEFAULT 'unknown',
    digest TEXT UNIQUE,
    source TEXT NOT NULL,
    warc_path TEXT,
    warc_offset INTEGER,
    question TEXT,
    added_at TEXT NOT NULL,
    depth INTEGER DEFAULT 0,
    seeded INTEGER DEFAULT 0,
    useful REAL,
    origin_replay_url TEXT
);
CREATE INDEX IF NOT EXISTS pages_url_key ON pages(url_key);
CREATE INDEX IF NOT EXISTS pages_host_added ON pages(host, added_at);
CREATE INDEX IF NOT EXISTS pages_unseeded ON pages(seeded, id);

CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
    title, text,
    content='pages', content_rowid='id',
    tokenize='porter unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS pages_fts_ai AFTER INSERT ON pages BEGIN
    INSERT INTO pages_fts(rowid, title, text) VALUES (new.id, new.title, new.text);
END;
CREATE TRIGGER IF NOT EXISTS pages_fts_ad AFTER DELETE ON pages BEGIN
    INSERT INTO pages_fts(pages_fts, rowid, title, text)
        VALUES ('delete', old.id, old.title, old.text);
END;
CREATE TRIGGER IF NOT EXISTS pages_fts_au AFTER UPDATE OF title, text ON pages BEGIN
    INSERT INTO pages_fts(pages_fts, rowid, title, text)
        VALUES ('delete', old.id, old.title, old.text);
    INSERT INTO pages_fts(rowid, title, text) VALUES (new.id, new.title, new.text);
END;

CREATE TABLE IF NOT EXISTS links (
    page_id INTEGER NOT NULL,
    url TEXT NOT NULL,
    kind TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS links_unique ON links(page_id, kind, url);

CREATE TABLE IF NOT EXISTS cdx_cache (
    query_key TEXT PRIMARY KEY,
    fetched_at REAL NOT NULL,
    json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS queue (
    url TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    reason TEXT,
    score REAL NOT NULL,
    depth INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued',
    when_ts TEXT,
    question TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS queue_next ON queue(state, score DESC, added_at);

CREATE TABLE IF NOT EXISTS budget (
    day TEXT PRIMARY KEY,
    cdx_rows INTEGER NOT NULL DEFAULT 0,
    fetches INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

-- Other sightings of a stored payload: the same bytes at another URL or capture
-- time. The page row keeps the body (and its one WARC record); these rows keep
-- the evidence that the bytes also existed there and then.
CREATE TABLE IF NOT EXISTS captures (
    page_id INTEGER NOT NULL,
    url TEXT NOT NULL,
    url_key TEXT NOT NULL,
    capture_ts TEXT,
    source TEXT NOT NULL,
    origin_replay_url TEXT,
    question TEXT,
    added_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS captures_unique
    ON captures(page_id, url_key, coalesce(capture_ts, ''));
CREATE INDEX IF NOT EXISTS captures_url_key ON captures(url_key);

-- Fetch attempts per host and UTC day, whatever came of them (per_host_daily_cap).
CREATE TABLE IF NOT EXISTS host_fetches (
    day TEXT NOT NULL,
    host TEXT NOT NULL,
    fetches INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, host)
);
"""


def _iso_days_ago(days: float) -> str:
    return to_iso(datetime.fromtimestamp(T0 - days * DAY, UTC)) or ""


def _write_v2_store(cfg: Config) -> None:
    """A version-2 store file, written with the old schema, whose rows carry question text."""
    cfg.data_root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(cfg.db_path))
    conn.executescript(V2_SCHEMA)
    conn.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '2')")
    pages = [
        (1, "http://blog.example.com/netbooks", "Netbooks", "netbook keyboards were tiny",
         "2008-06-01T00:00:00Z", "2008-05-30", "dateline", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
         "what did people think of netbooks?", _iso_days_ago(1)),
        (2, "http://old.example.com/", "Webrings", "an old page about webrings",
         "2001-01-01T00:00:00Z", None, "capture", "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB",
         "a question asked long ago", _iso_days_ago(40)),
        (3, "http://plain.example.com/", None, "no question here", None, None, "unknown", None,
         None, _iso_days_ago(1)),
        (4, "http://blank.example.com/", None, "a blank question", None, None, "unknown", None,
         "  ", _iso_days_ago(1)),
    ]  # fmt: skip
    for row in pages:
        page_id, url, title, text, capture, dateline, basis, digest, question, added = row
        conn.execute(
            "INSERT INTO pages(id, url, url_key, host, title, text, capture_ts, dateline, "
            "date_basis, digest, source, question, added_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'wayback', ?, ?)",
            (page_id, url, url_key(url), host_of(url), title, text, capture, dateline, basis,
             digest, question, added),
        )  # fmt: skip
    mirror = "http://mirror.example.org/netbooks"
    conn.execute(
        "INSERT INTO captures(page_id, url, url_key, capture_ts, source, question, added_at) "
        "VALUES (1, ?, ?, '2008-07-01T00:00:00Z', 'arquivo', ?, ?)",
        (mirror, url_key(mirror), "a sighting question", _iso_days_ago(2)),
    )
    conn.execute("INSERT INTO links VALUES (1, 'http://friend.example.net/', 'blogroll')")
    conn.execute("INSERT INTO budget VALUES ('2026-03-01', 5, 2)")
    for url, age, question in (
        ("http://q.example.com/old", 40, "a queued old question"),
        ("http://q.example.com/new", 1, "a queued new question"),
    ):
        conn.execute(
            "INSERT INTO queue(url, host, reason, score, depth, added_at, state, question) "
            "VALUES (?, 'q.example.com', 'model', 0.5, 0, ?, 'queued', ?)",
            (url, _iso_days_ago(age), question),
        )
    conn.commit()
    conn.close()


def test_a_version_2_store_is_migrated_in_place(cfg: Config, clock: FakeClock) -> None:
    _write_v2_store(cfg)
    with Store(cfg, clock=clock) as store:
        conn = store._conn  # noqa: SLF001
        assert store.meta_get("schema_version") == SCHEMA_VERSION == 4
        pages_columns = [row[1] for row in conn.execute("PRAGMA table_info(pages)")]
        assert pages_columns[-2:] == ["ask_id", "input_id"] and "question" in pages_columns
        assert pages_columns == PAGES_COLUMNS  # the same columns, in the order of a new file
        assert _count(store, "SELECT COUNT(*) FROM pages WHERE input_id IS NOT NULL") == 0
        assert store.inputs.list() == [] and store.answers.urls("a" + "a" * 26) == []
        assert "ask_id" in [row[1] for row in conn.execute("PRAGMA table_info(captures)")]
        assert "wayback_requests" in [row[1] for row in conn.execute("PRAGMA table_info(budget)")]

        # The question text left the rows. The old one was forgotten at once (40
        # days > the 30-day retention); the blank one never became an ask.
        for table in ("pages", "captures"):
            assert _count(store, f"SELECT COUNT(*) FROM {table} WHERE question IS NOT NULL") == 0
        asks = {ask["question"]: ask for ask in store.asks.recent()}
        assert set(asks) == {"what did people think of netbooks?", "a sighting question"}
        assert asks["what did people think of netbooks?"]["asked_at"] == _iso_days_ago(1)
        links = dict(conn.execute("SELECT id, ask_id FROM pages").fetchall())
        assert links == {1: asks["what did people think of netbooks?"]["id"], 2: None, 3: None,
                         4: None}  # fmt: skip
        (sighting_ask,) = conn.execute("SELECT ask_id FROM captures").fetchone()
        assert sighting_ask == asks["a sighting question"]["id"]
        queued = {row["url"]: row["question"] for row in store.next_queued(10)}
        assert queued == {
            "http://q.example.com/old": None,
            "http://q.example.com/new": "a queued new question",
        }

        # Everything else reads as before.
        hits = store.search_fts("netbook", date_from="2008", date_to="2008")
        assert [hit.url for hit in hits] == ["http://blog.example.com/netbooks"]
        mirror = store.find_capture("http://mirror.example.org/netbooks")
        assert mirror is not None and mirror.source == "arquivo"
        assert store.links_for(1) == ["http://friend.example.net/"]
        assert store.budget_remaining() == {
            "cdx_rows": cfg.daily_cdx_rows - 5,
            "fetches": cfg.daily_fetches - 2,
            "wayback_requests": cfg.daily_wayback_requests,
        }
        store.budget_spend(wayback_requests=1)
        assert store.budget_remaining()["wayback_requests"] == cfg.daily_wayback_requests - 1
        conn.execute("INSERT INTO pages_fts(pages_fts, rank) VALUES ('integrity-check', 1)")

        # And it is written as a version-4 store from now on.
        new_id, created = add(store, "http://new.example.com/", "a new netbook page",
                              raw=b"<p>new</p>", question="asked after the upgrade")  # fmt: skip
        assert created
        where = store.locate(sha1_b32(b"<p>new</p>"))
        assert where is not None
        record = store.read_warc_record(where["warc_path"], where["warc_offset"])
        assert "X-Pastsearch-Question" not in record["warc_headers"]
        asks_before = store.asks.count()
        store.inputs.register("dump-1", kind="delicious", source_id="delicious", licence="unknown")

    with Store(cfg, clock=clock) as again:  # opening twice changes nothing more
        assert again.meta_get("schema_version") == 4
        assert again.asks.count() == asks_before == 3
        assert again.get_page(new_id) is not None
        assert [row["id"] for row in again.inputs.list()] == ["dump-1"]


def test_a_version_2_store_opened_with_retention_zero_keeps_no_question(
    tmp_path: Path, clock: FakeClock
) -> None:
    cfg = Config(archive_root=tmp_path / "archive", asks_retention_days=0)
    _write_v2_store(cfg)
    with Store(cfg, clock=clock) as store:
        assert store.asks.count() == 0
        assert _count(store, "SELECT COUNT(*) FROM pages WHERE ask_id IS NOT NULL") == 0
        assert _count(store, "SELECT COUNT(*) FROM captures WHERE ask_id IS NOT NULL") == 0
        for table in ("pages", "captures", "queue"):
            assert _count(store, f"SELECT COUNT(*) FROM {table} WHERE question IS NOT NULL") == 0
        assert store.search_fts("webrings")  # the pages themselves stay


def test_a_failed_migration_leaves_the_version_2_file_as_it_was(
    cfg: Config, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_v2_store(cfg)

    def boom(conn: sqlite3.Connection) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(Store, "_move_questions", staticmethod(boom))
    with pytest.raises(RuntimeError, match="disk full"):
        Store(cfg, clock=clock)
    conn = sqlite3.connect(str(cfg.db_path))
    try:
        assert conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone() == (
            "2",
        )
        columns = [row[1] for row in conn.execute("PRAGMA table_info(pages)")]
        assert "ask_id" not in columns and "input_id" not in columns
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        assert not tables & {"asks", "inputs", "answers", "warc_roots"}
        assert conn.execute("SELECT COUNT(*) FROM pages WHERE question IS NOT NULL").fetchone() == (
            3,
        )
    finally:
        conn.close()
    monkeypatch.undo()
    with Store(cfg, clock=clock) as store:  # the next start migrates it properly
        assert store.meta_get("schema_version") == 4 and store.asks.count() == 2


def test_a_store_from_a_newer_pastsearch_is_refused(cfg: Config, clock: FakeClock) -> None:
    with Store(cfg, clock=clock) as store:
        store.meta_set("schema_version", SCHEMA_VERSION + 1)
    with pytest.raises(RuntimeError, match="newer"):
        Store(cfg, clock=clock)
    # The refused file is untouched (the version was not written back down).
    conn = sqlite3.connect(str(cfg.db_path))
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        assert row == (str(SCHEMA_VERSION + 1),)
    finally:
        conn.close()


# ------------------------------------------------------- fixes from the M1a review


def test_purge_also_drops_excluded_urls_from_the_queue_and_the_cdx_cache(store: Store) -> None:
    add(store, "http://excluded.example.com/p", "zebra", raw=b"<p>zebra</p>")
    store.enqueue("http://excluded.example.com/p3", reason="model", score=0.9, depth=0,
                  question="what did excluded say")  # fmt: skip
    store.enqueue("http://kept.example.com/q", reason="model", score=0.5, depth=0)
    excluded_rows = [
        ["urlkey", "timestamp", "original"],
        ["com,example,excluded)/p", "20090101000000", "http://excluded.example.com/p"],
    ]
    store.cache_put("cdx:http://excluded.example.com/p", excluded_rows)
    store.cache_put("cdx:kept", [{"original": "http://kept.example.com/q", "timestamp": "2009"}])
    store.cache_put("cdx:empty", [])
    store.cache_put("cdx:http://excluded.example.com/other", [])  # named in the key only
    asked: list[tuple[str, str | None]] = []

    def excluded(url: str, capture_ts: str | None) -> bool:
        asked.append((url, capture_ts))
        return host_of(url) == "excluded.example.com"

    counts = store.purge(excluded)
    assert counts == {
        "pages": 1,
        "captures": 0,
        "links": 0,
        "warc_records_orphaned": 1,
        "queue": 1,
        "cache_rows": 2,
    }
    assert ("http://excluded.example.com/p3", None) in asked  # a queued URL has no capture yet
    assert store.cache_get("cdx:http://excluded.example.com/other", 7) is None
    assert [row["url"] for row in store.next_queued(10)] == ["http://kept.example.com/q"]
    assert store.cache_get("cdx:http://excluded.example.com/p", 7) is None
    assert store.cache_get("cdx:kept", 7) is not None
    assert store.cache_get("cdx:empty", 7) == []
    assert _count(store, "SELECT COUNT(*) FROM queue WHERE question IS NOT NULL") == 0
    assert store.purge(excluded) == dict.fromkeys(counts, 0)


def test_asks_expire_while_the_store_stays_open(store: Store, clock: FakeClock) -> None:
    ask = store.asks.record("a private question", tool="search_past")
    assert ask is not None
    store.enqueue("http://q.example.com/", reason="model", score=0.5, depth=0,
                  question="a private question")  # fmt: skip
    clock.advance(29 * DAY)
    assert store.asks.count() == 1 and store.asks.get(ask) is not None
    clock.advance(16 * DAY)  # 45 days, and the store was never reopened
    assert store.asks.count() == 0
    assert store.asks.get(ask) is None and store.asks.recent() == []
    assert store.next_queued()[0]["question"] is None
    assert store.stats()["asks"] == 0
    # The rows are gone from the file too, not only hidden from the readers.
    assert _count(store, "SELECT COUNT(*) FROM asks") == 0
    assert _count(store, "SELECT COUNT(*) FROM queue WHERE question IS NOT NULL") == 0


def test_an_expired_question_is_hidden_before_the_hourly_purge_deletes_it(
    store: Store, clock: FakeClock
) -> None:
    ask = store.asks.record("a private question", tool="search_past")
    assert ask is not None
    store.enqueue("http://q.example.com/", reason="model", score=0.5, depth=0,
                  question="a private question")  # fmt: skip
    clock.advance(30 * DAY - 600)  # ten minutes before it expires
    assert store.asks.count() == 1  # this read ran the hourly purge, which kept it
    clock.advance(1200)  # ten minutes after: expired, and the last purge was 20 minutes ago
    assert store.asks.count() == 0 and store.asks.recent() == []
    assert store.asks.get(ask) is None
    assert store.next_queued()[0]["question"] is None
    assert _count(store, "SELECT COUNT(*) FROM asks") == 1  # still in the file until the purge
    clock.advance(3600)
    assert store.asks.count() == 0
    assert _count(store, "SELECT COUNT(*) FROM asks") == 0


def test_a_purged_question_leaves_no_bytes_in_the_write_ahead_log(
    cfg: Config, clock: FakeClock
) -> None:
    secret = "zz-purged-question-zz about my neighbour"
    with Store(cfg, clock=clock) as store:
        store.asks.record(secret, tool="search_past")
        store.enqueue("http://q.example.com/", reason="model", score=0.5, depth=0, question=secret)
        assert store.asks.purge(0) == 1
        for suffix in ("", "-wal"):
            stored = Path(f"{cfg.db_path}{suffix}")
            if stored.exists():
                assert b"zz-purged-question-zz" not in stored.read_bytes(), suffix


def test_purge_zero_forgets_questions_stamped_in_the_future(store: Store, clock: FakeClock) -> None:
    store.asks.record("asked while the clock ran an hour fast")
    store.enqueue("http://q.example.com/", reason="model", score=0.5, depth=0,
                  question="asked while the clock ran an hour fast")  # fmt: skip
    clock.advance(-3600)  # an NTP correction, or a VM snapshot restored
    assert store.asks.purge(0) == 1
    assert store.asks.count() == 0
    assert store.next_queued()[0]["question"] is None
    # Even a stamp only seconds ahead (inside the retention purge's clock slack) goes.
    store.asks.record("asked by a process whose clock runs a little fast")
    store.enqueue("http://r.example.com/", reason="model", score=0.4, depth=0,
                  question="asked by a process whose clock runs a little fast")  # fmt: skip
    clock.advance(-30)
    assert store.asks.purge(0) == 1
    assert _count(store, "SELECT COUNT(*) FROM asks") == 0
    assert _count(store, "SELECT COUNT(*) FROM queue WHERE question IS NOT NULL") == 0


def test_the_retention_purge_forgets_questions_stamped_far_in_the_future(
    store: Store, clock: FakeClock
) -> None:
    store.asks.record("asked while the clock ran a year fast")
    clock.advance(-365 * DAY)
    assert store.asks.purge() == 1  # more than a minute ahead of now: not to be trusted
    store.asks.record("asked a few seconds ago by another process")
    clock.advance(-30)
    assert store.asks.purge() == 0  # within the clock-skew slack


def test_meta_max_keeps_the_larger_whole_number(store: Store) -> None:
    assert store.meta_max("ledger_entries", 3) == 3
    assert store.meta_max("ledger_entries", 1) == 3
    assert store.meta_max("ledger_entries", 5) == 5
    assert store.meta_get("ledger_entries") == 5
    for bad in (-1, 1.5, True, "2"):
        with pytest.raises(ValueError):
            store.meta_max("ledger_entries", bad)  # type: ignore[arg-type]


def test_a_missing_warc_record_names_no_path(store: Store, cfg: Config) -> None:
    from pastsearch import envelope

    page_id, _ = add(store, "http://example.com/a", "zebra", raw=b"<p>zebra</p>")
    loc = store.locate(sha1_b32(b"<p>zebra</p>"))
    assert loc is not None
    with pytest.raises(ValueError) as caught:
        store.read_warc_record(loc["warc_path"], 10**6)
    err = envelope.from_exception(caught.value)["error"]
    assert err["kind"] == "internal"
    for leak in (str(cfg.data_root), str(cfg.warc_root), "14.warc.gz", loc["warc_path"]):
        assert leak not in err["message"], leak
    assert str(cfg.warc_root) not in str(caught.value)


# ------------------------------------------------------- schema 4 migration

# What schema 3 (pastsearch/store.py at commit c869f88) added to the version-2 schema
# above. A version-2 file migrated by that code and a new version-3 file both have
# exactly these columns, in this order.
V3_ADDITIONS = """
ALTER TABLE pages ADD COLUMN ask_id INTEGER;
ALTER TABLE captures ADD COLUMN ask_id INTEGER;
ALTER TABLE budget ADD COLUMN wayback_requests INTEGER NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS asks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asked_at TEXT NOT NULL,
    tool TEXT,
    question TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS asks_asked_at ON asks(asked_at);
CREATE TABLE IF NOT EXISTS warc_roots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    added_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS pages_ask ON pages(ask_id);
CREATE INDEX IF NOT EXISTS captures_ask ON captures(ask_id);
"""

ZEBRA_URL = "http://zebra.example.com/crossing-2005.html"
ZEBRA_MIRROR = "http://mirror.example.org/crossing-2005.html"


def _write_v3_store(cfg: Config) -> None:
    """A version-3 store file, written with the old schema, holding a row of every kind."""
    cfg.data_root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(cfg.db_path))
    conn.executescript(V2_SCHEMA + V3_ADDITIONS)
    conn.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '3')")
    conn.execute(
        "INSERT INTO asks(id, asked_at, tool, question) VALUES (1, ?, 'search_past', ?)",
        (_iso_days_ago(1), "why did zebra crossings change?"),
    )
    pages = [
        (1, ZEBRA_URL, "Zebra crossings", "zebra crossings were repainted in 2005",
         "2005-06-01T00:00:00Z", "2005-05-10", "dateline", "CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC",
         "wayback/2026/02/28.warc.gz", 0, 1),
        (2, "http://horse.example.net/", "Horses", "a horse page with no record",
         "2009-01-01T00:00:00Z", None, "capture", None, None, None, None),
    ]  # fmt: skip
    for row in pages:
        conn.execute(
            "INSERT INTO pages(id, url, url_key, host, title, text, capture_ts, dateline, "
            "date_basis, digest, source, warc_path, warc_offset, added_at, ask_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'wayback', ?, ?, ?, ?)",
            (*row[:2], url_key(row[1]), host_of(row[1]), *row[2:10], _iso_days_ago(2), row[10]),
        )
    conn.execute(
        "INSERT INTO captures(page_id, url, url_key, capture_ts, source, added_at, ask_id) "
        "VALUES (1, ?, ?, '2005-07-01T00:00:00Z', 'arquivo', ?, 1)",
        (ZEBRA_MIRROR, url_key(ZEBRA_MIRROR), _iso_days_ago(2)),
    )
    conn.execute("INSERT INTO links VALUES (1, 'http://friend.example.net/', 'outlink')")
    conn.execute("INSERT INTO budget VALUES ('2026-03-01', 1, 2, 3)")
    conn.execute(
        "INSERT INTO queue(url, host, reason, score, depth, added_at, state) "
        "VALUES ('http://q.example.com/', 'q.example.com', 'model', 0.5, 0, ?, 'queued')",
        (_iso_days_ago(1),),
    )
    conn.execute("INSERT INTO cdx_cache VALUES ('cdx:zebra', ?, '[]')", (T0 - 60,))
    conn.execute(
        "INSERT INTO warc_roots(id, path, added_at) VALUES (1, ?, ?)",
        (str(cfg.data_root / "downloads"), _iso_days_ago(3)),
    )
    conn.commit()
    conn.close()


def _schema_rows(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    return conn.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()


def test_a_version_3_store_is_migrated_to_4_in_place(cfg: Config, clock: FakeClock) -> None:
    _write_v3_store(cfg)
    with Store(cfg, clock=clock) as store:
        conn = store._conn  # noqa: SLF001
        assert store.meta_get("schema_version") == SCHEMA_VERSION == 4
        assert [row[1] for row in conn.execute("PRAGMA table_info(pages)")] == PAGES_COLUMNS
        assert [row[1] for row in conn.execute("PRAGMA table_info(inputs)")] == [
            "id", "kind", "source_id", "licence", "licence_evidence", "root_id", "added_at",
        ]  # fmt: skip
        assert [row[1] for row in conn.execute("PRAGMA table_info(answers)")] == [
            "answer_id", "url_key", "url", "hit_id", "created_at",
        ]  # fmt: skip
        indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        assert {"answers_created", "pages_input", "pages_ask", "captures_ask"} <= indexes

        # Every old row reads as before, full-text index included.
        hits = store.search_fts("zebra", date_from="2005", date_to="2005")
        assert [hit.url for hit in hits] == [ZEBRA_URL]
        assert [p.url for p in store.search_fts("horse")] == ["http://horse.example.net/"]
        conn.execute("INSERT INTO pages_fts(pages_fts, rank) VALUES ('integrity-check', 1)")
        assert store.page_info(1) == {
            "id": 1, "url": ZEBRA_URL, "capture_ts": "2005-06-01T00:00:00Z",
            "dateline": "2005-05-10", "source": "wayback",
            "digest": "CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC", "added_at": _iso_days_ago(2),
            "input_id": None, "has_record": True,
        }  # fmt: skip
        page_info = store.page_info(2)
        assert page_info is not None and page_info["has_record"] is False
        ask = store.asks.get(1)
        assert ask is not None and ask["question"] == "why did zebra crossings change?"
        assert tuple(conn.execute("SELECT ask_id FROM pages WHERE id = 1").fetchone()) == (1,)
        mirror = store.find_capture_id(ZEBRA_MIRROR)
        assert mirror is not None and mirror[0] == 1 and mirror[1].source == "arquivo"
        assert store.links_for(1) == ["http://friend.example.net/"]
        assert store.budget_remaining()["wayback_requests"] == cfg.daily_wayback_requests - 3
        assert [row["id"] for row in store.warc_roots()] == [1]
        assert store.cache_get("cdx:zebra", 7) == []
        assert [row["url"] for row in store.next_queued(5)] == ["http://q.example.com/"]
        assert store.inputs.list() == []
        assert _count(store, "SELECT COUNT(*) FROM answers") == 0
        schema = _schema_rows(conn)
        contents = sorted(conn.iterdump())

    with Store(cfg, clock=clock) as again:  # a second open is a no-op
        conn = again._conn  # noqa: SLF001
        assert again.meta_get("schema_version") == 4
        assert _schema_rows(conn) == schema
        assert sorted(conn.iterdump()) == contents


def test_a_new_store_and_a_migrated_one_have_the_same_schema(
    tmp_path: Path, clock: FakeClock
) -> None:
    fresh = Config(archive_root=tmp_path / "fresh")
    old2 = Config(archive_root=tmp_path / "old2")
    old3 = Config(archive_root=tmp_path / "old3")
    _write_v2_store(old2)
    _write_v3_store(old3)

    def columns(cfg: Config) -> dict[str, list[tuple[str, str]]]:
        with Store(cfg, clock=clock) as store:
            conn = store._conn  # noqa: SLF001
            names = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE "
                    "'pages_fts%' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            ]
            return {
                name: [(row[1], row[2]) for row in conn.execute(f"PRAGMA table_info({name})")]
                for name in names
            }

    expected = columns(fresh)
    assert "inputs" in expected and "answers" in expected
    assert columns(old2) == expected
    assert columns(old3) == expected


# ------------------------------------------------------------- declared inputs


@pytest.fixture
def root_store(tmp_path: Path, clock: FakeClock) -> Iterator[tuple[Store, int]]:
    """A store with one external WARC root registered; yields (store, root id)."""
    folder = tmp_path / "downloads" / "crawl"
    folder.mkdir(parents=True)
    cfg = Config(archive_root=tmp_path / "archive", external_warc_roots=[folder])
    with Store(cfg, clock=clock) as store:
        yield store, store.register_warc_root(folder)


def test_an_input_is_registered_once_and_read_back(
    root_store: tuple[Store, int], clock: FakeClock
) -> None:
    store, root_id = root_store
    made = store.inputs.register(
        "cc-2009.05", kind="warc_root", source_id="commoncrawl", licence="  CC-BY-4.0  ",
        licence_evidence="the terms page, read by the operator", root_id=root_id,
    )  # fmt: skip
    assert made == {
        "id": "cc-2009.05", "kind": "warc_root", "source_id": "commoncrawl",
        "licence": "CC-BY-4.0", "licence_evidence": "the terms page, read by the operator",
        "root_id": root_id, "added_at": _iso_days_ago(0),
    }  # fmt: skip
    assert store.inputs.get("cc-2009.05") == made
    clock.advance(3600)
    again = store.inputs.register(
        "cc-2009.05", kind="warc_root", source_id="commoncrawl", licence="CC-BY-4.0",
        licence_evidence="the terms page, read by the operator", root_id=root_id,
    )  # fmt: skip
    assert again == made  # idempotent: nothing changed, added_at included
    assert store.inputs.get("unknown") is None
    with pytest.raises(ValueError):
        store.inputs.get(5)  # type: ignore[arg-type]


def test_a_conflicting_registration_names_the_field_not_its_values(
    root_store: tuple[Store, int],
) -> None:
    store, root_id = root_store
    other_root = root_id  # only one root exists; a different root id is tested below
    base: dict[str, object] = {
        "kind": "warc_root", "source_id": "bulk", "licence": "secret-licence-A",
        "licence_evidence": "evidence-A", "root_id": root_id,
    }  # fmt: skip
    store.inputs.register("geo", **base)  # type: ignore[arg-type]
    changes: dict[str, dict[str, object]] = {
        "kind": {"kind": "delicious", "root_id": None},
        "source_id": {"source_id": "commoncrawl"},
        "licence": {"licence": "secret-licence-B"},
        "licence_evidence": {"licence_evidence": "evidence-B"},
    }
    for field, change in changes.items():
        with pytest.raises(ValueError, match=f"different {field}$") as caught:
            store.inputs.register("geo", **{**base, **change})  # type: ignore[arg-type]
        for value in ("secret-licence", "evidence-", "commoncrawl", "delicious"):
            assert value not in str(caught.value)
    # A second root, then the same id with that root: the root_id differs.
    folder = Path(str(store.cfg.external_warc_roots[0])) / "more"
    folder.mkdir()
    second = store.register_warc_root(folder)
    assert second != other_root
    with pytest.raises(ValueError, match="different root_id$"):
        store.inputs.register("geo", **{**base, "root_id": second})  # type: ignore[arg-type]
    assert store.inputs.get("geo") == {**base, "id": "geo", "added_at": _iso_days_ago(0)}


@pytest.mark.parametrize(
    ("input_id", "fields", "message"),
    [
        ("", {}, "input id"),
        ("Upper", {}, "input id"),
        ("-lead", {}, "input id"),
        (".lead", {}, "input id"),
        ("a b", {}, "input id"),
        ("a/b", {}, "input id"),
        ("a" * 65, {}, "input id"),
        ("ok\n", {}, "input id"),
        (5, {}, "input id"),
        (None, {}, "input id"),
        ("ok", {"kind": "torrent"}, "kind"),
        ("ok", {"kind": None}, "kind"),
        ("ok", {"source_id": "nowhere"}, "source_id"),
        ("ok", {"source_id": None}, "source_id"),
        ("ok", {"licence": ""}, "licence"),
        ("ok", {"licence": "   "}, "licence"),
        ("ok", {"licence": "x" * 201}, "licence"),
        ("ok", {"licence": "CC-BY\nX-Injected: 1"}, "licence"),
        ("ok", {"licence": None}, "licence"),
        ("ok", {"licence_evidence": "y" * 501}, "licence_evidence"),
        ("ok", {"licence_evidence": None}, "licence_evidence"),
        ("ok", {"kind": "warc_root", "root_id": None}, "root_id"),
        ("ok", {"root_id": 1}, "root_id"),
        ("ok", {"kind": "warc_root", "root_id": True}, "root_id"),
        ("ok", {"kind": "warc_root", "root_id": "1"}, "root_id"),
        ("ok", {"kind": "warc_root", "root_id": 999}, "root_id"),
    ],
)
def test_bad_registrations_are_refused_and_write_nothing(
    root_store: tuple[Store, int], input_id: object, fields: dict[str, object], message: str
) -> None:
    store, _ = root_store
    values: dict[str, object] = {"kind": "delicious", "source_id": "delicious", "licence": "x"}
    values.update(fields)
    with pytest.raises(ValueError, match=message):
        store.inputs.register(input_id, **values)  # type: ignore[arg-type]
    assert store.inputs.list() == []


def test_the_longest_and_shortest_ids_are_accepted_and_listed_in_order(store: Store) -> None:
    for ident in ("b-2", "a" * 64, "0", "a.b_c-d"):
        store.inputs.register(ident, kind="delicious", source_id="delicious", licence="unknown")
    assert [row["id"] for row in store.inputs.list()] == sorted(["b-2", "a" * 64, "0", "a.b_c-d"])


def test_add_page_with_an_undeclared_input_writes_nothing(store: Store, cfg: Config) -> None:
    for bad in ("never-declared", 7):
        with pytest.raises(ValueError, match="input"):
            add(store, "http://example.com/a", "zebra", raw=b"<p>zebra</p>",
                question="a question that must not be recorded", input_id=bad)  # fmt: skip
    assert store.stats()["pages"] == 0
    assert store.asks.count() == 0
    assert list(cfg.warc_root.rglob("*.warc.gz")) == []
    assert _count(store, "SELECT COUNT(*) FROM meta WHERE key LIKE 'warc_end:%'") == 0


def test_the_input_is_stored_on_new_rows_and_kept_on_dedupe(store: Store) -> None:
    for ident in ("dump-one", "dump-two"):
        store.inputs.register(ident, kind="delicious", source_id="delicious", licence="unknown")
    first, created = add(store, "http://example.com/a", "zebra", raw=b"<p>zebra</p>",
                         input_id="dump-one")  # fmt: skip
    assert created
    info = store.page_info(first)
    assert info is not None and info["input_id"] == "dump-one"
    # The same bytes again, from another input: a sighting, and the row keeps its input.
    again = add(store, "http://mirror.example.org/a", "zebra", raw=b"<p>zebra</p>",
                capture_ts="2010-01-01T00:00:00Z", input_id="dump-two")  # fmt: skip
    assert again == (first, False)
    info = store.page_info(first)
    assert info is not None and info["input_id"] == "dump-one"
    # A page stored without an input has none.
    plain, _ = add(store, "http://example.com/b", "horse", raw=b"<p>horse</p>")
    info = store.page_info(plain)
    assert info is not None and info["input_id"] is None


def test_a_completed_text_only_row_keeps_its_input_or_takes_the_new_one(store: Store) -> None:
    for ident in ("dump-one", "dump-two"):
        store.inputs.register(ident, kind="delicious", source_id="delicious", licence="unknown")
    for body, first_input, expected in (
        (b"<p>one</p>", None, "dump-two"),
        (b"<p>two</p>", "dump-one", "dump-one"),
    ):
        digest = sha1_b32(body)
        snippet = Page(url="http://example.com/" + digest, host="", source="arquivo",
                       digest=digest)  # fmt: skip
        row_id, _ = store.add_page(snippet, "a snippet", input_id=first_input)
        completed = add(store, "http://example.com/" + digest, "the body", raw=body,
                        input_id="dump-two")  # fmt: skip
        assert completed == (row_id, True)
        info = store.page_info(row_id)
        assert info is not None and info["input_id"] == expected and info["has_record"]


# ---------------------------------------------------------------- answers log


ANSWER_ID = re.compile(r"^a[a-z2-7]{26}$")


def test_answer_ids_match_the_pattern_and_are_unique(store: Store) -> None:
    ids = {store.answers.put([]) for _ in range(1000)}
    assert len(ids) == 1000
    assert all(ANSWER_ID.fullmatch(answer_id) for answer_id in ids)


def test_an_answer_logs_its_urls_in_order_with_their_hit_ids(store: Store) -> None:
    urls = [
        "http://www.example.com/a",
        "http://example.org/b",
        "https://example.com/a/",  # the same url_key as the first: skipped
        "http://example.net/c",
    ]
    answer = store.answers.put(urls, hit_ids=["h1", None, "h3", "h4"])
    assert store.answers.urls(answer) == [urls[0], urls[1], urls[3]]
    assert store.answers.has(answer, "http://example.com/a")  # by url_key
    assert store.answers.has(answer, "http://example.org/b")
    assert not store.answers.has(answer, "http://example.org/elsewhere")
    assert store.answers.url_of(answer, "h1") == urls[0]
    assert store.answers.url_of(answer, "h4") == urls[3]
    assert store.answers.url_of(answer, "h3") is None  # its URL was a duplicate
    assert store.answers.url_of(answer, "h9") is None
    other = store.answers.put(["http://example.net/elsewhere"])
    assert not store.answers.has(other, urls[0])  # answers never mix
    assert store.answers.url_of(other, "h1") is None
    empty = store.answers.put([])
    assert ANSWER_ID.fullmatch(empty) and store.answers.urls(empty) == []
    # Generators work, and no question text or window is kept anywhere.
    gen = store.answers.put(url for url in ["http://example.com/z"])
    assert store.answers.urls(gen) == ["http://example.com/z"]
    assert [row[1] for row in store._conn.execute("PRAGMA table_info(answers)")] == [  # noqa: SLF001
        "answer_id", "url_key", "url", "hit_id", "created_at",
    ]  # fmt: skip


@pytest.mark.parametrize(
    "bad_id",
    ["", "a", "a" * 26, "a" * 28, "A" + "a" * 26, "b" + "a" * 26, "a" + "1" * 26,
     "a" + "a" * 26 + "\n", None, 5, b"a" + b"a" * 26],
)  # fmt: skip
def test_a_malformed_answer_id_is_simply_unknown(store: Store, bad_id: object) -> None:
    store.answers.put(["http://example.com/a"], hit_ids=["h1"])
    assert store.answers.has(bad_id, "http://example.com/a") is False  # type: ignore[arg-type]
    assert store.answers.urls(bad_id) == []  # type: ignore[arg-type]
    assert store.answers.url_of(bad_id, "h1") is None  # type: ignore[arg-type]


def test_hit_id_of_is_the_inverse_of_url_of(store: Store, clock: FakeClock) -> None:
    urls = ["http://www.example.com/a", "http://example.org/b", "https://example.com/a/"]
    answer = store.answers.put(urls, hit_ids=["h1", None, "h3"])
    assert store.answers.hit_id_of(answer, "http://example.com/a") == "h1"  # by url_key
    assert store.answers.hit_id_of(answer, urls[0]) == "h1"  # the first spelling won
    assert store.answers.hit_id_of(answer, "http://example.org/b") is None  # logged without one
    assert store.answers.hit_id_of(answer, "http://example.net/c") is None  # not in the answer
    other = store.answers.put(["http://example.net/c"], hit_ids=["h9"])
    assert store.answers.hit_id_of(other, "http://example.com/a") is None  # answers never mix
    for bad in (None, 5, "", "not a url"):
        assert store.answers.hit_id_of(answer, bad) is None  # type: ignore[arg-type]
    assert store.answers.hit_id_of("a" + "b" * 26, urls[0]) is None
    assert store.answers.hit_id_of(None, urls[0]) is None  # type: ignore[arg-type]
    clock.advance(ANSWER_RETENTION_S + 1)
    assert store.answers.hit_id_of(answer, urls[0]) is None  # expired


def test_has_is_false_for_a_url_it_cannot_read(store: Store) -> None:
    answer = store.answers.put(["http://example.com/a"])
    for url in (None, 5, "", "not a url"):
        assert store.answers.has(answer, url) is False  # type: ignore[arg-type]
    assert store.answers.url_of(answer, None) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("urls", "hit_ids"),
    [
        (["http://example.com/a", "http://example.com/b"], ["h1"]),
        (["http://example.com/a"], ["h1", "h2"]),
        ("http://example.com/a", None),
        (b"http://example.com/a", None),
        (None, None),
        (["http://example.com/a"], "h1"),
        (["http://example.com/a"], 5),
        ([5], None),
        (["   "], None),
        (["not a url"], None),
        (["http://example.com/a"], [5]),
    ],
)
def test_put_refuses_bad_input_and_logs_nothing(
    store: Store, urls: object, hit_ids: object
) -> None:
    with pytest.raises(ValueError):
        store.answers.put(urls, hit_ids=hit_ids)  # type: ignore[arg-type]
    assert _count(store, "SELECT COUNT(*) FROM answers") == 0


def test_an_answer_lives_one_day(store: Store, clock: FakeClock) -> None:
    answer = store.answers.put(["http://example.com/a"], hit_ids=["h1"])
    clock.advance(ANSWER_RETENTION_S - 1)
    assert store.answers.has(answer, "http://example.com/a")
    assert store.answers.urls(answer) == ["http://example.com/a"]
    assert store.answers.url_of(answer, "h1") == "http://example.com/a"
    clock.advance(2)  # 24 h + 1 s
    assert not store.answers.has(answer, "http://example.com/a")
    assert store.answers.urls(answer) == []
    assert store.answers.url_of(answer, "h1") is None
    # The next put deletes the expired rows from the file, not only from the readers.
    assert _count(store, "SELECT COUNT(*) FROM answers") == 1
    store.answers.put(["http://example.org/new"])
    assert _count(store, "SELECT COUNT(*) FROM answers WHERE url LIKE '%example.com%'") == 0


def test_answers_purge(store: Store, clock: FakeClock) -> None:
    old = store.answers.put(["http://example.com/old"])
    clock.advance(3600)
    new = store.answers.put(["http://example.com/new"])
    assert store.answers.purge(1800) == 1
    assert store.answers.urls(old) == [] and store.answers.urls(new) == ["http://example.com/new"]
    assert store.answers.purge() == 0
    assert store.answers.purge(0) == 1
    assert store.answers.urls(new) == []
    for bad in (-1, math.inf, math.nan, "1", True, None):
        with pytest.raises(ValueError):
            store.answers.purge(bad)  # type: ignore[arg-type]


def test_an_answer_stamped_in_the_future_counts_as_expired(store: Store, clock: FakeClock) -> None:
    near = store.answers.put(["http://example.com/near"])
    clock.advance(-30)  # within the clock-skew slack
    assert store.answers.has(near, "http://example.com/near")
    far = store.answers.put(["http://example.com/far"])
    clock.advance(-3600)  # an NTP correction: both rows now look an hour ahead
    assert not store.answers.has(near, "http://example.com/near")
    assert not store.answers.has(far, "http://example.com/far")
    assert store.answers.purge() == 2


def test_the_store_forgets_expired_answers_when_it_opens(cfg: Config, clock: FakeClock) -> None:
    with Store(cfg, clock=clock) as store:
        store.answers.put(["http://example.com/a", "http://example.com/b"])
    clock.advance(2 * DAY)
    with Store(cfg, clock=clock) as store:
        assert _count(store, "SELECT COUNT(*) FROM answers") == 0


def test_purge_drops_matching_answers_and_keeps_its_report_keys(store: Store) -> None:
    add(store, "http://excluded.example.com/p", "zebra", raw=b"<p>zebra</p>")
    answer = store.answers.put(
        ["http://excluded.example.com/p", "http://kept.example.com/q"], hit_ids=["h1", "h2"]
    )
    asked: list[tuple[str, str | None]] = []

    def excluded(url: str, capture_ts: str | None) -> bool:
        asked.append((url, capture_ts))
        return host_of(url) == "excluded.example.com"

    counts = store.purge(excluded)
    assert counts == {
        "pages": 1,
        "captures": 0,
        "links": 0,
        "warc_records_orphaned": 1,
        "queue": 0,
        "cache_rows": 0,
    }
    assert ("http://excluded.example.com/p", None) in asked  # an answer row has no capture
    assert not store.answers.has(answer, "http://excluded.example.com/p")
    assert store.answers.url_of(answer, "h1") is None
    assert store.answers.urls(answer) == ["http://kept.example.com/q"]
    assert _count(store, "SELECT COUNT(*) FROM answers") == 1
    # Only answers rows match: still the same report keys, all zero.
    store.answers.put(["http://excluded.example.com/again"])
    assert store.purge(excluded) == dict.fromkeys(counts, 0)
    assert _count(store, "SELECT COUNT(*) FROM answers WHERE url LIKE '%excluded%'") == 0


# --------------------------------------------------------------- read helpers


def test_search_fts_ids_gives_the_same_pages_with_their_row_ids(
    store: Store, corpus: dict[str, int]
) -> None:
    # These bytes were also seen earlier, at a mirror: that sighting is what the Page
    # reports, while the id stays the row that holds the text.
    copied, _ = add(store, "http://copy.example.com/z", "A zebra copied twice.",
                    raw=b"<p>z2</p>", capture_ts="2011-01-01T00:00:00Z")  # fmt: skip
    add(store, "http://mirror.example.org/z", "A zebra copied twice.", raw=b"<p>z2</p>",
        capture_ts="2009-03-03T00:00:00Z")  # fmt: skip
    in_2009 = dict(store.search_fts_ids("copied", 10, date_from="2009", date_to="2009"))
    assert list(in_2009) == [copied]
    assert in_2009[copied].url == "http://mirror.example.org/z"
    assert in_2009[copied].capture_ts == "2009-03-03T00:00:00Z"
    for query, window in (
        ("zebra", {}),
        ("zebra", {"date_from": "2009", "date_to": "2009"}),
        ("quantum", {"date_from": "2012-03-01", "date_to": "2012-03-01"}),
        ("quantum OR zebra", {"date_to": "2010"}),
        ("nothing-matches-this", {}),
        ("zebra", {"date_from": "not a date"}),
    ):
        with_ids = store.search_fts_ids(query, 10, **window)
        assert [page for _, page in with_ids] == store.search_fts(query, 10, **window)
        for page_id, page in with_ids:
            stored = store.get_page(page_id)
            assert stored is not None and stored.digest == page.digest
            assert store.get_text(page_id)
    ids = [page_id for page_id, _ in store.search_fts_ids("zebra", 10)]
    assert set(ids) == {
        corpus["both"], corpus["zebra"], corpus["late_day"], corpus["undated"], copied,
    }  # fmt: skip
    assert store.search_fts_ids("zebra", 0) == [] and store.search_fts_ids("", 10) == []


def test_find_capture_id_leads_to_the_row_holding_the_bytes(store: Store) -> None:
    first, _ = add(store, "http://example.com/a", "the zebra text", raw=b"<p>zebra</p>",
                   capture_ts="2005-06-01T00:00:00Z")  # fmt: skip
    add(store, "http://mirror.example.org/a", "the zebra text", raw=b"<p>zebra</p>",
        capture_ts="2004-01-01T00:00:00Z")  # fmt: skip
    later, _ = add(store, "http://example.com/a", "a later version", raw=b"<p>later</p>",
                   capture_ts="2009-01-01T00:00:00Z")  # fmt: skip
    for url, when, expected_id in (
        ("http://example.com/a", None, later),
        ("http://example.com/a", "2005", first),
        ("http://www.example.com/a/", "2010", later),
        ("http://mirror.example.org/a", None, first),  # a sighting: the row with the bytes
    ):
        found = store.find_capture_id(url, when)
        assert found is not None
        assert found[0] == expected_id
        assert found[1] == store.find_capture(url, when)
    mirror = store.find_capture_id("http://mirror.example.org/a")
    assert mirror is not None and mirror[1].url == "http://mirror.example.org/a"
    assert mirror[1].capture_ts == "2004-01-01T00:00:00Z"
    assert store.get_text(mirror[0]) == "the zebra text"
    assert store.find_capture_id("http://example.net/never-stored") is None
    assert store.find_capture_id("not a url") is None


def test_page_info_describes_one_row(store: Store) -> None:
    store.inputs.register("dump", kind="delicious", source_id="delicious", licence="unknown")
    with_body, _ = add(store, "http://example.com/a", "zebra", raw=b"<p>zebra</p>",
                       dateline="2009-06-01", capture_ts="2009-06-15T00:00:00Z",
                       input_id="dump", question="must never show up in page_info")  # fmt: skip
    text_only, _ = add(store, "http://example.com/b", "horse", source="arquivo")
    info = store.page_info(with_body)
    assert info == {
        "id": with_body, "url": "http://example.com/a", "capture_ts": "2009-06-15T00:00:00Z",
        "dateline": "2009-06-01", "source": "wayback", "digest": sha1_b32(b"<p>zebra</p>"),
        "added_at": _iso_days_ago(0), "input_id": "dump", "has_record": True,
    }  # fmt: skip
    other = store.page_info(text_only)
    assert other is not None and other["has_record"] is False and other["digest"] is None
    assert other["source"] == "arquivo" and other["capture_ts"] is None
    assert store.page_info(9999) is None
    for bad in ("1", 1.0, True, None):
        with pytest.raises(ValueError):
            store.page_info(bad)  # type: ignore[arg-type]


def test_held_captures_lists_rows_and_sightings_oldest_first(store: Store, cfg: Config) -> None:
    url = "http://example.com/a"
    first, _ = add(store, url, "one", raw=b"<p>one</p>", capture_ts="2006-01-01T00:00:00Z")
    add(
        store,
        "https://www.example.com/a/",
        "one",
        raw=b"<p>one</p>",
        capture_ts="2004-05-05T00:00:00Z",
    )  # a sighting of the same bytes, another spelling
    add(store, url, "two", raw=b"<p>two</p>", capture_ts="2005-01-01T00:00:00Z")
    add(store, url, "one", raw=b"<p>one</p>", capture_ts="2006-01-01T00:00:00Z")  # repeat
    add(store, url, "live", raw=b"<p>live</p>", source="live", capture_ts="2026-03-01T00:00:00Z")
    add(store, url, "no time", source="arquivo")  # no capture time: not held
    add(store, "http://example.com/other", "x", raw=b"<p>x</p>")
    held = store.held_captures(url)
    assert held == [
        {"url": "https://www.example.com/a/", "capture_ts": "2004-05-05T00:00:00Z"},
        {"url": url, "capture_ts": "2005-01-01T00:00:00Z"},
        {"url": url, "capture_ts": "2006-01-01T00:00:00Z"},
    ]
    assert store.held_captures("http://www.example.com/a", "wayback") == held  # by url_key
    assert store.held_captures(url, "live") == [{"url": url, "capture_ts": "2026-03-01T00:00:00Z"}]
    assert store.held_captures(url, "arquivo") == []
    assert store.held_captures("http://example.net/never") == []
    assert store.held_captures("not a url") == []
    for bad_source in ("nowhere", None):
        with pytest.raises(ValueError):
            store.held_captures(url, bad_source)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.held_captures(None)  # type: ignore[arg-type]
    assert first

    # The shape is what the exclusion ledger reads: held captures plus an empty CDX answer.
    from pastsearch.ledger import ExclusionLedger

    ledger = ExclusionLedger(cfg.ledger_path, clock=lambda: T0)
    try:
        nothing_held = store.held_captures("http://x.example.net/")
        assert ledger.observe_cdx(url, 200, [], held=nothing_held) is None
        assert ledger.observe_cdx(url, 200, [], held=held) is not None
        assert ledger.is_excluded(url)
    finally:
        ledger.close()


# ----------------------------------------- deferred review findings (gates-09, gates-10)


def test_a_purged_page_leaves_no_word_in_the_database_file(store: Store, cfg: Config) -> None:
    for n in range(30):
        store.add_page(
            Page(url=f"http://example.com/p{n}", host="", source="wayback",
                 capture_ts="2005-03-01T00:00:00Z"),
            f"ordinary page number {n}",
        )  # fmt: skip
    store.add_page(
        Page(url="http://example.com/private/a", host="", source="wayback",
             capture_ts="2005-03-01T00:00:00Z"),
        "zzfirstmark zzlastmark zzstreetmark",
    )  # fmt: skip
    report = store.purge(lambda url, ts: url == "http://example.com/private/a")
    assert report["pages"] == 1
    assert store.search_fts("zzfirstmark") == []
    assert len(store.search_fts("ordinary", limit=50)) == 30  # the index still answers
    store.close()
    data = b"".join(p.read_bytes() for p in cfg.db_path.parent.glob(cfg.db_path.name + "*"))
    for word in (b"zzfirstmark", b"lastmark", b"streetmark"):
        assert word not in data


def test_a_page_stored_after_a_purge_is_found_and_can_be_purged_too(
    store: Store, cfg: Config
) -> None:
    def add(url: str, text: str) -> None:
        store.add_page(
            Page(url=url, host="", source="wayback", capture_ts="2005-03-01T00:00:00Z"), text
        )

    add("http://example.com/one", "qqfirstword stays out")
    assert store.purge(lambda url, ts: url.endswith("/one"))["pages"] == 1
    add("http://example.com/two", "qqsecondword comes later")
    assert [page.url for page in store.search_fts("qqsecondword")] == ["http://example.com/two"]
    assert store.purge(lambda url, ts: url.endswith("/two"))["pages"] == 1
    store.close()
    data = b"".join(p.read_bytes() for p in cfg.db_path.parent.glob(cfg.db_path.name + "*"))
    assert b"qqfirstword" not in data and b"qqsecondword" not in data


def test_a_purge_also_drops_links_that_name_the_excluded_address(store: Store) -> None:
    kept, _ = store.add_page(
        Page(url="http://kept.example.org/blog", host="", source="wayback",
             capture_ts="2005-03-01T00:00:00Z"),
        "a kept page",
        outlinks=["http://excluded.example.com/private/a", "http://other.example.net/"],
        blogroll=["http://excluded.example.com/"],
    )  # fmt: skip
    report = store.purge(lambda url, ts: "excluded.example.com" in url)
    assert report["pages"] == 0 and report["links"] == 2
    assert store.links_for(kept) == ["http://other.example.net/"]
    assert store.get_page(kept) is not None  # the page that named it stays
