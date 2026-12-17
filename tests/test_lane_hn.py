"""The Hacker News lane (pastsearch/lanes/hn.py): stories with links, grouped by address.

Every request goes to an httpx.MockTransport; nothing reaches hn.algolia.com.
"""

from __future__ import annotations

import copy
import dataclasses
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from pastsearch import models
from pastsearch.app import App
from pastsearch.config import Config
from pastsearch.lanes import REASON_DISABLED, REASON_LICENCE, Lane, Window, build, finish_hits
from pastsearch.lanes.hn import POPULATION_NOTE, REASON_UNREADABLE, SEARCH_URL, HNLane
from tests.helpers import FakeClock, FakeServer, Responder, fail_with

FIXTURE = Path(__file__).parent / "fixtures" / "hn_algolia_search.json"

MakeApp = Callable[..., tuple[App, FakeServer]]

KITESIM = "http://kitesim.example.com/"
DIAMOND = "http://kites.example.net/build/diamond.html"
WIKI = "http://kites.example.net/"


def answer() -> dict[str, Any]:
    """A fresh copy of the Algolia fixture (it carries authors and author_ tags on purpose)."""
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def reply(data: object, status: int = 200) -> Responder:
    body = json.dumps(data).encode()

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "hn.algolia.com", f"unexpected request to {request.url.host}"
        return httpx.Response(status, content=body, headers={"Content-Type": "application/json"})

    return respond


@pytest.fixture
def make_app(cfg: Config, clock: FakeClock) -> Iterator[MakeApp]:
    """``make_app(respond=None, **cfg_overrides) -> (App, FakeServer)``; every app is closed after."""
    apps: list[App] = []

    def make(respond: Responder | None = None, **overrides: Any) -> tuple[App, FakeServer]:
        server = FakeServer(clock, respond or reply(answer()))
        config = dataclasses.replace(cfg, **overrides) if overrides else cfg
        made = App(config, httpx.MockTransport(server), clock=clock, sleep=clock.sleep,
                   wall_clock=clock)  # fmt: skip
        apps.append(made)
        return made, server

    yield make
    for made in apps:
        made.close()


def story(**fields: Any) -> dict[str, Any]:
    """A story like the fixture's first, with ``fields`` changed (None removes a field)."""
    base = copy.deepcopy(answer()["hits"][0])
    for key, value in fields.items():
        if value is None:
            base.pop(key, None)
        else:
            base[key] = value
    return base


def with_stories(*stories: object) -> dict[str, Any]:
    data = answer()
    data["hits"] = list(stories)
    return data


# ------------------------------------------------------------- the request


def test_the_lane_is_what_the_protocol_says(make_app: MakeApp) -> None:
    app, server = make_app()
    lane = HNLane(app)
    assert (lane.name, lane.source_id, lane.remote) == ("hn", "hn", True)
    assert lane.available(app) == (True, "")
    typed: Lane = lane
    assert typed is lane
    assert server.calls == 0


@pytest.mark.parametrize(
    ("date_from", "date_to", "filters"),
    [
        (None, None, None),
        ("2010", None, "created_at_i>=1262304000"),
        (None, "2010", "created_at_i<=1293839999"),
        ("2010", "2011", "created_at_i>=1262304000,created_at_i<=1325375999"),
    ],
)
def test_the_exact_parameters(make_app: MakeApp, date_from: Any, date_to: Any,
                              filters: str | None) -> None:  # fmt: skip
    app, server = make_app()
    HNLane(app).search("  kite  ", date_from, date_to, 20)
    assert server.calls == 1
    request = server.requests[0]
    assert str(request.url.copy_with(query=None)) == SEARCH_URL
    expected = [("query", "kite"), ("tags", "story")]
    if filters is not None:
        expected.append(("numericFilters", filters))
    expected.append(("hitsPerPage", "20"))
    assert request.url.params.multi_items() == expected


@pytest.mark.parametrize(("limit", "sent"), [(1, "1"), (100, "100"), (101, "100"), (500, "100")])
def test_hits_per_page_is_capped_at_100(make_app: MakeApp, limit: int, sent: str) -> None:
    app, server = make_app()
    HNLane(app).search("kite", None, None, limit)
    assert dict(server.requests[0].url.params.multi_items())["hitsPerPage"] == sent


def test_one_request_per_search(make_app: MakeApp) -> None:
    app, server = make_app()
    lane = HNLane(app)
    for n in range(3):
        lane.search("kite", None, None, 10)
        assert server.calls == n + 1


def test_two_searches_are_paced_one_second_apart(make_app: MakeApp) -> None:
    app, server = make_app()
    HNLane(app).search("kite", None, None, 10)
    HNLane(app).search("kite", None, None, 10)
    assert server.times[1] - server.times[0] == pytest.approx(1.0)


# -------------------------------------------------------------- the answer


