"""The Arquivo.pt lane (pastsearch/lanes/arquivo.py): one paced, counted request per search.

Every request goes to an httpx.MockTransport; nothing reaches arquivo.pt.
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
from pastsearch.lanes import REASON_DISABLED, Lane, Window, build, finish_hits
from pastsearch.lanes.arquivo import REASON_UNREADABLE, TEXTSEARCH_URL, ArquivoLane, clean_text
from tests.helpers import FakeClock, FakeServer, Responder, fail_with

FIXTURE = Path(__file__).parent / "fixtures" / "arquivo_textsearch.json"

MakeApp = Callable[..., tuple[App, FakeServer]]


def answer() -> dict[str, Any]:
    """A fresh copy of the TextSearch fixture."""
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def reply(data: object, status: int = 200) -> Responder:
    body = json.dumps(data).encode()

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "arquivo.pt", f"unexpected request to {request.url.host}"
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


def item(**fields: Any) -> dict[str, Any]:
    """An answer item like the fixture's, with ``fields`` changed (None removes a field)."""
    base = copy.deepcopy(answer()["response_items"][0])
    for key, value in fields.items():
        if value is None:
            base.pop(key, None)
        else:
            base[key] = value
    return base


def with_items(*items: dict[str, Any]) -> dict[str, Any]:
    data = answer()
    data["response_items"] = list(items)
    return data


# ------------------------------------------------------------- the request


def test_the_lane_is_what_the_protocol_says(make_app: MakeApp) -> None:
    app, server = make_app()
    lane = ArquivoLane(app)
    assert (lane.name, lane.source_id, lane.remote) == ("arquivo", "arquivo", True)
    assert lane.available(app) == (True, "")
    typed: Lane = lane
    assert typed is lane
    assert server.calls == 0  # building and asking send nothing


@pytest.mark.parametrize(
    ("date_from", "date_to", "bounds"),
    [
        (None, None, []),
        ("2005", None, [("from", "20050101000000")]),
        (None, "2007", [("to", "20071231235959")]),
        ("2005-06", "2007-02-03", [("from", "20050601000000"), ("to", "20070203235959")]),
    ],
)
def test_the_exact_parameters(make_app: MakeApp, date_from: Any, date_to: Any,
                              bounds: list[tuple[str, str]]) -> None:  # fmt: skip
    app, server = make_app()
    ArquivoLane(app).search("  papagaios de papel ", date_from, date_to, 20)
    assert server.calls == 1
    request = server.requests[0]
    assert str(request.url.copy_with(query=None)) == TEXTSEARCH_URL
    assert request.method == "GET"
    assert request.url.params.multi_items() == [
        ("q", "papagaios de papel"), *bounds, ("maxItems", "20"), ("prettyPrint", "false"),
    ]  # fmt: skip


@pytest.mark.parametrize(("limit", "sent"), [(1, "1"), (499, "499"), (500, "500")])
def test_max_items_follows_the_limit_up_to_500(make_app: MakeApp, limit: int, sent: str) -> None:
    app, server = make_app()
    ArquivoLane(app).search("papagaios", None, None, limit)
    assert dict(server.requests[0].url.params.multi_items())["maxItems"] == sent


def test_one_request_per_search(make_app: MakeApp) -> None:
    app, server = make_app()
    lane = ArquivoLane(app)
    for n in range(3):
        lane.search("papagaios", None, None, 10)
        assert server.calls == n + 1


def test_two_searches_are_paced_one_second_apart(make_app: MakeApp, clock: FakeClock) -> None:
    app, server = make_app()
    lane = ArquivoLane(app)
    lane.search("papagaios", None, None, 10)
    lane.search("papagaios", None, None, 10)
    assert server.times[1] - server.times[0] == pytest.approx(1.0)


# -------------------------------------------------------------- the answer


def test_the_fixture_maps_to_hits(make_app: MakeApp) -> None:
    app, _ = make_app()
    result = ArquivoLane(app).search("papagaios", "2005", "2007", 10)
    assert (result.status, result.reason, result.notes) == ("searched", "", [])
    assert result.window == ("2005-01-01", "2007-12-31")
    first, second = result.hits
    page = first.page
    assert page.url == "http://papagaios.example.org/diario/"
    assert page.host == "papagaios.example.org"
    assert page.title == "Papagaios de papel - diario"
    assert page.snippet == "Como construir papagaios de papel com cana e cola..."
    assert (page.source, page.date_basis, page.digest) == ("arquivo", "capture", None)
    assert page.capture_ts == "2006-04-03T10:15:00Z"
    assert page.replay_url == (
        "https://arquivo.pt/wayback/20060403101500/http://papagaios.example.org/diario/"
    )
    assert first.extra == {
        "raw_url": "https://arquivo.pt/noFrame/replay/20060403101500id_/"
        "http://papagaios.example.org/diario/"
    }
    assert (first.lane, first.evidence_basis, first.evidence_date) == ("arquivo", None, None)
    assert [first.score, second.score] == [1.0, 0.5]
    assert second.page.url == "http://festa.example.com/papagaios.html"
    assert second.page.snippet == "O festival de papagaios realiza-se em maio..."


