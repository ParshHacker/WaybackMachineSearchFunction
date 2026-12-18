"""pastsearch.joins: the side modules called with values the search code holds.

Everything runs on a mock transport that fails the test when asked for
anything the test did not plan; no request leaves the machine.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from pastsearch import compare, extract, joins, linkout, media_extract, trailfile, wayback
from pastsearch.app import App
from pastsearch.config import Config
from pastsearch.lanes import finish_hits, hit_id_for
from pastsearch.models import Hit, Page
from pastsearch.net import Excluded
from pastsearch.openexport import detect as detect_module
from pastsearch.trails import TRAIL_KINDS, TRAIL_NOTES, trails
from pastsearch.trails import Trail as TrailRecord
from tests.helpers import FakeClock, FakeServer
from tests.topicindex_helpers import make_row

FIXTURES = Path(__file__).parent / "fixtures"
URL = "http://www.example.com/zebra.html"
OLD = "<html><head><title>Zebra</title></head><body><p>Two zebra crossings were painted.</p></body></html>"
NEW = "<html><head><title>Zebra</title></head><body><p>Three zebra crossings were painted.</p></body></html>"


class Archive:
    """The Archive as these tests see it: it knows no capture of anything."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/wayback/available":
            return httpx.Response(200, json={"archived_snapshots": {}})
        if request.url.path.startswith("/cdx/"):
            return httpx.Response(200, json=[])
        return httpx.Response(404, text="gone")


@pytest.fixture
def archive() -> Archive:
    return Archive()


@pytest.fixture
def app(cfg: Config, clock: FakeClock, archive: Archive) -> Iterator[App]:
    quiet = replace(cfg, enable_arquivo=False, enable_hn=False, enable_commoncrawl=False)
    server = FakeServer(clock, archive)
    with App(quiet, httpx.MockTransport(server), clock=clock, sleep=clock.sleep,
             wall_clock=clock) as made:  # fmt: skip
        yield made


def store_capture(app: App, url: str, ts: str, html: str, **more: Any) -> Page:
    page = Page(url=url, host="", source="wayback", capture_ts=ts, title="Zebra")
    text = extract.extract(html, url, ts).text
    app.store.add_page(page, text, raw=html.encode(), **more)
    found = app.store.find_capture(url, ts)
    assert found is not None
    return found


# ------------------------------------------------------------------- compare


def test_compare_reads_both_captures_through_the_fetch_chain(app: App, archive: Archive) -> None:
    store_capture(app, URL, "2005-03-01T00:00:00Z", OLD)
    store_capture(app, URL, "2009-03-01T00:00:00Z", NEW)
    env = joins.compare_captures(app, URL, "20050301000000", "20090301000000", "local")
    assert env["ok"] is True
    data = env["data"]
    assert data["a"]["capture_ts"] == "2005-03-01T00:00:00Z"
    assert data["b"]["capture_ts"] == "2009-03-01T00:00:00Z"
    assert data["same_digest"] is False
    assert any(line.startswith("-") and "Two zebra" in line for line in data["diff"])
    assert any(line.startswith("+") and "Three zebra" in line for line in data["diff"])
    # Every stored text was made by the current extraction: nothing is read again.
    assert data["a"]["reextracted"] is False and data["b"]["reextracted"] is False
    assert archive.requests == []  # both captures were held


def test_compare_in_shared_mode_carries_no_page_text(app: App) -> None:
    store_capture(app, URL, "2005-03-01T00:00:00Z", OLD)
    store_capture(app, URL, "2009-03-01T00:00:00Z", NEW)
    env = joins.compare_captures(app, URL, "20050301000000", "20090301000000", "shared")
    assert env["ok"] is True and "diff" not in env["data"]
    assert "zebra crossings" not in str(env)
    assert env["data"]["linkouts"][0]["kind"] == "calendar"


