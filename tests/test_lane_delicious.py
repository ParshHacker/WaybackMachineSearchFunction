"""The Delicious lane (pastsearch/lanes/delicious.py): the tab format, the ingest and the lane.

Every test runs offline: the lane never sends a request, and the app's
transport fails the test if anything is sent.
"""

from __future__ import annotations

import dataclasses
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pytest

from pastsearch import models
from pastsearch.app import App
from pastsearch.config import Config
from pastsearch.lanes import (
    REASON_DISABLED,
    REASON_LICENCE,
    REASON_NOT_INGESTED,
    Lane,
    LaneResult,
    Window,
    build,
    delicious,
    finish_hits,
)
from pastsearch.lanes.delicious import (
    BOOKMARKS_DIR,
    MANIFEST_NAME,
    POPULATION_NOTE,
    REASON_UNREADABLE,
    DeliciousLane,
    ingest,
    normalise_tag,
    query_tokens,
)
from tests.helpers import FakeClock

FIXTURES = Path(__file__).parent / "fixtures"
SAMPLE = FIXTURES / "delicious_sample.tsv"
SPACED = FIXTURES / "delicious_spaced.tsv"
# Every user id in the two fixtures starts with this; none may reach an output file.
USER_MARK = "uid7f3"

ZEBRA = "https://www.example.com/zebra-2005.html"


