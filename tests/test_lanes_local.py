"""The local lane (pastsearch/lanes/local.py): full-text hits from the store, never a request."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from pastsearch.app import App
from pastsearch.config import Config
from pastsearch.lanes import Lane, LaneResult, Window, finish_hits
from pastsearch.lanes.local import LocalLane
from pastsearch.models import Hit, Page
from pastsearch.net import NetError, Offline, RateLimited
from pastsearch.util import sha1_b32
from tests.helpers import FakeClock


class NoNetwork:
    """A transport that fails the test on any request at all."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        raise AssertionError(f"the local lane sent a request to {request.url.host}")


@pytest.fixture
def transport() -> NoNetwork:
    return NoNetwork()


@pytest.fixture
def app(cfg: Config, clock: FakeClock, transport: NoNetwork) -> Iterator[App]:
    with App(cfg, httpx.MockTransport(transport), clock=clock, sleep=clock.sleep,
             wall_clock=clock) as made:  # fmt: skip
        yield made
    assert transport.requests == []


def add(app: App, url: str, text: str, *, capture_ts: str | None, dateline: str | None = None,
        source: str = "wayback", input_id: str | None = None, title: str = "") -> int:  # fmt: skip
    raw = f"<html><body>{text}</body></html>".encode()
    page = Page(url=url, host="", title=title, source=source, capture_ts=capture_ts,
                dateline=dateline, digest=sha1_b32(raw))  # fmt: skip
    page_id, created = app.store.add_page(page, text, raw=raw, input_id=input_id)
    assert created
    return page_id


@pytest.fixture
def corpus(app: App) -> dict[str, int]:
    app.store.inputs.register("crawl-2005", kind="delicious", source_id="delicious",
                              licence="unknown")  # fmt: skip
    return {
        "best": add(app, "http://zebra.example.com/2005/crossings.html",
                    "Zebra crossings, zebra stripes and zebra lights on every road.",
                    capture_ts="2005-06-15T00:00:00Z", dateline="2005-06-10",
                    title="Zebra zebra"),
        "bulk": add(app, "http://bulk.example.org/zebra.html", "A zebra in a bulk crawl.",
                    capture_ts="2005-02-01T00:00:00Z", source="bulk", input_id="crawl-2005"),
        "later": add(app, "http://later.example.net/zebra", "A zebra seen much later.",
                     capture_ts="2011-01-01T00:00:00Z"),
        "horse": add(app, "http://horse.example.com/", "Only horses here.",
                     capture_ts="2005-03-03T00:00:00Z"),
    }  # fmt: skip


def test_the_lane_is_what_the_protocol_says(app: App) -> None:
    lane = LocalLane(app)
    assert (lane.name, lane.source_id, lane.remote) == ("local", "local", False)
    assert lane.available(app) == (True, "")
    typed: Lane = lane  # the Protocol is satisfied
    assert typed is lane


def test_hits_carry_their_page_id_and_input(app: App, corpus: dict[str, int]) -> None:
    result = LocalLane(app).search("zebra", None, None, 10)
    assert isinstance(result, LaneResult)
    assert result.status == "searched" and result.reason == ""
    assert result.window == (None, None) and result.ms == 0.0 and result.notes == []
    expected = app.store.search_fts_ids("zebra", 10)
    assert [hit.page for hit in result.hits] == [page for _, page in expected]
    assert [hit.extra["page_id"] for hit in result.hits] == [page_id for page_id, _ in expected]
    assert {hit.extra["page_id"] for hit in result.hits} == {
        corpus["best"], corpus["bulk"], corpus["later"],
    }  # fmt: skip
    for hit in result.hits:
        assert isinstance(hit, Hit) and hit.lane == "local"
        assert hit.score == hit.page.relevance and hit.score > 0
        if hit.extra["page_id"] == corpus["bulk"]:
            assert hit.extra == {"page_id": corpus["bulk"], "input_id": "crawl-2005"}
            assert hit.page.source == "bulk"  # the stored source is kept
        else:
            assert hit.extra == {"page_id": hit.extra["page_id"]}
        assert app.store.get_text(hit.extra["page_id"])
    assert result.hits[0].extra["page_id"] == corpus["best"]  # best first
    scores = [hit.score for hit in result.hits]
    assert scores == sorted(scores, reverse=True)