def test_compare_passes_the_extraction_version(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_compare(url: str, ts_a: str, ts_b: str, mode: str, **keywords: Any) -> dict[str, Any]:
        seen.update(keywords, mode=mode)
        return {"ok": True}

    monkeypatch.setattr(compare, "compare", fake_compare)
    assert joins.compare_captures(app, URL, "2005", "2009", "local", max_diff_lines=7) == {
        "ok": True
    }
    assert seen["extractor_version"] == extract.EXTRACT_VERSION == "pastsearch-extract/1"
    assert seen["max_diff_lines"] == 7 and seen["mode"] == "local" and seen["window"] is None
    store_capture(app, URL, "2005-03-01T00:00:00Z", OLD)
    capture = seen["get_capture"](URL, "2005")
    assert capture["extractor_version"] == extract.EXTRACT_VERSION
    assert capture["capture_ts"] == "2005-03-01T00:00:00Z" and "Two zebra" in capture["text"]


def test_compare_counts_against_one_answers_cap(
    cfg: Config, clock: FakeClock, archive: Archive
) -> None:
    # Nothing is held, so each side asks the Archive. With a cap of 1 the second
    # side may not ask at all: the two together stay inside one answer's requests.
    small = replace(cfg, per_answer_cap=1, enable_arquivo=False, enable_hn=False,
                    enable_commoncrawl=False)  # fmt: skip
    server = FakeServer(clock, archive)
    with App(small, httpx.MockTransport(server), clock=clock, sleep=clock.sleep,
             wall_clock=clock) as app:  # fmt: skip
        env = joins.compare_captures(app, URL, "20050301000000", "20090301000000", "shared")
        assert env["ok"] is False and env["error"]["kind"] in ("not_found", "cap_exceeded")
        hosts = [request.url.host for request in archive.requests]
        assert len([host for host in hosts if host.endswith("archive.org")]) <= 1


def test_compare_of_a_missing_or_excluded_capture_is_an_envelope(
    app: App, archive: Archive
) -> None:
    env = joins.compare_captures(app, URL, "20050301000000", "20090301000000", "shared")
    assert env["ok"] is False and env["error"]["kind"] in ("not_found", "cap_exceeded")
    store_capture(app, URL, "2005-03-01T00:00:00Z", OLD)
    app.exclusions.add(URL, reason="operator")
    env = joins.compare_captures(app, URL, "20050301000000", "20090301000000", "local")
    assert env["ok"] is False and env["error"]["kind"] == "excluded"
    assert "zebra crossings" not in str(env)
    with pytest.raises(ValueError):
        joins.compare_captures(app, "ftp://example.com/a", "2005", "2009", "local")
    with pytest.raises(ValueError):
        joins.compare_captures(app, URL, "2005", "2005", "local")


# --------------------------------------------------------------------- media


def test_extract_page_reads_the_media_in_the_same_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    html = (FIXTURES / "media_table_1990s.html").read_bytes()
    url = "http://www.example.com/home.html"
    extracted, media = joins.extract_page(html, url, "1999-05-01T00:00:00Z")
    assert extracted == extract.extract(html, url, "1999-05-01T00:00:00Z")
    assert media and all(isinstance(ref, media_extract.MediaRef) for ref in media)
    assert [ref.to_dict() for ref in media] == [
        ref.to_dict() for ref in media_extract.extract_media(html, url)
    ]
    # One parse: extract_media is handed the tree, never the bytes.
    roots: list[Any] = []
    real = media_extract.extract_media

    def spy(root: Any, page_url: str) -> list[media_extract.MediaRef]:
        roots.append(root)
        return real(root, page_url)

    monkeypatch.setattr(media_extract, "extract_media", spy)
    joins.extract_page(html, url)
    assert len(roots) == 1 and not isinstance(roots[0], str | bytes)


def test_extract_page_survives_a_page_with_nothing_to_parse_and_a_failing_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extracted, media = joins.extract_page(b"", "http://www.example.com/")
    assert extracted.text == "" and media == []

    def broken(root: Any, page_url: str) -> list[media_extract.MediaRef]:
        raise RuntimeError("no media today")

    monkeypatch.setattr(media_extract, "extract_media", broken)
    extracted, media = joins.extract_page(OLD, URL)
    assert "Two zebra" in extracted.text and media == []


# -------------------------------------------------------------------- trails


def test_trail_records_become_a_trail_file_and_come_back() -> None:
    records = [
        TrailRecord(kind="outlink", url="http://a.example.org/", hit_id="h" + "a" * 16,
                    note=TRAIL_NOTES["outlink"]),
        TrailRecord(kind="same_voice", url="http://b.example.org/x", hit_id=None,
                    note=TRAIL_NOTES["same_voice"]),
    ]  # fmt: skip
    trail = joins.trail_from_records("Next steps", records, created_at="2026-01-02T03:04:05Z")
    assert isinstance(trail, trailfile.Trail) and trail.name == "Next steps"
    assert [(p.url, p.found_by, p.note) for p in trail.pointers] == [
        ("http://a.example.org/", "outlink", TRAIL_NOTES["outlink"]),
        ("http://b.example.org/x", "same_voice", TRAIL_NOTES["same_voice"]),
    ]
    # The file is one trailfile can write and read; the hit id never leaves the answer.
    text = trailfile.export_trail(trail, "json", True)
    assert "haaaa" not in text
    assert [p.url for p in trailfile.import_trail(text).pointers] == [r.url for r in records]
    back = joins.records_from_trail(trail)
    assert back == [replace(record, hit_id=None) for record in records]
    assert joins.trail_from_records("T", [r.to_dict() for r in records]).pointers == trail.pointers
    assert joins.trail_from_records("Empty", []).pointers == []


def test_trail_conversion_keeps_only_what_each_side_knows() -> None:
    by_hand = trailfile.Trail(
        "Mine",
        [
            trailfile.TrailPointer(url="http://a.example.org/", found_by="a friend"),
            trailfile.TrailPointer(url="http://b.example.org/", found_by="co_tagged"),
            trailfile.TrailPointer(url="http://c.example.org/"),
        ],
    )
    assert [(r.kind, r.url) for r in joins.records_from_trail(by_hand)] == [
        ("co_tagged", "http://b.example.org/")
    ]
    assert set(TRAIL_KINDS) == set(TRAIL_NOTES)
    with pytest.raises(ValueError):
        joins.records_from_trail({"name": "not a trail"})  # type: ignore[arg-type]
    for bad in ({"kind": "invented", "url": "http://a.example.org/", "note": "x"},
                {"kind": "outlink", "url": 7, "note": "x"},
                {"kind": "outlink", "url": "http://a.example.org/"}):  # fmt: skip
        with pytest.raises(ValueError):
            joins.trail_from_records("T", [bad])


def test_the_steps_of_a_real_answer_make_a_trail(app: App) -> None:
    other = "http://other.example.org/kites"
    page = Page(url=URL, host="", source="wayback", capture_ts="2005-06-01T00:00:00Z")
    app.store.add_page(page, "zebra", raw=OLD.encode(), outlinks=[other])
    hit = hit_id_for(page)
    answer = app.store.answers.put([URL, other], hit_ids=[hit, None])
    steps = trails(app, answer, hit, mode="shared")
    trail = joins.trail_from_records("From an answer", steps)
    assert [(p.url, p.found_by) for p in trail.pointers] == [(other, "outlink")]


# ------------------------------------------------------------- evidence rows


def test_a_hit_from_an_evidence_row_keeps_the_topic_label_out_of_the_period_label() -> None:
    row = make_row()
    hit = joins.hit_from_evidence_row(row)
    assert isinstance(hit, Hit) and hit.page.url == row["url"]
    assert hit.label is None  # the period label is not the topic label
    assert hit.extra["topic_label"] == row["label"]
    assert hit.extra["label_kind"] == row["label_kind"]
    assert hit.extra["source_item"] == row["source_item"]
    assert hit.lane == hit.page.source == row["source_id"]
    assert hit.evidence_date == row["evidence_date"]
    assert hit.evidence_basis == row["evidence_basis"]
    assert joins.hit_from_evidence_row(row, lane="evidence").lane == "evidence"
    shown = hit.to_dict()
    assert shown["extra"]["source_item"] == row["source_item"]  # the hold-out check reads this
    assert shown["extra"]["topic_label"] == row["label"]
    # finish_hits sets the period label and leaves the topic label where it is.
    (finished,) = finish_hits([hit], None)
    assert finished.extra["topic_label"] == row["label"] and finished.label != row["label"]


def test_a_resolved_evidence_row_carries_its_capture_as_iso_text() -> None:
    row = make_row(capture_ts="20050301120000", digest="A" * 32)
    hit = joins.hit_from_evidence_row(row)
    assert hit.page.capture_ts == "2005-03-01T12:00:00Z" and hit.page.digest == "A" * 32
    for bad in ("not a row", {}, {"url": "http://example.com/"}, {"url": "", "source_id": "dmoz"}):
        with pytest.raises(ValueError):
            joins.hit_from_evidence_row(bad)  # type: ignore[arg-type]


# ---------------------------------------------------------------- openexport


def test_detect_reads_the_stored_record_with_the_extractors_regions(app: App) -> None:
    html = (FIXTURES / "openexport_detect_head_link_only.html").read_text(encoding="utf-8")
    page = store_capture(app, "http://licensed.example.org/post", "2009-05-01T12:00:00Z", html,
                         http_headers=[("Content-Type", "text/html; charset=utf-8")])  # fmt: skip
    found = joins.detect_stored(app, page)
    assert isinstance(found, detect_module.Evidence)
    direct = detect_module.detect(
        html.encode(),
        page_url=page.url,
        capture_ts=page.capture_ts,
        headers=[("Content-Type", "text/html; charset=utf-8")],
        regions=extract.boilerplate_regions,
    )
    assert found == direct
    # A head <link rel="license"> is seen as the machine-readable half only when the
    # region callable places <head> elements as "head".
    assert any(signal.region == "head" for signal in found.signals)
    where = app.store.locate(page.digest)
    assert where is not None
    record = app.store.read_warc_record(where["warc_path"], where["warc_offset"])
    assert joins.detect_record(record, page) == found


def test_detect_refuses_an_excluded_page_and_bad_values(app: App) -> None:
    html = (FIXTURES / "openexport_detect_tier_a.html").read_text(encoding="utf-8")
    page = store_capture(app, "http://licensed.example.org/a", "2009-05-01T12:00:00Z", html)
    assert joins.detect_stored(app, page) is not None
    text_only = Page(url="http://text.example.org/", host="", source="wayback",
                     capture_ts="2009-05-01T12:00:00Z", digest="B" * 32)  # fmt: skip
    app.store.add_page(text_only, "text only, no record")
    assert joins.detect_stored(app, text_only) is None  # no WARC record to read
    assert joins.detect_stored(app, replace(page, digest="C" * 32)) is None  # not held
    app.exclusions.add(page.url, reason="operator")
    with pytest.raises(Excluded):
        joins.detect_stored(app, page)
    with pytest.raises(ValueError):
        joins.detect_record({"body": "not bytes"}, page)
    with pytest.raises(ValueError):
        joins.detect_record({"body": b"<html></html>"}, replace(page, capture_ts=None))
    with pytest.raises(ValueError):
        joins.detect_stored(app, "not a page")  # type: ignore[arg-type]


ROBOTS = "User-agent: GPTBot\nDisallow: /\n"


def test_signals_come_from_the_robots_file_held_from_that_time(app: App, archive: Archive) -> None:
    host = "voices.example.org"
    none_held = joins.signals_at_capture(host, "2009-05-01", app.store)
    assert none_held.when == "capture" and none_held.robots.outcome == "not_held"
    assert none_held.tdmrep.outcome == "not_held"
    page = Page(url=f"http://{host}/robots.txt", host="", source="wayback",
                capture_ts="2009-04-20T00:00:00Z")  # fmt: skip
    app.store.add_page(page, ROBOTS, raw=ROBOTS.encode(),
                       http_headers=[("Content-Type", "text/plain")])  # fmt: skip
    held = joins.signals_at_capture(host.upper(), "20090501120000", app.store)
    assert held.robots.outcome != "not_held" and held.tdmrep.outcome == "not_held"
    assert held.ts == "20090501120000"
    # A robots.txt from years later says nothing about that capture.
    assert joins.signals_at_capture(host, "2001-05-01", app.store).robots.outcome == "not_held"
    near = joins.signals_at_capture(host, "2009-05-01", app.store, max_gap_days=1)
    assert near.robots.outcome == "not_held"
    assert archive.requests == []  # the store only


@pytest.mark.parametrize(
    ("host", "ts", "gap"),
    [
        ("", "2009", 366),
        ("http://voices.example.org/", "2009", 366),
        ("voices.example.org/path", "2009", 366),
        ("voices.example.org", "not a date", 366),
        ("voices.example.org", True, 366),
        ("voices.example.org", "2009", -1),
        ("voices.example.org", "2009", float("nan")),
        ("voices.example.org", "2009", "soon"),
    ],
)
def test_signals_refuse_bad_arguments(app: App, host: str, ts: object, gap: object) -> None:
    with pytest.raises(ValueError):
        joins.signals_at_capture(host, ts, app.store, max_gap_days=gap)  # type: ignore[arg-type]


# ------------------------------------------------------------- replay links


def test_the_two_replay_link_builders_agree_on_the_plain_form() -> None:
    # linkout builds links for people and wayback builds the same link for the
    # Archive client; neither adds a modifier, and a raw fetch is another function.
    for url in ("http://www.example.com/zebra.html", "https://example.org/a?b=1&c=2"):
        assert linkout.wayback_replay_url(url, "20050601000000") == wayback.replay_url(
            url, "20050601000000"
        )
        assert wayback.raw_url(url, "20050601000000") != wayback.replay_url(url, "20050601000000")
    assert "id_" not in linkout.wayback_replay_url(URL, "2005")
    assert "id_/" in wayback.raw_url(URL, "20050601000000")


# ----------------------------------------------------------------------- git


def test_git_commit_is_the_checkout_pastsearch_runs_from() -> None:
    top = Path(joins.__file__).resolve().parent.parent
    found = joins.git_commit()
    if (top / ".git").exists():
        assert found is not None and len(found) in (40, 64)
        assert set(found) <= set("0123456789abcdef")
    else:
        assert found is None


def test_git_commit_is_none_outside_a_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "site-packages" / "pastsearch"
    package.mkdir(parents=True)
    assert joins.git_commit(package) is None
    # An installed copy inside somebody else's repository is not that repository's commit.
    inside = Path(joins.__file__).resolve().parent / "ai"
    assert joins.git_commit(inside) is None

    def no_git(*args: Any, **keywords: Any) -> Any:
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", no_git)
    assert joins.git_commit() is None

    def slow_git(*args: Any, **keywords: Any) -> Any:
        raise subprocess.TimeoutExpired("git", 5)

    monkeypatch.setattr(subprocess, "run", slow_git)
    assert joins.git_commit() is None

    def odd_git(*args: Any, **keywords: Any) -> Any:
        top = Path(joins.__file__).resolve().parent.parent
        return subprocess.CompletedProcess(args, 0, stdout=f"{top}\nnot-a-commit\n", stderr="")

    monkeypatch.setattr(subprocess, "run", odd_git)
    assert joins.git_commit() is None