def test_html_is_stripped_from_title_and_snippet(make_app: MakeApp) -> None:
    data = with_items(
        item(title="<b>Kites &amp; papagaios</b>\n   <i>di&aacute;rio</i>",
             snippet="<em>papagaios</em> &lt;3 &#38; <em>cana</em>\t\t"),
    )  # fmt: skip
    app, _ = make_app(reply(data))
    page = ArquivoLane(app).search("papagaios", None, None, 10).hits[0].page
    assert page.title == "Kites & papagaios diário"
    assert page.snippet == "papagaios <3 & cana"
    assert clean_text("  <br/>  ") is None
    assert clean_text(42) is None


def test_items_that_cannot_be_used_are_dropped(make_app: MakeApp) -> None:
    good = item(originalURL="http://keep.example.com/", tstamp="20060101000000")
    data = with_items(
        item(originalURL="http://pdf.example.com/a.pdf", mimeType="application/pdf"),
        item(originalURL=None),
        item(originalURL="ftp://files.example.com/"),
        item(originalURL="http://notime.example.com/", tstamp=None),
        item(originalURL="http://short.example.com/", tstamp="2006"),
        item(originalURL="http://bad.example.com/", tstamp="20061399000000"),
        item(originalURL="http://late.example.com/", tstamp="20090101000000"),
        "not an item",
        good,
        item(originalURL="http://www.keep.example.com", tstamp="20060505000000"),  # same url_key
        item(originalURL="http://nomime.example.com/", mimeType=None),
        item(originalURL="http://xhtml.example.com/", mimeType="application/xhtml+xml"),
    )
    app, _ = make_app(reply(data))
    result = ArquivoLane(app).search("papagaios", "2005", "2007", 10)
    assert [hit.page.url for hit in result.hits] == [
        "http://keep.example.com/", "http://nomime.example.com/", "http://xhtml.example.com/",
    ]  # fmt: skip
    total = 12
    assert [hit.score for hit in result.hits] == [(total - 8) / total, (total - 10) / total,
                                                  (total - 11) / total]  # fmt: skip
    # The out-of-window item is kept when the window is open.
    open_result = ArquivoLane(app).search("papagaios", None, None, 10)
    assert "http://late.example.com/" in [hit.page.url for hit in open_result.hits]


def test_at_most_limit_hits(make_app: MakeApp) -> None:
    app, _ = make_app()
    result = ArquivoLane(app).search("papagaios", None, None, 1)
    assert [hit.page.url for hit in result.hits] == ["http://papagaios.example.org/diario/"]


def test_links_off_arquivo_are_not_passed_on(make_app: MakeApp) -> None:
    data = with_items(
        item(linkToArchive="https://elsewhere.example.net/replay/x",
             linkToOriginalFile="javascript:alert(1)"),
    )  # fmt: skip
    app, _ = make_app(reply(data))
    hit = ArquivoLane(app).search("papagaios", None, None, 10).hits[0]
    assert hit.page.replay_url is None
    assert hit.extra == {}