def test_the_fixture_maps_to_hits(make_app: MakeApp) -> None:
    app, _ = make_app()
    result = HNLane(app).search("kite", None, None, 10)
    assert (result.status, result.reason) == ("searched", "")
    assert result.notes == [POPULATION_NOTE]
    assert result.window == (None, None)
    assert [hit.page.url for hit in result.hits] == [KITESIM, DIAMOND, WIKI]
    assert [hit.score for hit in result.hits] == pytest.approx([1.0, 2 / 3, 1 / 3])
    first = result.hits[0]
    assert first.lane == "hn"
    assert (first.evidence_basis, first.evidence_count) == ("post", 1)
    assert first.evidence_date == "2010-01-01T00:00:00Z"
    assert first.extra == {"points": 57, "num_comments": 12, "hn_id": "9000001"}
    page = first.page
    assert (page.title, page.host, page.source) == (
        "Show HN: a kite simulator", "kitesim.example.com", "hn",
    )  # fmt: skip
    assert (page.date_basis, page.capture_ts, page.dateline) == ("unknown", None, None)


def test_the_window_filters_posts(make_app: MakeApp) -> None:
    app, _ = make_app()
    result = HNLane(app).search("kite", "2010", "2010", 10)
    assert [hit.page.url for hit in result.hits] == [KITESIM, DIAMOND]
    assert result.window == ("2010-01-01", "2010-12-31")
    assert [hit.score for hit in result.hits] == pytest.approx([1.0, 2 / 3])


def test_posts_of_one_address_are_grouped(make_app: MakeApp) -> None:
    data = with_stories(
        story(url=WIKI, title="The kite wiki", created_at_i=1293840000, points=4,
              num_comments=0, objectID="9000010"),
        story(url=DIAMOND, created_at_i=1275350400, objectID="9000011"),
        story(url="https://www.kites.example.net", title="Kite wiki again",
              created_at_i=1262304000, points=10, num_comments=5, objectID="9000012"),
        story(url="http://kites.example.net/#top", created_at_i=1270000000, points="many",
              num_comments=None, objectID="9000013"),
    )  # fmt: skip
    app, _ = make_app(reply(data))
    hits = HNLane(app).search("kite", None, None, 10).hits
    assert [hit.page.url for hit in hits] == [WIKI, DIAMOND]
    wiki = hits[0]
    assert wiki.evidence_count == 3
    assert wiki.evidence_date == "2010-01-01T00:00:00Z"  # the earliest post, never None
    assert wiki.page.title == "The kite wiki"  # the first post's title
    assert wiki.extra == {"points": 14, "num_comments": 5, "hn_id": "9000010"}
    assert [hit.score for hit in hits] == [1.0, 3 / 4]


def test_posts_without_an_address_or_a_time_are_dropped(make_app: MakeApp) -> None:
    data = with_stories(
        story(url=None, title="Ask HN: which kite?"),
        story(url=""),
        story(url="   "),
        story(url="ftp://files.example.com/kite.txt"),
        story(url="http://"),
        story(created_at_i=None),
        story(created_at_i="1262304000"),
        story(created_at_i=1262304000.5),
        story(created_at_i=True),
        story(created_at_i=10**20),
        "not a story",
        story(url="http://keep.example.org/", created_at_i=1262304000.0, objectID=None,
              title=None, points=None, num_comments=None),
    )  # fmt: skip
    app, _ = make_app(reply(data))
    hits = HNLane(app).search("kite", None, None, 10).hits
    assert [hit.page.url for hit in hits] == ["http://keep.example.org/"]
    hit = hits[0]
    assert hit.score == pytest.approx(1 / 12)
    assert hit.extra == {"points": 0, "num_comments": 0}  # no story id to give
    assert (hit.page.title, hit.evidence_date) == (None, "2010-01-01T00:00:00Z")


def test_at_most_limit_hits(make_app: MakeApp) -> None:
    app, _ = make_app()
    assert [hit.page.url for hit in HNLane(app).search("kite", None, None, 2).hits] == [
        KITESIM, DIAMOND,
    ]  # fmt: skip