class NoNetwork:
    """A transport that fails the test on any request at all."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        raise AssertionError(f"the Delicious lane sent a request to {request.url.host}")


@pytest.fixture
def transport() -> NoNetwork:
    return NoNetwork()


def open_app(cfg: Config, clock: FakeClock, transport: NoNetwork) -> App:
    return App(cfg, httpx.MockTransport(transport), clock=clock, sleep=clock.sleep,
               wall_clock=clock)  # fmt: skip


@pytest.fixture
def app(cfg: Config, clock: FakeClock, transport: NoNetwork) -> Iterator[App]:
    with open_app(cfg, clock, transport) as made:
        yield made
    assert transport.requests == []


@pytest.fixture
def sample(cfg: Config, clock: FakeClock) -> dict[str, Any]:
    """The sample ingested into cfg.delicious_root; the ingest report."""
    return ingest(cfg, [SAMPLE], wall_clock=clock)


def lane_of(app: App) -> DeliciousLane:
    return DeliciousLane(app)


def stored_rows(cfg: Config) -> list[dict[str, Any]]:
    """Every row of every bookmark file, read as the files hold them (no partition column)."""
    files = sorted(p.as_posix() for p in (cfg.delicious_root / BOOKMARKS_DIR).rglob("*.parquet"))
    if not files:
        return []
    with duckdb.connect() as con:
        cursor = con.execute(
            "SELECT * FROM read_parquet($files::VARCHAR[], hive_partitioning = false)",
            {"files": files},
        )
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def urls(result: LaneResult) -> list[str]:
    return [hit.page.url for hit in result.hits]


# --------------------------------------------------------------- the format


def test_the_sample_has_tags_in_separate_tab_fields() -> None:
    line = next(
        row for row in SAMPLE.read_text(encoding="utf-8").splitlines() if "kites.example" in row
    )
    assert line.split("\t")[4:] == ["kites", "diy", "papagaios"]


def test_a_row_is_found_by_its_third_tag(app: App, sample: dict[str, Any]) -> None:
    result = lane_of(app).search("papagaios", None, None, 10)
    assert urls(result) == ["http://kites.example.org/"]
    assert result.hits[0].extra["tags"] == ["diy", "kites", "papagaios"]


def test_a_tag_with_a_space_is_one_tag(app: App, cfg: Config, clock: FakeClock) -> None:
    ingest(cfg, [SPACED], wall_clock=clock)
    assert [row["tags"] for row in stored_rows(cfg)] == [["a b", "kites"]]
    lane = lane_of(app)
    assert lane.search("a", None, None, 10).hits == []
    assert lane.search("b", None, None, 10).hits == []
    found = lane.search("kites", None, None, 10)
    assert urls(found) == ["http://kites.example.net/"]
    assert found.hits[0].extra["tags"] == ["a b", "kites"]


def test_tags_are_nfkc_lower_case_stripped_and_unique(
    app: App, cfg: Config, clock: FakeClock, tmp_path: Path
) -> None:
    path = tmp_path / "edge.tsv"
    path.write_bytes(
        "e1\tuid7f3c01\thttp://one.example.com/\t1109635200\t"
        "ＫＩＴＥＳ\tﬁsh\t   \t\tKites\t kites \r\n".encode()
    )
    report = ingest(cfg, [path], wall_clock=clock)
    assert report["rows_kept"] == 1
    assert [row["tags"] for row in stored_rows(cfg)] == [["fish", "kites"]]
    assert normalise_tag("  ＫＩＴＥＳ ") == "kites"
    assert normalise_tag("ﬁsh") == "fish"
    assert urls(lane_of(app).search("FISH", None, None, 10)) == ["http://one.example.com/"]


def test_crlf_blank_and_undecodable_lines(app: App, cfg: Config, clock: FakeClock,
                                          tmp_path: Path) -> None:  # fmt: skip
    path = tmp_path / "mixed.tsv"
    path.write_bytes(
        b"e1\tuid7f3c01\thttp://one.example.com/\t1109635200\tkites\r\n"
        b"\r\n"
        b"\n"
        b"e2\tuid7f3c02\thttp://two.example.com/\t1109635200\tkites\n"
        b"e3\tuid7f3c03\thttp://three.example.com/\t1109635200\tki\xfftes\n"
        b"e4\tuid7f3c04\thttp://four.example.com/\t1109635200\tkites"
    )
    report = ingest(cfg, [path], wall_clock=clock)
    assert report == {
        "files": 1, "rows_read": 4, "rows_kept": 3, "bad_rows": 1, "duplicates": 0,
        "urls": 3, "min_ts": "2005-03-01T00:00:00Z", "max_ts": "2005-03-01T00:00:00Z",
    }  # fmt: skip
    assert sorted(urls(lane_of(app).search("kites", None, None, 10))) == [
        "http://four.example.com/", "http://one.example.com/", "http://two.example.com/",
    ]  # fmt: skip


# --------------------------------------------------------------- the ingest


def test_the_ingest_report_counts_bad_rows_and_duplicates(sample: dict[str, Any]) -> None:
    assert sample == {
        "files": 1,
        "rows_read": 18,
        "rows_kept": 11,
        "bad_rows": 6,  # three fields, ftp:, a word, a fraction, no user, no host
        "duplicates": 1,
        "urls": 8,
        "min_ts": "2004-11-20T00:00:00Z",
        "max_ts": "2006-01-01T00:00:00Z",
    }


def test_the_dedupe_keeps_each_users_earliest_bookmark(
    app: App, cfg: Config, sample: dict[str, Any]
) -> None:
    zebra = sorted(
        (row["ts"], row["tags"]) for row in stored_rows(cfg) if row["url_key"] == "com,example)/zebra-2005.html"
    )  # fmt: skip
    # The first person's 2005 bookmark (another spelling of the URL, tag "late") was dropped;
    # their 2004 one, later in the file, was kept.
    assert zebra == [
        (1100908800, ["crossings", "roads", "zebra"]),
        (1109635200, ["safety", "stripes", "zebra"]),
        (1113091200, ["crossings", "zebra"]),
        (1121385600, ["author_d7", "roads", "safety", "zebra"]),
    ]
    assert lane_of(app).search("late", None, None, 10).hits == []


def test_the_dedupe_spans_files(app: App, cfg: Config, clock: FakeClock, tmp_path: Path) -> None:
    earlier = tmp_path / "earlier.tsv"
    # The second person's first bookmark of the zebra page moves to 2004-12-31.
    earlier.write_text(
        "z1\tuid7f3a02\thttp://www.example.com/zebra-2005.html/\t1104451200\tzebra\n",
        encoding="utf-8",
    )
    report = ingest(cfg, [SAMPLE, earlier], wall_clock=clock)
    assert (report["rows_read"], report["rows_kept"], report["duplicates"]) == (19, 11, 2)
    hit = lane_of(app).search("zebra", "2005", "2005", 10).hits[0]
    assert (hit.page.url, hit.evidence_count) == (ZEBRA, 2)


def test_no_output_holds_a_user_id(cfg: Config, sample: dict[str, Any]) -> None:
    rows = stored_rows(cfg)
    assert len(rows) == 11
    assert set(rows[0]) == {"url", "url_key", "host", "ts", "tags"}
    for row in rows:
        assert USER_MARK not in json.dumps(row)
    for path in cfg.delicious_root.rglob("*"):
        if path.is_file():
            assert USER_MARK.encode() not in path.read_bytes()
    assert USER_MARK in SAMPLE.read_text(encoding="utf-8")  # control: the input has them


def test_the_layout_and_the_manifest(cfg: Config, sample: dict[str, Any]) -> None:
    root = cfg.delicious_root
    assert sorted(p.name for p in root.iterdir()) == [BOOKMARKS_DIR, MANIFEST_NAME]
    assert sorted(p.name for p in (root / BOOKMARKS_DIR).iterdir()) == [
        "year=2004", "year=2005", "year=2006",
    ]  # fmt: skip
    manifest = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert manifest == {
        "schema": 1,
        "rows": 11,
        "urls": 8,
        "min_ts": "2004-11-20T00:00:00Z",
        "max_ts": "2006-01-01T00:00:00Z",
        "files": ["delicious_sample.tsv"],
        "ingested_at": "2026-03-01T12:00:00Z",
    }
    assert all(isinstance(row["ts"], int) for row in stored_rows(cfg))


def test_a_reingest_replaces_the_old_data(app: App, cfg: Config, clock: FakeClock,
                                          sample: dict[str, Any]) -> None:  # fmt: skip
    lane = lane_of(app)
    assert urls(lane.search("zebra", None, None, 10))
    ingest(cfg, [SPACED], wall_clock=clock)
    assert lane.search("zebra", None, None, 10).hits == []
    assert urls(lane.search("kites", None, None, 10)) == ["http://kites.example.net/"]
    manifest = json.loads((cfg.delicious_root / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert manifest["files"] == ["delicious_spaced.tsv"]
    assert sorted(p.name for p in cfg.delicious_root.iterdir()) == [BOOKMARKS_DIR, MANIFEST_NAME]


def test_a_failed_ingest_leaves_the_old_data_whole(
    app: App, cfg: Config, clock: FakeClock, sample: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(url: str) -> str:
        raise RuntimeError("planted failure")

    monkeypatch.setattr(delicious, "url_key", broken)
    with pytest.raises(RuntimeError, match="planted"):
        ingest(cfg, [SPACED], wall_clock=clock)
    monkeypatch.undo()
    assert urls(lane_of(app).search("zebra", "2005", "2005", 10))[0] == ZEBRA
    assert sorted(p.name for p in cfg.delicious_root.iterdir()) == [BOOKMARKS_DIR, MANIFEST_NAME]
    assert len(stored_rows(cfg)) == 11


def test_a_failed_swap_puts_the_old_data_back(
    app: App, cfg: Config, clock: FakeClock, sample: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    real_replace = os.replace
    moves: list[tuple[str, str]] = []

    def flaky(src: Any, dst: Any) -> None:
        source = Path(src)
        moves.append((source.parent.name, source.name))
        if source.name == BOOKMARKS_DIR and source.parent.name.startswith(".ingest-"):
            raise OSError("planted: the new data cannot be moved in")
        real_replace(src, dst)

    monkeypatch.setattr(delicious.os, "replace", flaky)
    with pytest.raises(OSError, match="planted"):
        ingest(cfg, [SPACED], wall_clock=clock)
    monkeypatch.undo()
    assert ("previous", BOOKMARKS_DIR) in moves  # the old data really went out and came back
    assert urls(lane_of(app).search("zebra", "2005", "2005", 10))[0] == ZEBRA
    assert sorted(p.name for p in cfg.delicious_root.iterdir()) == [BOOKMARKS_DIR, MANIFEST_NAME]


def test_a_crashed_ingests_temporary_folder_is_removed(cfg: Config, clock: FakeClock) -> None:
    stale = cfg.delicious_root / ".ingest-0123456789abcdef"
    stale.mkdir(parents=True)
    (stale / "spill.tmp").write_bytes(b"left behind")
    other = cfg.delicious_root / "the-operators-download.tsv"
    other.write_text("kept", encoding="utf-8")
    ingest(cfg, [SAMPLE], wall_clock=clock)
    assert not stale.exists()
    assert other.read_text(encoding="utf-8") == "kept"  # nothing else is touched


def test_an_ingest_with_no_good_rows(
    app: App, cfg: Config, clock: FakeClock, tmp_path: Path
) -> None:
    path = tmp_path / "bad.tsv"
    path.write_text("only\tthree\tfields\n", encoding="utf-8")
    report = ingest(cfg, [path], wall_clock=clock)
    assert (report["rows_read"], report["bad_rows"], report["rows_kept"]) == (1, 1, 0)
    assert (report["min_ts"], report["max_ts"]) == (None, None)
    lane = lane_of(app)
    assert lane.available(app) == (True, "")
    result = lane.search("zebra", None, None, 10)
    assert (result.status, result.hits, result.notes) == ("searched", [], [POPULATION_NOTE])


@pytest.mark.parametrize(
    "bad", ["empty", "single string", "single path", "missing", "folder", "blank"]
)
def test_ingest_argument_errors(cfg: Config, clock: FakeClock, tmp_path: Path, bad: str) -> None:
    paths: Any = {
        "empty": [],
        "single string": str(SAMPLE),
        "single path": SAMPLE,
        "missing": [tmp_path / "secret-folder" / "missing.tsv"],
        "folder": [tmp_path],
        "blank": [""],
    }[bad]
    with pytest.raises(ValueError) as caught:
        ingest(cfg, paths, wall_clock=clock)
    assert "secret-folder" not in str(caught.value)
    assert not (cfg.delicious_root / MANIFEST_NAME).exists()


# ------------------------------------------------------------------ the lane


def test_the_lane_is_what_the_protocol_says(app: App) -> None:
    lane = lane_of(app)
    assert (lane.name, lane.source_id, lane.remote) == ("delicious", "delicious", False)
    typed: Lane = lane
    assert typed is lane


def test_the_constructor_and_available_open_nothing(app: App, cfg: Config) -> None:
    lane = lane_of(app)
    assert lane.available(app) == (False, REASON_NOT_INGESTED)
    assert not cfg.delicious_root.exists()


def test_available_when_turned_off(cfg: Config, clock: FakeClock, transport: NoNetwork,
                                   sample: dict[str, Any]) -> None:  # fmt: skip
    with open_app(dataclasses.replace(cfg, enable_delicious=False), clock, transport) as off:
        lane = lane_of(off)
        assert lane.available(off) == (False, REASON_DISABLED)
        result = lane.search("zebra", None, None, 10)
        assert (result.status, result.reason, result.hits) == ("not_enabled", REASON_DISABLED, [])


def test_available_once_ingested_and_not_before(app: App, cfg: Config, clock: FakeClock) -> None:
    lane = lane_of(app)
    result = lane.search("zebra", "2005", "2005", 10)
    assert (result.status, result.reason) == ("not_ingested", REASON_NOT_INGESTED)
    ingest(cfg, [SAMPLE], wall_clock=clock)
    assert lane.available(app) == (True, "")
    (cfg.delicious_root / MANIFEST_NAME).write_text("not json", encoding="utf-8")
    assert lane.available(app) == (False, REASON_NOT_INGESTED)


def test_build_plans_the_lane_by_mode_and_data(app: App, cfg: Config, clock: FakeClock) -> None:
    assert build(app, "local", ["delicious"])[0].status == "not_ingested"
    ingest(cfg, [SAMPLE], wall_clock=clock)
    shared = build(app, "shared", ["delicious"])[0]
    assert (shared.status, shared.reason, shared.lane) == ("not_enabled", REASON_LICENCE, None)
    local = build(app, "local", ["delicious"])[0]
    assert local.status == "ready" and isinstance(local.lane, DeliciousLane)


def test_evidence_counts_first_bookmarks_in_the_window(app: App, sample: dict[str, Any]) -> None:
    lane = lane_of(app)
    in_2005 = lane.search("zebra", "2005", "2005", 10)
    top = in_2005.hits[0]
    # Three people's first bookmark is in 2005; the fourth bookmarked it first in 2004.
    assert (top.page.url, top.evidence_count, top.page.n_users) == (ZEBRA, 3, 3)
    assert top.evidence_date == "2005-03-01T00:00:00Z"
    open_window = lane.search("zebra", None, None, 10).hits[0]
    assert (open_window.evidence_count, open_window.evidence_date) == (4, "2004-11-20T00:00:00Z")
    in_2004 = lane.search("zebra", "2004", "2004", 10).hits
    assert [(h.page.url, h.evidence_count) for h in in_2004] == [(ZEBRA, 1)]
    april = lane.search("zebra", "2005-04", "2005-04", 10).hits
    assert [(h.evidence_count, h.evidence_date) for h in april] == [(1, "2005-04-10T00:00:00Z")]


def test_a_hit_is_a_dated_bookmark_with_no_capture(app: App, sample: dict[str, Any]) -> None:
    result = lane_of(app).search("zebra", "2005", "2005", 10)
    assert result.status == "searched" and result.reason == ""
    assert result.window == ("2005-01-01", "2005-12-31")
    assert result.notes == [POPULATION_NOTE] and result.ms == 0.0
    for hit in result.hits:
        assert hit.lane == "delicious" and hit.evidence_basis == "bookmark"
        assert hit.evidence_date is not None and hit.evidence_date.endswith("T00:00:00Z")
        page = hit.page
        assert (page.source, page.date_basis, page.capture_ts, page.dateline) == (
            "delicious", "bookmark", None, None,
        )  # fmt: skip
    assert result.hits[0].page.host == "example.com"


def test_the_order_and_the_score(app: App, sample: dict[str, Any]) -> None:
    lane = lane_of(app)
    one_word = lane.search("zebra", "2005", "2005", 10)
    assert urls(one_word) == [ZEBRA, "http://stripes.example.net/a"]
    assert [hit.score for hit in one_word.hits] == pytest.approx([1 + 3 / 13, 1 + 1 / 11])
    two_words = lane.search("zebra stripes", "2005", "2005", 10)
    assert [hit.score for hit in two_words.hits] == pytest.approx([2 + 3 / 13, 2 + 1 / 11])
    # matched first, then people, then url_key (com,example,roads < com,example,safety < net,...).
    mixed = lane.search("stripes safety", "2005", "2005", 10)
    assert urls(mixed) == [
        ZEBRA, "http://roads.example.com/", "http://safety.example.com/",
        "http://stripes.example.net/a",
    ]  # fmt: skip
    assert [(h.evidence_count, round(h.score, 6)) for h in mixed.hits][:2] == [
        (2, round(2 + 2 / 12, 6)), (1, round(1 + 1 / 11, 6)),
    ]  # fmt: skip
    assert urls(lane.search("stripes safety", "2005", "2005", 2)) == urls(mixed)[:2]
    # More words matched beats more people: one person with two words before three with one.
    words_first = lane.search("kites diy zebra", "2005", "2005", 10)
    assert urls(words_first) == ["http://kites.example.org/", ZEBRA, "http://stripes.example.net/a"]
    assert [(h.evidence_count, round(h.score, 6)) for h in words_first.hits][:2] == [
        (1, round(2 + 1 / 11, 6)), (3, round(1 + 3 / 13, 6)),
    ]  # fmt: skip


def test_top_tags_are_the_groups_most_frequent(app: App, sample: dict[str, Any]) -> None:
    hit = lane_of(app).search("zebra", "2005", "2005", 10).hits[0]
    # zebra 3, safety 2, then three with 1 in alphabetical order; author_d7 is never one.
    assert hit.extra == {"tags": ["zebra", "safety", "crossings", "roads", "stripes"]}


def test_the_lane_itself_never_puts_an_author_tag_in(
    app: App, sample: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(models, "scrub_identifiers", lambda row: dict(row))  # no safety net
    for query in ("roads", "zebra safety"):
        for hit in lane_of(app).search(query, None, None, 10).hits:
            assert set(hit.extra) == {"tags"}
            assert not any(tag.startswith("author_") for tag in hit.extra["tags"])
            assert hit.extra["tags"]


def test_query_tokens() -> None:
    assert query_tokens("Zebra-Crossings, ZEBRA! ＳＴＲＩＰＥＳ") == [
        "zebra", "crossings", "stripes",
    ]  # fmt: skip
    words = " ".join(f"w{n}" for n in range(12))
    assert query_tokens(words) == [f"w{n}" for n in range(10)]
    assert query_tokens("!!! ???") == []


def test_a_query_with_no_words_finds_nothing(app: App, sample: dict[str, Any]) -> None:
    result = lane_of(app).search("!!! ???", None, None, 10)
    assert (result.status, result.hits, result.notes) == ("searched", [], [POPULATION_NOTE])


def test_label_u_and_the_shared_gate_after_finish_hits(app: App, sample: dict[str, Any]) -> None:
    window = Window.of("2005", "2005")
    hits = lane_of(app).search("zebra", "2005", "2005", 10).hits
    local = finish_hits(app, hits, window, "local")
    assert [hit.page.url for hit in local] == [hit.page.url for hit in hits]
    assert {hit.label for hit in local} == {"U"}
    assert all(hit.hit_id.startswith("h") for hit in local)
    assert finish_hits(app, hits, window, "shared") == []


def test_co_tagged(app: App, sample: dict[str, Any]) -> None:
    lane = lane_of(app)
    # The zebra page's 2005 tags: zebra, safety, crossings, roads, stripes. roads.example.com
    # shares three, stripes.example.net two, safety.example.com only one.
    assert lane.co_tagged(ZEBRA, "2005", "2005") == [
        "http://roads.example.com/", "http://stripes.example.net/a",
    ]  # fmt: skip
    assert lane.co_tagged("http://example.com/zebra-2005.html/", "2005", "2005", 1) == [
        "http://roads.example.com/"
    ]
    assert lane.co_tagged(ZEBRA, "2004", "2004") == []  # nothing else was saved in 2004
    assert lane.co_tagged("http://notags.example.com/", None, None) == []
    assert lane.co_tagged("http://never.example.com/", None, None) == []


@pytest.mark.parametrize(
    ("url", "limit", "date_from"),
    [("ftp://files.example.com/", 10, None), ("http://", 10, None), ("", 10, None),
     (ZEBRA, 0, None), (ZEBRA, 501, None), (ZEBRA, True, None), (ZEBRA, 10, "2005-13")],
)  # fmt: skip
def test_co_tagged_argument_errors(app: App, sample: dict[str, Any], url: str, limit: Any,
                                   date_from: Any) -> None:  # fmt: skip
    with pytest.raises(ValueError):
        lane_of(app).co_tagged(url, date_from, None, limit)


def test_co_tagged_without_data_is_empty(app: App) -> None:
    assert lane_of(app).co_tagged(ZEBRA, None, None) == []


@pytest.mark.parametrize(
    ("query", "date_from", "date_to", "limit"),
    [("", None, None, 10), ("   ", None, None, 10), ("z" * 501, None, None, 10),
     (None, None, None, 10), ("zebra", None, None, 0), ("zebra", None, None, 501),
     ("zebra", None, None, True), ("zebra", "2005-13", None, 10), ("zebra", "2006", "2005", 10),
     ("zebra", 1104537600.0, None, 10)],
)  # fmt: skip
def test_search_argument_errors(app: App, sample: dict[str, Any], query: Any, date_from: Any,
                                date_to: Any, limit: Any) -> None:  # fmt: skip
    with pytest.raises(ValueError):
        lane_of(app).search(query, date_from, date_to, limit)


def test_unreadable_files_give_an_error_result(app: App, cfg: Config,
                                               sample: dict[str, Any]) -> None:  # fmt: skip
    for path in (cfg.delicious_root / BOOKMARKS_DIR).rglob("*.parquet"):
        path.write_bytes(b"not a parquet file")
    lane = lane_of(app)
    result = lane.search("zebra", None, None, 10)
    assert (result.status, result.reason, result.hits) == ("error", REASON_UNREADABLE, [])
    assert lane.co_tagged(ZEBRA, None, None) == []


def test_the_lane_never_touches_the_net(
    app: App, sample: dict[str, Any], transport: NoNetwork, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the Delicious lane used app.net")

    monkeypatch.setattr(app.net, "get", refuse)
    lane = lane_of(app)
    assert lane.search("zebra", "2005", "2005", 10).hits
    assert lane.co_tagged(ZEBRA, "2005", "2005")
    assert transport.requests == []


# ------------------------------------------ a folder named like a partition (merge notes, item 41)


def test_a_folder_named_like_a_column_changes_no_row(
    tmp_path: Path, clock: FakeClock, transport: NoNetwork
) -> None:
    # DuckDB's hive partitioning reads every "name=value" folder of a path as a
    # column, so a data root below such a folder would replace a column of every row.
    odd = Config(
        archive_root=tmp_path / "url=http%3A%2F%2Fwrong.example.net" / "ts=1" / "offline",
        models_root=tmp_path / "models",
    )
    ingest(odd, [SAMPLE], wall_clock=clock)
    with open_app(odd, clock, transport) as app:
        lane = lane_of(app)
        result = lane.search("papagaios", None, None, 10)
        assert urls(result) == ["http://kites.example.org/"]
        in_2005 = lane.search("zebra", "2005", "2005", 10).hits[0]
        assert (in_2005.page.url, in_2005.evidence_count) == (ZEBRA, 3)
        assert in_2005.evidence_date == "2005-03-01T00:00:00Z"
        assert lane.search("zebra", "2004", "2004", 10).hits[0].evidence_count == 1
    assert transport.requests == []