def test_the_window_filters_and_is_echoed(app: App, corpus: dict[str, int]) -> None:
    lane = LocalLane(app)
    in_2005 = lane.search("zebra", "2005", "2005", 10)
    assert {hit.extra["page_id"] for hit in in_2005.hits} == {corpus["best"], corpus["bulk"]}
    assert in_2005.window == ("2005-01-01", "2005-12-31")
    june = lane.search("zebra", "2005-06", "2005-06", 10)
    assert [hit.extra["page_id"] for hit in june.hits] == [corpus["best"]]
    assert june.window == ("2005-06-01", "2005-06-30")
    later = lane.search("zebra", "2010", None, 10)
    assert [hit.extra["page_id"] for hit in later.hits] == [corpus["later"]]
    assert later.window == ("2010-01-01", None)
    assert lane.search("zebra", None, "2004", 10).hits == []
    assert lane.search("zebra", None, "2004", 10).status == "searched"
    assert len(lane.search("zebra", None, None, 1).hits) == 1
    assert lane.search("unicorn", None, None, 10).hits == []


def test_the_query_is_stripped_and_matches_the_store_search(
    app: App, corpus: dict[str, int]
) -> None:
    result = LocalLane(app).search("   zebra   ", "2005", "2005", 10)
    assert [hit.page for hit in result.hits] == app.store.search_fts("zebra", 10, "2005", "2005")


@pytest.mark.parametrize(
    ("query", "date_from", "date_to", "limit"),
    [
        ("", None, None, 10),
        ("   ", None, None, 10),
        ("z" * 501, None, None, 10),
        (None, None, None, 10),
        ("zebra", None, None, 0),
        ("zebra", None, None, 501),
        ("zebra", None, None, True),
        ("zebra", None, None, 2.0),
        ("zebra", "2005-13", None, 10),
        ("zebra", "2006", "2005", 10),
        ("zebra", 2005.5, None, 10),
    ],
)
def test_argument_errors(
    app: App, corpus: dict[str, int], query: Any, date_from: Any, date_to: Any, limit: Any
) -> None:
    with pytest.raises(ValueError):
        LocalLane(app).search(query, date_from, date_to, limit)


def test_the_longest_query_and_largest_limit_are_accepted(app: App, corpus: dict[str, int]) -> None:
    assert LocalLane(app).search("zebra " + "q" * 494, None, None, 500).status == "searched"


def test_the_lane_never_touches_the_net(
    app: App, corpus: dict[str, int], transport: NoNetwork, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the local lane used app.net")

    for name in ("get", "request", "stream", "head"):
        if hasattr(app.net, name):
            monkeypatch.setattr(app.net, name, refuse)
    result = LocalLane(app).search("zebra", "2005", "2005", 10)
    assert len(result.hits) == 2
    assert transport.requests == []


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (Offline("http://private.example.com/"), "skipped_offline"),
        (RateLimited("http://private.example.com/", retry_after=5), "upstream_cooldown"),
        (NetError("http://private.example.com/", timed_out=True), "timeout"),
    ],
)
def test_a_pastsearch_error_becomes_a_result(
    app: App, monkeypatch: pytest.MonkeyPatch, exc: Exception, status: str
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise exc

    monkeypatch.setattr(app.store, "search_fts_ids", fail)
    result = LocalLane(app).search("zebra", None, None, 10)
    assert (result.hits, result.status) == ([], status)
    assert "private" not in result.reason


def test_other_errors_propagate(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("the store is closed")

    monkeypatch.setattr(app.store, "search_fts_ids", fail)
    with pytest.raises(RuntimeError):
        LocalLane(app).search("zebra", None, None, 10)


def test_finished_local_hits_pass_the_shared_gate(app: App, corpus: dict[str, int]) -> None:
    window = Window.of("2005", "2005")
    result = LocalLane(app).search("zebra", "2005", "2005", 10)
    finished = finish_hits(app, result.hits, window, "shared")
    assert [hit.extra["page_id"] for hit in finished] == [
        hit.extra["page_id"] for hit in result.hits
    ]
    assert all(hit.hit_id and hit.voice and hit.label != "" for hit in finished)
    best = next(hit for hit in finished if hit.extra["page_id"] == corpus["best"])
    assert best.label == "P1"


def test_an_empty_store_gives_no_hits(app: App, tmp_path: Path) -> None:
    result = LocalLane(app).search("zebra", None, None, 10)
    assert (result.hits, result.status, result.window) == ([], "searched", (None, None))