def test_no_author_or_tags_reach_a_hit(make_app: MakeApp, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(models, "scrub_identifiers", lambda row: dict(row))  # no safety net
    data = answer()
    data["hits"][0]["author_x"] = "fixtureuser_x"
    assert "author_fixtureuser_a" in json.dumps(data)  # control: the answer has them
    app, _ = make_app(reply(data))
    hits = HNLane(app).search("kite", None, None, 10).hits
    assert len(hits) == 3
    for hit in hits:
        assert set(hit.extra) == {"points", "num_comments", "hn_id"}
        text = json.dumps(hit.to_dict())
        assert "fixtureuser" not in text and "_tags" not in text and "author" not in text


def test_the_licence_gate_drops_every_hit_in_shared_mode(make_app: MakeApp) -> None:
    app, _ = make_app()
    hits = HNLane(app).search("kite", "2010", "2011", 10).hits
    window = Window.of("2010", "2011")
    assert len(hits) == 3
    assert finish_hits(app, hits, window, "shared") == []
    local = finish_hits(app, hits, window, "local")
    assert [hit.page.url for hit in local] == [KITESIM, DIAMOND, WIKI]
    assert {hit.label for hit in local} == {"U"}


def test_build_refuses_it_in_shared_mode(make_app: MakeApp) -> None:
    app, server = make_app()
    shared = build(app, "shared", ["hn"])[0]
    assert (shared.status, shared.reason, shared.lane) == ("not_enabled", REASON_LICENCE, None)
    local = build(app, "local", ["hn"])[0]
    assert local.status == "ready" and isinstance(local.lane, HNLane)
    assert server.calls == 0


def test_turned_off_sends_nothing(make_app: MakeApp) -> None:
    app, server = make_app(enable_hn=False)
    lane = HNLane(app)
    assert lane.available(app) == (False, REASON_DISABLED)
    assert build(app, "local", ["hn"])[0].status == "not_enabled"
    result = lane.search("kite", None, None, 10)
    assert (result.status, result.reason, result.hits) == ("not_enabled", REASON_DISABLED, [])
    assert server.calls == 0


# ---------------------------------------------------------------- failures


def test_a_429_holds_hn_only(make_app: MakeApp) -> None:
    app, server = make_app(reply({}, status=429))
    lane = HNLane(app)
    result = lane.search("kite", None, None, 10)
    assert result.status in ("rate_limited", "upstream_cooldown")
    assert result.hits == [] and result.retry_after_s == pytest.approx(900.0)
    assert set(app.net.holds()) == {"hn.algolia.com"}
    assert lane.search("kite", None, None, 10).status in ("rate_limited", "upstream_cooldown")
    assert server.calls == 1


@pytest.mark.parametrize("status", [500, 503, 403, 404])
def test_a_status_other_than_200_is_an_error(make_app: MakeApp, status: int) -> None:
    app, _ = make_app(reply(answer(), status=status))
    result = HNLane(app).search("kite", None, None, 10)
    assert (result.status, result.reason, result.hits) == (
        "error", f"Hacker News search answered HTTP {status}", [],
    )  # fmt: skip


@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"hits": {}}', b"{}", b"null", b"\xff"])
def test_an_unreadable_answer_is_an_error(make_app: MakeApp, body: bytes) -> None:
    app, _ = make_app(lambda request: httpx.Response(200, content=body))
    result = HNLane(app).search("kite", None, None, 10)
    assert (result.status, result.reason, result.hits) == ("error", REASON_UNREADABLE, [])


def test_an_empty_answer_is_searched(make_app: MakeApp) -> None:
    app, _ = make_app(reply(with_stories()))
    result = HNLane(app).search("kite", None, None, 10)
    assert (result.status, result.hits, result.notes) == ("searched", [], [POPULATION_NOTE])


def test_offline_skips_with_no_request(make_app: MakeApp) -> None:
    app, server = make_app()
    for _ in range(3):
        app.net.uplink.record_failure(None)
    result = HNLane(app).search("kite", None, None, 10)
    assert (result.status, result.reason) == ("skipped_offline", "offline")
    assert server.calls == 0


def test_a_daily_limit_of_zero_sends_nothing(make_app: MakeApp) -> None:
    app, server = make_app(daily_lane_requests={"hn": 0})
    result = HNLane(app).search("kite", None, None, 10)
    assert result.status == "skipped_budget"
    assert result.retry_after_s is not None and result.retry_after_s > 0
    assert server.calls == 0


@pytest.mark.parametrize(
    ("failure", "status"), [(httpx.ConnectError, "error"), (httpx.ReadTimeout, "timeout")]
)
def test_transport_failures_become_results(make_app: MakeApp, failure: type[httpx.TransportError],
                                           status: str) -> None:  # fmt: skip
    app, _ = make_app(fail_with(failure))
    result = HNLane(app).search("kite", None, None, 10)
    assert (result.status, result.hits) == (status, [])
    assert "algolia" not in result.reason and "http" not in result.reason


@pytest.mark.parametrize(
    ("query", "date_from", "date_to", "limit"),
    [("", None, None, 10), ("  ", None, None, 10), ("q" * 501, None, None, 10),
     ("kite", None, None, 0), ("kite", None, None, 501), ("kite", "2010-13", None, 10),
     ("kite", "2011", "2010", 10), ("kite", 1262304000.0, None, 10)],
)  # fmt: skip
def test_argument_errors_send_nothing(make_app: MakeApp, query: Any, date_from: Any, date_to: Any,
                                      limit: Any) -> None:  # fmt: skip
    app, server = make_app()
    with pytest.raises(ValueError):
        HNLane(app).search(query, date_from, date_to, limit)
    assert server.calls == 0