def test_the_lane_itself_copies_no_person_field(make_app: MakeApp,
                                                monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    monkeypatch.setattr(models, "scrub_identifiers", lambda row: dict(row))  # no safety net
    data = with_items(item(author="someone", _tags=["author_someone"], user_id="u1"))
    app, _ = make_app(reply(data))
    hit = ArquivoLane(app).search("papagaios", None, None, 10).hits[0]
    assert set(hit.extra) == {"raw_url"}
    assert "someone" not in json.dumps(hit.to_dict())


def test_hits_survive_the_shared_gate(make_app: MakeApp) -> None:
    app, _ = make_app()
    hits = ArquivoLane(app).search("papagaios", "2005", "2007", 10).hits
    finished = finish_hits(app, hits, Window.of("2005", "2007"), "shared")
    assert [hit.page.url for hit in finished] == [hit.page.url for hit in hits]
    assert all(hit.hit_id for hit in finished)


def test_build_makes_it_ready_in_both_modes(make_app: MakeApp) -> None:
    app, server = make_app()
    for mode in ("shared", "local"):
        plan = build(app, mode, ["arquivo"])[0]
        assert plan.status == "ready" and isinstance(plan.lane, ArquivoLane)
    off, _ = make_app(enable_arquivo=False)
    plan = build(off, "local", ["arquivo"])[0]
    assert (plan.status, plan.reason) == ("not_enabled", REASON_DISABLED)
    assert server.calls == 0


def test_turned_off_sends_nothing(make_app: MakeApp) -> None:
    app, server = make_app(enable_arquivo=False)
    lane = ArquivoLane(app)
    assert lane.available(app) == (False, REASON_DISABLED)
    result = lane.search("papagaios", None, None, 10)
    assert (result.status, result.reason, result.hits) == ("not_enabled", REASON_DISABLED, [])
    assert server.calls == 0


# ---------------------------------------------------------------- failures


def test_a_429_holds_arquivo_only(make_app: MakeApp) -> None:
    app, server = make_app(reply({}, status=429))
    lane = ArquivoLane(app)
    result = lane.search("papagaios", None, None, 10)
    assert result.status in ("rate_limited", "upstream_cooldown")
    assert result.hits == [] and result.retry_after_s == pytest.approx(900.0)
    assert "arquivo.pt" not in result.reason
    assert set(app.net.holds()) == {"arquivo.pt"}
    again = lane.search("papagaios", None, None, 10)
    assert again.status in ("rate_limited", "upstream_cooldown")
    assert server.calls == 1  # the hold stopped the second request


@pytest.mark.parametrize("status", [500, 503, 403, 404])
def test_a_status_other_than_200_is_an_error(make_app: MakeApp, status: int) -> None:
    app, server = make_app(reply(answer(), status=status))
    result = ArquivoLane(app).search("papagaios", None, None, 10)
    assert (result.status, result.reason, result.hits) == (
        "error", f"Arquivo.pt answered HTTP {status}", [],
    )  # fmt: skip
    assert server.calls == 1


@pytest.mark.parametrize(
    "body", [b"not json", b"\xff\xfe\x00", b"[]", b'{"response_items": {}}', b"{}", b"null"]
)
def test_an_unreadable_answer_is_an_error(make_app: MakeApp, body: bytes) -> None:
    app, _ = make_app(lambda request: httpx.Response(200, content=body))
    result = ArquivoLane(app).search("papagaios", None, None, 10)
    assert (result.status, result.reason, result.hits) == ("error", REASON_UNREADABLE, [])


def test_an_empty_answer_is_searched(make_app: MakeApp) -> None:
    app, _ = make_app(reply(with_items()))
    result = ArquivoLane(app).search("papagaios", None, None, 10)
    assert (result.status, result.hits) == ("searched", [])


def test_offline_skips_with_no_request(make_app: MakeApp) -> None:
    app, server = make_app()
    for _ in range(3):
        app.net.uplink.record_failure(None)
    result = ArquivoLane(app).search("papagaios", None, None, 10)
    assert (result.status, result.reason, result.hits) == ("skipped_offline", "offline", [])
    assert server.calls == 0


def test_a_daily_limit_of_zero_sends_nothing(make_app: MakeApp, cfg: Config) -> None:
    app, server = make_app(daily_lane_requests={"arquivo": 0})
    result = ArquivoLane(app).search("papagaios", None, None, 10)
    assert result.status == "skipped_budget"
    assert result.retry_after_s is not None and result.retry_after_s > 0
    assert server.calls == 0
    control, control_server = make_app()
    assert ArquivoLane(control).search("papagaios", None, None, 10).status == "searched"
    assert control_server.calls == 1


def test_the_daily_counter_is_spent(make_app: MakeApp) -> None:
    app, _ = make_app(daily_lane_requests={"arquivo": 2})
    lane = ArquivoLane(app)
    assert lane.search("papagaios", None, None, 10).status == "searched"
    assert lane.search("papagaios", None, None, 10).status == "searched"
    assert lane.search("papagaios", None, None, 10).status == "skipped_budget"


@pytest.mark.parametrize(
    ("failure", "status"), [(httpx.ConnectError, "error"), (httpx.ReadTimeout, "timeout")]
)
def test_transport_failures_become_results(make_app: MakeApp, failure: type[httpx.TransportError],
                                           status: str) -> None:  # fmt: skip
    app, _ = make_app(fail_with(failure))
    result = ArquivoLane(app).search("papagaios", None, None, 10)
    assert (result.status, result.hits) == (status, [])
    assert "arquivo" not in result.reason and "http" not in result.reason


@pytest.mark.parametrize(
    ("query", "date_from", "date_to", "limit"),
    [("", None, None, 10), ("  ", None, None, 10), ("q" * 501, None, None, 10),
     ("papagaios", None, None, 0), ("papagaios", None, None, 501), ("papagaios", "2005-13", None, 10),
     ("papagaios", "2007", "2005", 10), (b"papagaios", None, None, 10)],
)  # fmt: skip
def test_argument_errors_send_nothing(make_app: MakeApp, query: Any, date_from: Any, date_to: Any,
                                      limit: Any) -> None:  # fmt: skip
    app, server = make_app()
    with pytest.raises(ValueError):
        ArquivoLane(app).search(query, date_from, date_to, limit)
    assert server.calls == 0
