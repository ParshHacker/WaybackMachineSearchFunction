"""The Wayback client (contract section 7.3). Offline: every answer comes from a MockTransport.

The App is built as in tests/test_app.py (contract 3.8), with a fake clock, so
the daily limits, holds, budgets and caches are the real ones. ``Archive``
below stands in for the three Archive endpoints the client may call; any
other request fails the test.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from pastsearch.app import App
from pastsearch.config import Config
from pastsearch.models import Page
from pastsearch.net import (
    BudgetExhausted,
    CapExceeded,
    Excluded,
    NetError,
    NotArchived,
    RateLimited,
    ensure_budget,
)
from pastsearch.store import StoredRecordUnreadable
from pastsearch.surt import urlkey_guess
from pastsearch.util import sha1_b32
from pastsearch.wayback import (
    AVAILABILITY_URL,
    CDX_FIELDS,
    CDX_URL,
    CdxRow,
    Memento,
    Version,
    Wayback,
    raw_url,
    replay_url,
)
from tests.helpers import DAY, FakeClock, FakeServer, Responder

FIXTURES = Path(__file__).parent / "fixtures"
KITE = "http://lanterns.example.org/2005/03/kite-day.html"
FL = ",".join(CDX_FIELDS)
HEADER = list(CDX_FIELDS)
HTML = b"<html><head><title>Kite day</title></head><body><p>Kites in March.</p></body></html>"

Handler = Callable[[httpx.Request], httpx.Response]


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def json_answer(data: object, status: int = 200) -> Handler:
    return lambda request: httpx.Response(status, json=data)


def status_answer(status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> Handler:
    return lambda request: httpx.Response(status, content=body, headers=headers)


def html_answer(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=HTML, headers={"Content-Type": "text/html; charset=utf-8"})


def cdx_line(
    ts: str,
    original: str = KITE,
    digest: str = "AAAA",
    status: str = "200",
    length: str = "100",
) -> list[str]:
    return [urlkey_guess(original), ts, original, "text/html", status, digest, length]


class Archive:
    """The Archive's CDX, availability and replay endpoints; any other request fails the test.

    ``elsewhere``, when a test sets it, answers requests to hosts outside the
    Archive (only a redirect can send one there).
    """

    def __init__(self) -> None:
        self.cdx: Handler = json_answer(load("wayback_cdx_exact.json"))
        self.available: Handler = json_answer(load("wayback_availability_found.json"))
        self.replay: Handler = html_answer
        self.elsewhere: Handler | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "web.archive.org" and path == "/cdx/search/cdx":
            return self.cdx(request)
        if host == "archive.org" and path == "/wayback/available":
            return self.available(request)
        if host == "web.archive.org" and re.match(r"^/web/[0-9]{14}id_/", path):
            return self.replay(request)
        if self.elsewhere is not None and not host.endswith("archive.org"):
            return self.elsewhere(request)
        raise AssertionError(f"unexpected request to {request.url}")


def make_app(
    cfg: Config, clock: FakeClock, respond: Responder | None = None
) -> tuple[App, FakeServer]:
    server = FakeServer(clock, respond)
    app = App(cfg, httpx.MockTransport(server), clock=clock, sleep=clock.sleep, wall_clock=clock)
    return app, server


@dataclass
class Env:
    app: App
    server: FakeServer
    archive: Archive
    wb: Wayback
    clock: FakeClock

    def params(self, index: int = -1) -> list[tuple[str, str]]:
        return self.server.requests[index].url.params.multi_items()

    def archive_requests(self) -> int:
        return sum(
            1
            for host in self.server.hosts()
            if host == "archive.org" or host.endswith(".archive.org")
        )

    def entries(self) -> list[str]:
        return [entry.reason for entry in self.app.exclusions.entries()]

    def store_wayback_page(self, url: str = KITE, ts: str = "2005-04-01T12:00:00Z") -> str:
        """Store a captured body for ``url``; returns its digest."""
        page = Page(url=url, host="", source="wayback", capture_ts=ts)
        self.app.store.add_page(
            page, "Kites in March.", raw=HTML, http_headers=[("Content-Type", "text/html")]
        )
        return sha1_b32(HTML)


@pytest.fixture
def env(cfg: Config, clock: FakeClock) -> Iterator[Env]:
    archive = Archive()
    app, server = make_app(cfg, clock, archive)
    wb = Wayback(app.net, app.store, app.cfg, exclusions=app.exclusions)
    try:
        yield Env(app, server, archive, wb, clock)
    finally:
        app.close()


def base_params(
    url: str = KITE, match_type: str = "exact", limit: int = 100
) -> list[tuple[str, str]]:
    return [
        ("url", url),
        ("output", "json"),
        ("matchType", match_type),
        ("fl", FL),
        ("limit", str(limit)),
    ]


# ------------------------------------------------------------------- cdx


def test_cdx_sends_the_exact_parameter_list(env: Env) -> None:
    with ensure_budget(6):
        env.wb.cdx(KITE, date_from="2005", date_to="2006-06", limit=50, mime="text/html")
    request = env.server.requests[0]
    assert (request.url.scheme, request.url.host, request.url.path) == (
        "https",
        "web.archive.org",
        "/cdx/search/cdx",
    )
    assert str(request.url).startswith(CDX_URL + "?")
    assert env.params() == [
        *base_params(limit=50),
        ("from", "20050101000000"),
        ("to", "20060630235959"),
        ("filter", "statuscode:200"),
        ("filter", "mimetype:text/html"),
        ("collapse", "digest"),
    ]


@pytest.mark.parametrize(
    ("given", "extra"),
    [
        ({}, []),
        ({"date_from": "2005"}, [("from", "20050101000000")]),
        ({"date_to": "2005"}, [("to", "20051231235959")]),
        ({"status": "200"}, [("filter", "statuscode:200")]),
        ({"status": "404"}, [("filter", "statuscode:404")]),
        ({"mime": "text/html"}, [("filter", "mimetype:text/html")]),
        ({"collapse": "timestamp:8"}, [("collapse", "timestamp:8")]),
    ],
)
def test_cdx_leaves_out_each_optional_parameter_when_none(
    env: Env, given: dict[str, Any], extra: list[tuple[str, str]]
) -> None:
    kwargs: dict[str, Any] = {"status": None, "collapse": None, **given}
    with ensure_budget(6):
        env.wb.cdx(KITE, **kwargs)
    assert env.params() == [*base_params(), *extra]


def test_cdx_returns_rows_with_every_field(env: Env) -> None:
    with ensure_budget(6):
        rows = env.wb.cdx(KITE)
    assert len(rows) == 5
    first = rows[0]
    assert first == CdxRow(
        urlkey="org,example,lanterns)/2005/03/kite-day.html",
        timestamp="20050401120000",
        original=KITE,
        mimetype="text/html",
        statuscode="200",
        digest="HPRUP4VD2JZCEUMLFTRZIGX46VHPKPEB",
        length=2101,
    )
    assert first.capture_ts == "2005-04-01T12:00:00Z"
    assert [row.statuscode for row in rows] == ["200", "200", "200", "301", "404"]


def test_a_cached_cdx_answer_makes_no_request_and_spends_nothing(env: Env) -> None:
    with ensure_budget(6):
        first = env.wb.cdx(KITE)
    remaining = env.app.store.budget_remaining()
    with ensure_budget(6) as budget:
        second = env.wb.cdx(KITE)
    assert env.server.calls == 1
    assert budget.used == 0
    assert env.app.store.budget_remaining() == remaining
    assert second == first


def test_the_cdx_cache_expires_after_its_lifetime(env: Env) -> None:
    with ensure_budget(6):
        env.wb.cdx(KITE)
    env.clock.advance(env.app.cfg.cdx_cache_ttl_days * DAY - 10)
    with ensure_budget(6):
        env.wb.cdx(KITE)
    assert env.server.calls == 1
    env.clock.advance(20)
    with ensure_budget(6):
        env.wb.cdx(KITE)
    assert env.server.calls == 2


def test_another_query_is_another_cache_entry(env: Env) -> None:
    with ensure_budget(6):
        env.wb.cdx(KITE)
        env.wb.cdx(KITE, limit=99)
    assert env.server.calls == 2


def test_cdx_rows_are_counted_to_the_daily_row_budget(env: Env) -> None:
    before = env.app.store.budget_remaining()["cdx_rows"]
    with ensure_budget(6):
        env.wb.cdx(KITE)
    assert env.app.store.budget_remaining()["cdx_rows"] == before - 5


def test_dash_and_empty_fields_become_none(env: Env) -> None:
    env.archive.cdx = json_answer(
        [
            HEADER,
            [urlkey_guess(KITE), "20050401120000", KITE, "-", "-", "-", "-"],
            [urlkey_guess(KITE), "20050402120000", KITE, "", "", "", ""],
            [urlkey_guess(KITE), "20050403120000", KITE, "text/html", "200", "D", "12x"],
        ]
    )
    with ensure_budget(6):
        rows = env.wb.cdx(KITE)
    assert [(r.mimetype, r.statuscode, r.digest, r.length) for r in rows] == [
        (None, None, None, None),
        (None, None, None, None),
        ("text/html", "200", "D", None),
    ]


def test_fields_are_mapped_by_header_name(env: Env) -> None:
    shuffled = ["length", "digest", "original", "statuscode", "timestamp", "mimetype", "urlkey"]
    line = dict(zip(HEADER, cdx_line("20050401120000", digest="XYZ", length="77"), strict=True))
    env.archive.cdx = json_answer([shuffled, [line[name] for name in shuffled]])
    with ensure_budget(6):
        rows = env.wb.cdx(KITE)
    assert rows == [
        CdxRow(urlkey_guess(KITE), "20050401120000", KITE, "text/html", "200", "XYZ", 77)
    ]


def test_a_field_the_header_does_not_name_is_none(env: Env) -> None:
    env.archive.cdx = json_answer(
        [["timestamp", "original", "urlkey"], ["20050401120000", KITE, urlkey_guess(KITE)]]
    )
    with ensure_budget(6):
        rows = env.wb.cdx(KITE)
    assert rows == [CdxRow(urlkey_guess(KITE), "20050401120000", KITE, None, None, None, None)]


@pytest.mark.parametrize("body", [b"", b"  \n", b"[]", json.dumps([HEADER]).encode()])
def test_empty_and_header_only_answers_give_no_rows(env: Env, body: bytes) -> None:
    env.archive.cdx = status_answer(200, body)
    with ensure_budget(6):
        assert env.wb.cdx(KITE) == []


def test_lines_shorter_than_the_header_are_dropped(env: Env) -> None:
    # The prefix fixture ends with the resume-key marker [] and the key itself.
    env.archive.cdx = json_answer(load("wayback_cdx_prefix.json"))
    with ensure_budget(6):
        rows = env.wb.cdx("http://kites.example.net/", match_type="prefix")
    assert [row.original for row in rows] == [
        "http://kites.example.net/",
        "http://kites.example.net/build/diamond.html",
        "http://kites.example.net/build/diamond.html",
        "http://kites.example.net/build/old.html",
    ]


def test_a_truncated_line_is_dropped_and_the_rest_kept(env: Env) -> None:
    env.archive.cdx = json_answer(
        [HEADER, cdx_line("20050401120000")[:5], cdx_line("20050402120000")]
    )
    with ensure_budget(6):
        rows = env.wb.cdx(KITE)
    assert [row.timestamp for row in rows] == ["20050402120000"]


def test_an_unreadable_line_is_skipped_and_the_rest_kept(env: Env) -> None:
    env.archive.cdx = json_answer(
        [
            HEADER,
            cdx_line("2005-04-01"),  # not 14 digits
            cdx_line("20051301000000"),  # no month 13
            cdx_line("20050401120000"),
            [*cdx_line("20050402120000")[:6], 3.5],  # a cell no CDX line holds
            [*cdx_line("20050403120000")[:2], "", *cdx_line("x")[3:]],  # no original
        ]
    )
    with ensure_budget(6):
        rows = env.wb.cdx(KITE)
    assert [row.timestamp for row in rows] == ["20050401120000"]


def test_numbers_and_nulls_in_cells_are_read_as_the_cdx_text(env: Env) -> None:
    env.archive.cdx = json_answer(
        [HEADER, [urlkey_guess(KITE), 20050401120000, KITE, None, 200, None, 2101]]
    )
    with ensure_budget(6):
        rows = env.wb.cdx(KITE)
    assert rows == [CdxRow(urlkey_guess(KITE), "20050401120000", KITE, None, "200", None, 2101)]


def test_an_empty_answer_is_cached_too(env: Env) -> None:
    env.archive.cdx = json_answer([HEADER])
    with ensure_budget(6):
        assert env.wb.cdx(KITE) == []
        assert env.wb.cdx(KITE) == []
    assert env.server.calls == 1


def test_a_403_to_an_exact_query_is_excluded_and_recorded(env: Env) -> None:
    env.archive.cdx = status_answer(403)
    with ensure_budget(6), pytest.raises(Excluded) as info:
        env.wb.cdx(KITE)
    assert "example" not in str(info.value)
    assert "http" not in str(info.value)
    assert env.entries() == ["observed_403"]
    assert env.app.exclusions.is_excluded(KITE)


@pytest.mark.parametrize("match_type", ["prefix", "host", "domain"])
def test_a_403_to_a_listing_is_a_net_error_and_records_nothing(env: Env, match_type: str) -> None:
    env.archive.cdx = status_answer(403)
    with ensure_budget(6), pytest.raises(NetError) as info:
        env.wb.cdx("http://kites.example.net/", match_type=match_type)
    assert not isinstance(info.value, Excluded)
    assert "kites" not in str(info.value)
    assert env.entries() == []


@pytest.mark.parametrize("code", [404, 500, 502])
def test_any_other_status_is_a_net_error(env: Env, code: int) -> None:
    env.archive.cdx = status_answer(code)
    with ensure_budget(6), pytest.raises(NetError) as info:
        env.wb.cdx(KITE)
    assert str(info.value) == f"the CDX API answered HTTP {code}"


@pytest.mark.parametrize(
    "body",
    [
        b"<html>not json</html>",
        b'{"rows": []}',
        b'["urlkey", "timestamp"]',
        json.dumps([["timestamp", "original"], ["20050401120000", KITE]]).encode(),
        json.dumps([[1, 2, 3]]).encode(),
    ],
)
def test_an_answer_that_is_not_cdx_json_is_a_net_error_and_not_cached(
    env: Env, body: bytes
) -> None:
    env.archive.cdx = status_answer(200, body)
    with ensure_budget(6), pytest.raises(NetError) as info:
        env.wb.cdx(KITE)
    assert str(info.value) == "the CDX API answer could not be read"
    env.archive.cdx = json_answer(load("wayback_cdx_exact.json"))
    with ensure_budget(6):
        assert len(env.wb.cdx(KITE)) == 5
    assert env.server.calls == 2


def test_errors_from_net_pass_through(env: Env) -> None:
    env.archive.cdx = status_answer(429, headers={"Retry-After": "120"})
    with ensure_budget(6), pytest.raises(RateLimited):
        env.wb.cdx(KITE)


def _spy_observe(env: Env, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []
    real = env.app.exclusions.observe_cdx

    def spy(url: str, status: int, rows: Any, *, held: Any = ()) -> int | None:
        calls.append((url, status, list(rows or []), list(held)))
        return real(url, status, rows, held=held)

    monkeypatch.setattr(env.app.exclusions, "observe_cdx", spy)
    return calls


@pytest.mark.parametrize(
    ("kwargs", "observed"),
    [
        ({"collapse": None, "status": None}, True),
        ({"collapse": None}, False),  # filtered to status 200: a redirect-only page lists none
        ({"collapse": None, "status": None, "match_type": "prefix"}, False),
        ({"collapse": None, "status": None, "date_from": "2005"}, False),
        ({"collapse": None, "status": "404"}, False),
        ({"collapse": None, "status": None, "mime": "text/html"}, False),
        ({"collapse": "digest", "status": None}, False),
        ({"collapse": None, "status": None, "limit": 5}, False),  # 5 rows: as many as the limit
    ],
)
def test_observe_cdx_is_called_only_for_complete_answers(
    env: Env, monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, Any], observed: bool
) -> None:
    calls = _spy_observe(env, monkeypatch)
    with ensure_budget(6):
        env.wb.cdx(KITE, **kwargs)
    assert bool(calls) is observed
    if observed:
        url, status, rows, held = calls[0]
        assert (url, status, len(rows), held) == (KITE, 200, 5, [])


def test_a_cached_complete_answer_is_not_observed_again(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _spy_observe(env, monkeypatch)
    with ensure_budget(6):
        env.wb.cdx(KITE, collapse=None, status=None)
    assert len(calls) == 1
    with ensure_budget(6):
        assert len(env.wb.cdx(KITE, collapse=None, status=None)) == 5
    assert env.server.calls == 1
    assert len(calls) == 1  # a cache hit observes nothing


def test_a_complete_empty_answer_records_a_vanished_capture_the_store_held(env: Env) -> None:
    env.store_wayback_page()
    env.archive.cdx = json_answer([HEADER])
    with ensure_budget(6):
        assert env.wb.cdx(KITE, collapse="digest", status=None) == []  # not complete
    assert env.entries() == []
    with ensure_budget(6):
        assert env.wb.cdx(KITE, collapse=None, status=None) == []
    assert env.entries() == ["observed_vanished"]
    assert env.app.exclusions.is_excluded(KITE, "2005-04-01T12:00:00Z")


def test_a_complete_answer_with_unreadable_lines_records_nothing(env: Env) -> None:
    env.store_wayback_page()
    env.archive.cdx = json_answer([HEADER, cdx_line("not-a-timestamp")])
    with ensure_budget(6):
        assert env.wb.cdx(KITE, collapse=None, status=None) == []
    assert env.entries() == []


def test_excluded_rows_are_filtered_out(env: Env) -> None:
    env.app.exclusions.add(KITE, "2005-09", "2005-09")
    with ensure_budget(6):
        rows = env.wb.cdx(KITE)
    assert [row.timestamp for row in rows] == [
        "20050401120000",
        "20060102000000",
        "20070611140500",
        "20090320010101",
    ]


def test_a_row_cached_before_its_exclusion_is_not_returned_afterwards(env: Env) -> None:
    with ensure_budget(6):
        assert len(env.wb.cdx(KITE)) == 5
    env.app.exclusions.add(KITE)
    with ensure_budget(6):
        assert env.wb.cdx(KITE) == []
    assert env.server.calls == 1


def test_without_a_ledger_nothing_is_filtered(env: Env) -> None:
    wb = Wayback(env.app.net, env.app.store, env.app.cfg)
    env.app.exclusions.add(KITE)
    with ensure_budget(6):
        assert len(wb.cdx(KITE)) == 5


@pytest.mark.parametrize(
    "kwargs",
    [
        {"match_type": "fuzzy"},
        {"match_type": None},
        {"limit": 0},
        {"limit": 10001},
        {"limit": True},
        {"limit": "5"},
        {"status": "20"},
        {"status": "abc"},
        {"status": 200},
        {"collapse": "timestamp:3"},
        {"collapse": "timestamp:15"},
        {"collapse": "length"},
        {"mime": "text html"},
        {"mime": ""},
        {"date_from": "2005-13"},
        {"date_from": "2006", "date_to": "2005"},
        {"date_to": 1.5},
        {"worker": "yes"},
    ],
)
def test_bad_cdx_arguments_raise_value_error_before_any_request(
    env: Env, kwargs: dict[str, Any]
) -> None:
    with ensure_budget(6), pytest.raises(ValueError):
        env.wb.cdx(KITE, **kwargs)
    assert env.server.calls == 0


@pytest.mark.parametrize("limit", [1, 10000])
def test_the_cdx_limit_bounds_are_allowed(env: Env, limit: int) -> None:
    with ensure_budget(6):
        env.wb.cdx(KITE, limit=limit)
    assert ("limit", str(limit)) in env.params()


# ----------------------------------------------------------- availability


def test_availability_finds_the_nearest_capture(env: Env) -> None:
    with ensure_budget(6):
        row = env.wb.availability(KITE)
    assert row == CdxRow(
        urlkey=urlkey_guess(KITE),
        timestamp="20050401120000",
        original=KITE,
        mimetype=None,
        statuscode="200",
        digest=None,
        length=None,
    )
    request = env.server.requests[0]
    assert str(request.url).startswith(AVAILABILITY_URL + "?")
    assert env.params() == [("url", KITE)]


def test_availability_sends_the_timestamp_of_when(env: Env) -> None:
    with ensure_budget(6):
        env.wb.availability(KITE, "2005-04-01")
    assert env.params() == [("url", KITE), ("timestamp", "20050401000000")]


@pytest.mark.parametrize("when", ["", "   "])
def test_a_blank_when_means_no_time(env: Env, when: str) -> None:
    with ensure_budget(6):
        env.wb.availability(KITE, when)
        env.wb.availability(KITE)  # the same cache entry
    assert env.server.calls == 1
    assert env.params() == [("url", KITE)]


def test_availability_not_found_is_none_and_cached(env: Env) -> None:
    env.archive.available = json_answer(load("wayback_availability_not_found.json"))
    with ensure_budget(6) as budget:
        assert env.wb.availability(KITE) is None
        assert env.wb.availability(KITE) is None
    assert env.server.calls == 1
    assert budget.used == 1


def test_availability_cache_is_kept_per_time(env: Env) -> None:
    with ensure_budget(6):
        env.wb.availability(KITE, "2005")
        env.wb.availability(KITE, "2005")
        env.wb.availability(KITE, "2006")
        env.wb.availability(KITE)
    assert env.server.calls == 3


def test_availability_cache_expires_after_its_lifetime(env: Env) -> None:
    with ensure_budget(6):
        env.wb.availability(KITE)
    env.clock.advance(env.app.cfg.availability_cache_ttl_days * DAY + 10)
    with ensure_budget(6):
        env.wb.availability(KITE)
    assert env.server.calls == 2


@pytest.mark.parametrize(
    "closest",
    [
        {"status": "200", "available": False, "timestamp": "20050401120000"},
        {"status": "200", "timestamp": "20050401120000"},
        None,
    ],
)
def test_a_capture_that_is_not_available_is_none(env: Env, closest: Any) -> None:
    env.archive.available = json_answer({"archived_snapshots": {"closest": closest}})
    with ensure_budget(6):
        assert env.wb.availability(KITE) is None


def test_an_excluded_nearest_capture_is_none(env: Env) -> None:
    env.app.exclusions.add(KITE, "2005", "2005")
    with ensure_budget(6):
        assert env.wb.availability(KITE) is None


def test_a_cached_capture_is_none_once_its_url_is_excluded(env: Env) -> None:
    with ensure_budget(6):
        assert env.wb.availability(KITE) is not None
    env.app.exclusions.add(KITE)
    with ensure_budget(6):
        assert env.wb.availability(KITE) is None
    assert env.server.calls == 1


@pytest.mark.parametrize("code", [404, 500])
def test_a_status_other_than_200_is_a_net_error_whatever_the_body(env: Env, code: int) -> None:
    env.archive.available = json_answer(load("wayback_availability_found.json"), code)
    with ensure_budget(6), pytest.raises(NetError) as info:
        env.wb.availability(KITE)
    assert str(info.value) == f"the availability API answered HTTP {code}"
    assert "lanterns" not in str(info.value)


@pytest.mark.parametrize(
    "handler",
    [
        status_answer(500),
        status_answer(200, b"<html></html>"),
        json_answer([1, 2]),
        json_answer({"url": KITE}),
        json_answer({"archived_snapshots": {"closest": "yes"}}),
        json_answer({"archived_snapshots": {"closest": {"available": True, "timestamp": "2005"}}}),
    ],
)
def test_an_unusable_availability_answer_is_a_net_error_and_not_cached(
    env: Env, handler: Handler
) -> None:
    env.archive.available = handler
    with ensure_budget(6), pytest.raises(NetError):
        env.wb.availability(KITE)
    env.archive.available = json_answer(load("wayback_availability_found.json"))
    with ensure_budget(6):
        assert env.wb.availability(KITE) is not None
    assert env.server.calls == 2


@pytest.mark.parametrize("when", ["2005-13", "yesterday", 1.5, True])
def test_an_unreadable_when_raises_value_error(env: Env, when: Any) -> None:
    with ensure_budget(6), pytest.raises(ValueError):
        env.wb.availability(KITE, when)
    assert env.server.calls == 0


# ---------------------------------------------------------------- memento


def test_memento_requests_the_raw_replay(env: Env) -> None:
    with ensure_budget(6):
        memento = env.wb.memento(KITE, "20050401120000")
    assert str(env.server.requests[0].url) == raw_url(KITE, "20050401120000")
    assert env.server.requests[0].url.path == f"/web/20050401120000id_/{KITE}"
    assert memento.url == KITE
    assert memento.timestamp == "20050401120000"
    assert memento.status == 200
    assert memento.body == HTML
    assert ("content-type", "text/html; charset=utf-8") in memento.headers
    assert memento.replay_url == f"https://web.archive.org/web/20050401120000/{KITE}"
    assert memento.raw_url == f"https://web.archive.org/web/20050401120000id_/{KITE}"


def test_memento_takes_any_readable_date(env: Env) -> None:
    with ensure_budget(6):
        memento = env.wb.memento(KITE, "2005-04-01")
    assert memento.timestamp == "20050401000000"
    assert env.server.requests[0].url.path.startswith("/web/20050401000000id_/")


def _redirect_to(ts: str, url: str = KITE) -> Handler:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith(f"/web/{ts}id_/"):
            return html_answer(request)
        return httpx.Response(302, headers={"Location": f"/web/{ts}id_/{url}"})

    return respond


def test_a_redirect_gives_the_served_timestamp_and_both_hops_count(env: Env) -> None:
    env.archive.replay = _redirect_to("20050402000000")
    with ensure_budget(6) as budget:
        memento = env.wb.memento(KITE, "20050401120000")
    assert budget.used == 2
    assert env.archive_requests() == 2
    assert memento.timestamp == "20050402000000"
    assert memento.raw_url == raw_url(KITE, "20050402000000")
    assert memento.replay_url == replay_url(KITE, "20050402000000")


def test_a_held_digest_is_read_from_the_store_with_no_request(env: Env) -> None:
    digest = env.store_wayback_page()
    with ensure_budget(6) as budget:
        memento = env.wb.memento(KITE, "20050401120000", digest=digest)
    assert env.server.calls == 0
    assert budget.used == 0
    assert memento.body == HTML
    assert memento.status == 200
    assert memento.timestamp == "20050401120000"
    assert ("Content-Type", "text/html") in memento.headers


def test_a_digest_held_only_as_text_still_makes_the_request(env: Env) -> None:
    digest = sha1_b32(HTML)
    page = Page(url=KITE, host="", source="wayback", capture_ts="2005-04-01T12:00:00Z")
    env.app.store.add_page(replace(page, digest=digest), "a snippet only")
    assert env.app.store.locate(digest) is not None
    with ensure_budget(6):
        memento = env.wb.memento(KITE, "20050401120000", digest=digest)
    assert env.server.calls == 1
    assert memento.body == HTML


def test_an_unreadable_stored_record_falls_back_to_the_request(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest = env.store_wayback_page()

    def unreadable(path: object, offset: object) -> dict[str, Any]:
        raise StoredRecordUnreadable("no WARC record starts there")

    monkeypatch.setattr(env.app.store, "read_warc_record", unreadable)
    with ensure_budget(6):
        memento = env.wb.memento(KITE, "20050401120000", digest=digest)
    assert env.server.calls == 1
    assert memento.body == HTML


def test_an_unknown_digest_makes_the_request(env: Env) -> None:
    with ensure_budget(6):
        env.wb.memento(KITE, "20050401120000", digest="ZZZZ")
    assert env.server.calls == 1


def test_an_excluded_url_makes_no_request(env: Env) -> None:
    env.app.exclusions.add(KITE, "2005", "2005")
    with ensure_budget(6), pytest.raises(Excluded) as info:
        env.wb.memento(KITE, "20050401120000")
    assert env.server.calls == 0
    assert "lanterns" not in str(info.value)
    with ensure_budget(6):  # another year is outside the exclusion
        env.wb.memento(KITE, "20060401120000")
    assert env.server.calls == 1


def test_an_excluded_url_is_refused_even_when_its_bytes_are_held(env: Env) -> None:
    digest = env.store_wayback_page()
    env.app.exclusions.add(KITE)
    with ensure_budget(6), pytest.raises(Excluded):
        env.wb.memento(KITE, "20050401120000", digest=digest)


def test_a_redirect_to_an_excluded_capture_time_is_excluded(env: Env) -> None:
    env.app.exclusions.add(KITE, "2006", "2006")
    env.archive.replay = _redirect_to("20060101000000")
    with ensure_budget(6), pytest.raises(Excluded):
        env.wb.memento(KITE, "20050401120000")


def test_a_redirect_to_an_excluded_address_is_excluded(env: Env) -> None:
    other = "http://hidden.example.net/page.html"
    env.app.exclusions.add(other)
    env.archive.replay = _redirect_to("20050402000000", other)
    with ensure_budget(6), pytest.raises(Excluded):
        env.wb.memento(KITE, "20050401120000")
    env.archive.replay = _redirect_to("20050402000000", "http://open.example.net/page.html")
    with ensure_budget(6):
        assert env.wb.memento(KITE, "20050401120000").timestamp == "20050402000000"


def test_a_404_replay_is_not_archived(env: Env) -> None:
    env.archive.replay = status_answer(404)
    with ensure_budget(6), pytest.raises(NotArchived):
        env.wb.memento(KITE, "20050401120000")


def test_a_403_replay_is_excluded_and_recorded(env: Env) -> None:
    env.archive.replay = status_answer(403)
    with ensure_budget(6), pytest.raises(Excluded) as info:
        env.wb.memento(KITE, "20050401120000")
    assert env.entries() == ["observed_403"]
    assert env.app.exclusions.is_excluded(KITE)
    assert "lanterns" not in str(info.value)


def test_a_403_after_a_redirect_is_recorded_for_the_address_refused(env: Env) -> None:
    # The capture asked for was itself a redirect, to an address the Archive refuses.
    moved = "http://moved.example.net/new.html"

    def respond(request: httpx.Request) -> httpx.Response:
        if "moved.example.net" in request.url.path:
            return httpx.Response(403)
        return httpx.Response(302, headers={"Location": f"/web/20050402000000id_/{moved}"})

    env.archive.replay = respond
    with ensure_budget(6), pytest.raises(Excluded):
        env.wb.memento(KITE, "20050401120000")
    assert env.entries() == ["observed_403"]
    assert env.app.exclusions.is_excluded(moved)
    assert not env.app.exclusions.is_excluded(KITE)  # only redirected there: not refused itself


@pytest.mark.parametrize("final_status", [200, 404])
def test_a_redirect_that_leaves_the_archive_gives_no_memento(env: Env, final_status: int) -> None:
    env.archive.replay = status_answer(302, headers={"Location": "http://live.example.com/now"})
    env.archive.elsewhere = status_answer(final_status, HTML)
    with ensure_budget(6), pytest.raises(NetError, match="redirect from the Archive"):
        env.wb.memento(KITE, "20050401120000")
    # Net does not follow a redirect out of the Archive: the third-party host is never asked.
    assert env.server.hosts() == ["web.archive.org"]
    assert env.app.store.find_capture(KITE) is None


@pytest.mark.parametrize("code", [500, 410, 304])
def test_any_other_replay_status_is_a_net_error(env: Env, code: int) -> None:
    env.archive.replay = status_answer(code)
    with ensure_budget(6), pytest.raises(NetError) as info:
        env.wb.memento(KITE, "20050401120000")
    assert str(info.value) == f"a Wayback replay answered HTTP {code}"


def test_memento_never_stores_a_page(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("memento must not store a page")

    monkeypatch.setattr(env.app.store, "add_page", refuse)
    monkeypatch.setattr(env.app.store, "add_indexed_page", refuse)
    with ensure_budget(6):
        env.wb.memento(KITE, "20050401120000")
    assert env.app.store.find_capture(KITE) is None


@pytest.mark.parametrize("timestamp", [None, "", "not a date", "2005-13", 1.5, True])
def test_a_bad_timestamp_raises_value_error(env: Env, timestamp: Any) -> None:
    with ensure_budget(6), pytest.raises(ValueError):
        env.wb.memento(KITE, timestamp)
    assert env.server.calls == 0


@pytest.mark.parametrize("digest", ["", "  ", 5])
def test_a_bad_digest_raises_value_error(env: Env, digest: Any) -> None:
    with ensure_budget(6), pytest.raises(ValueError):
        env.wb.memento(KITE, "20050401120000", digest=digest)
    assert env.server.calls == 0


# ---------------------------------------------------------------- history


def test_history_merges_a_b_a_into_two_versions(env: Env) -> None:
    env.archive.cdx = json_answer(
        [
            HEADER,
            cdx_line("20050101000000", digest="AAAA", length="100"),
            cdx_line("20050601000000", digest="BBBB", length="200"),
            cdx_line("20060101000000", digest="AAAA", length="101"),
            cdx_line("20070101000000", digest="-", length="300"),
        ]
    )
    with ensure_budget(6):
        versions = env.wb.history(KITE)
    assert versions == [
        Version(
            "AAAA", "20050101000000", "20060101000000", 2, "200", 100, replay_url(KITE, "2005")
        ),
        Version(
            "BBBB", "20050601000000", "20050601000000", 1, "200", 200, replay_url(KITE, "200506")
        ),
        Version(None, "20070101000000", "20070101000000", 1, "200", 300, replay_url(KITE, "2007")),
    ]


def test_history_orders_versions_by_their_first_capture(env: Env) -> None:
    env.archive.cdx = json_answer(
        [
            HEADER,
            cdx_line("20080101000000", digest="CCCC"),
            cdx_line("20050101000000", digest="-"),
            cdx_line("20060101000000", digest="BBBB"),
            cdx_line("20040101000000", digest="CCCC", status="200", length="9"),
        ]
    )
    with ensure_budget(6):
        versions = env.wb.history(KITE)
    assert [(v.digest, v.first_ts, v.last_ts) for v in versions] == [
        ("CCCC", "20040101000000", "20080101000000"),
        (None, "20050101000000", "20050101000000"),
        ("BBBB", "20060101000000", "20060101000000"),
    ]
    assert versions[0].length == 9  # from the earliest row of the version


def test_history_sends_one_uncollapsed_exact_query(env: Env) -> None:
    with ensure_budget(6):
        env.wb.history(KITE, "2005", "2006", limit=40)
    assert env.server.calls == 1
    assert env.params() == [
        *base_params(limit=40),
        ("from", "20050101000000"),
        ("to", "20061231235959"),
        ("filter", "statuscode:200"),
    ]
    assert "collapse" not in [name for name, _ in env.params()]


def test_a_page_held_only_as_redirects_is_never_recorded_as_vanished(env: Env) -> None:
    # The store holds a capture of KITE (fetch stored the memento its redirect led to), and
    # the Archive lists KITE only as 3xx rows, so the 200-filtered history query is empty.
    env.store_wayback_page()
    env.archive.cdx = json_answer([HEADER])
    with ensure_budget(6):
        assert env.wb.history(KITE) == []
    assert env.entries() == []  # an empty 200-only listing says nothing about the capture
    assert not env.app.exclusions.is_excluded(KITE, "2005-04-01T12:00:00Z")
    # Control: the same empty answer to an unfiltered query does record the vanished capture.
    with ensure_budget(6):
        assert env.wb.cdx(KITE, collapse=None, status=None) == []
    assert env.entries() == ["observed_vanished"]


def test_history_leaves_out_excluded_rows(env: Env) -> None:
    env.app.exclusions.add(KITE, "2006", "2007")
    with ensure_budget(6):
        versions = env.wb.history(KITE)
    assert [v.first_ts for v in versions] == ["20050401120000", "20090320010101"]


@pytest.mark.parametrize("limit", [0, 10001, True])
def test_history_refuses_a_bad_limit(env: Env, limit: Any) -> None:
    with ensure_budget(6), pytest.raises(ValueError):
        env.wb.history(KITE, limit=limit)
    assert env.server.calls == 0


def test_version_to_dict_holds_every_field() -> None:
    version = Version("AAAA", "20050101000000", "20060101000000", 2, "200", 100, "r")
    assert version.to_dict() == {
        "digest": "AAAA",
        "first_ts": "20050101000000",
        "last_ts": "20060101000000",
        "captures": 2,
        "statuscode": "200",
        "length": 100,
        "replay_url": "r",
    }


# ---------------------------------------------------------- host captures


def test_host_captures_sends_the_exact_parameters(env: Env) -> None:
    with ensure_budget(6):
        env.wb.host_captures("www.example.com", "2005", "2005", max_pages=3)
    assert env.params() == [
        *base_params("http://www.example.com/", "host", 3),
        ("from", "20050101000000"),
        ("to", "20051231235959"),
        ("filter", "statuscode:200"),
        ("filter", "mimetype:text/html"),
        ("collapse", "urlkey"),
    ]


def test_host_captures_makes_one_request_even_when_the_answer_is_full(env: Env) -> None:
    env.archive.cdx = json_answer(load("wayback_cdx_prefix.json"))  # 4 rows and a resume key
    with ensure_budget(6):
        rows = env.wb.host_captures("kites.example.net", "2004", None, max_pages=4)
    assert len(rows) == 4
    assert env.server.calls == 1


def test_host_captures_uses_the_default_page_limit(env: Env) -> None:
    with ensure_budget(6):
        env.wb.host_captures("Kites.Example.NET", None, "2010")
    assert ("limit", "500") in env.params()
    assert ("url", "http://kites.example.net/") in env.params()


@pytest.mark.parametrize(
    ("host", "kwargs"),
    [
        ("http://www.example.com", {}),
        ("www.example.com/path", {}),
        ("www.example.com:8080", {}),
        ("www example.com", {}),
        (" www.example.com", {}),
        ("", {}),
        (None, {}),
        ("www.example.com", {"max_pages": 0}),
        ("www.example.com", {"max_pages": 501}),
        ("www.example.com", {"max_pages": True}),
        ("www.example.com", {"date_from": None, "date_to": None}),
        ("www.example.com", {"date_from": "2005-13"}),
    ],
)
def test_host_captures_refuses_bad_arguments(env: Env, host: Any, kwargs: dict[str, Any]) -> None:
    args: dict[str, Any] = {"date_from": "2005", "date_to": "2006", **kwargs}
    with ensure_budget(6), pytest.raises(ValueError):
        env.wb.host_captures(host, **args)
    assert env.server.calls == 0


# ------------------------------------------------------------------- caps


def test_seven_availability_calls_stop_at_the_cap_of_six(env: Env) -> None:
    urls = [f"http://site{i}.example.com/" for i in range(7)]
    with ensure_budget(6):
        for url in urls[:6]:
            env.wb.availability(url)
        with pytest.raises(CapExceeded):
            env.wb.availability(urls[6])
    assert env.archive_requests() == 6


@pytest.mark.parametrize(
    "call",
    [
        lambda wb: wb.cdx(KITE),
        lambda wb: wb.availability(KITE),
        lambda wb: wb.memento(KITE, "20050401120000"),
        lambda wb: wb.history(KITE),
        lambda wb: wb.host_captures("www.example.com", "2005", "2005"),
    ],
)
def test_a_spent_daily_limit_sends_nothing(env: Env, call: Callable[[Wayback], Any]) -> None:
    env.app.store.budget_spend(wayback_requests=env.app.cfg.daily_wayback_requests)
    with ensure_budget(6), pytest.raises(BudgetExhausted):
        call(env.wb)
    assert env.server.calls == 0


@pytest.mark.parametrize(
    "call",
    [
        lambda wb: wb.cdx(KITE, worker=True),
        lambda wb: wb.availability(KITE, worker=True),
        lambda wb: wb.memento(KITE, "20050401120000", worker=True),
    ],
)
def test_a_spent_daily_limit_stops_the_worker_too(env: Env, call: Callable[[Wayback], Any]) -> None:
    env.app.store.budget_spend(wayback_requests=env.app.cfg.daily_wayback_requests)
    with pytest.raises(BudgetExhausted):
        call(env.wb)
    assert env.server.calls == 0


@pytest.mark.parametrize(
    "call",
    [
        lambda wb: wb.cdx(KITE),
        lambda wb: wb.availability(KITE),
        lambda wb: wb.memento(KITE, "20050401120000"),
        lambda wb: wb.history(KITE),
    ],
)
def test_a_request_outside_any_budget_is_a_programming_error(
    env: Env, call: Callable[[Wayback], Any]
) -> None:
    with pytest.raises(RuntimeError):
        call(env.wb)
    assert env.server.calls == 0


def test_the_worker_flag_is_passed_on(env: Env) -> None:
    # Outside any budget only the worker may send; each method passes its flag to Net.
    env.wb.cdx(KITE, worker=True)
    env.wb.availability(KITE, worker=True)
    env.wb.memento(KITE, "20050401120000", worker=True)
    env.wb.host_captures("www.example.com", "2005", "2005", worker=True)
    assert env.server.calls == 4


def test_only_documented_endpoints_are_called(env: Env) -> None:
    with ensure_budget(6):
        env.wb.cdx(KITE)
        env.wb.availability(KITE, "2005")
        env.wb.memento(KITE, "20050401120000")
        env.wb.history(KITE)
        env.wb.host_captures("www.example.com", "2005", "2005")
    assert env.server.calls == 5
    for request in env.server.requests:
        path = request.url.path
        names = {name for name, _ in request.url.params.multi_items()}
        assert "/__wb/" not in path
        assert path in ("/cdx/search/cdx", "/wayback/available") or re.match(
            r"^/web/[0-9]{14}id_/", path
        )
        assert not names & {"sort", "closest", "showResumeKey", "resumeKey", "page"}


# ------------------------------------------------------- urls and helpers

BAD_URLS: list[Any] = [
    "ftp://example.com/file",
    "example.com/page",
    "http://",
    "http:///path",
    " http://example.com/",
    "http://example.com/ ",
    "http://exa\nmple.com/",
    "http://example.com:port/",
    "",
    42,
    None,
]


@pytest.mark.parametrize("url", BAD_URLS)
@pytest.mark.parametrize(
    "call",
    [
        lambda wb, url: wb.cdx(url),
        lambda wb, url: wb.availability(url),
        lambda wb, url: wb.memento(url, "20050401120000"),
        lambda wb, url: wb.history(url),
        lambda wb, url: wb.replay_url(url, "2005"),
        lambda wb, url: wb.raw_url(url, "2005"),
    ],
)
def test_every_method_refuses_an_address_that_is_not_http_with_a_host(
    env: Env, url: Any, call: Callable[[Wayback, Any], Any]
) -> None:
    with ensure_budget(6), pytest.raises(ValueError) as info:
        call(env.wb, url)
    assert env.server.calls == 0
    if isinstance(url, str) and url.strip():
        assert url.strip() not in str(info.value)


def test_replay_and_raw_links() -> None:
    url = "http://example.com/a?b=1"
    assert replay_url(url, "2005-04-01") == "https://web.archive.org/web/20050401000000/" + url
    assert raw_url(url, "2005-04-01") == "https://web.archive.org/web/20050401000000id_/" + url
    assert Wayback.replay_url(url, "20050401120000") == replay_url(url, "20050401120000")
    assert Wayback.raw_url(url, "20050401120000") == raw_url(url, "20050401120000")
    # Fourteen digits from the CDX are kept as they are, even the Archive's year-2000 oddities.
    assert raw_url(url, "20000008241731") == "https://web.archive.org/web/20000008241731id_/" + url


@pytest.mark.parametrize("ts", [None, "", "soon", "2005-13", 1.5, False])
def test_replay_links_refuse_a_bad_timestamp(ts: Any) -> None:
    with pytest.raises(ValueError):
        replay_url("http://example.com/", ts)
    with pytest.raises(ValueError):
        raw_url("http://example.com/", ts)


# ----------------------------------------------------------- data classes


def test_cdx_row_to_dict_adds_the_capture_time() -> None:
    row = CdxRow(urlkey_guess(KITE), "20050401120000", KITE, "text/html", "200", "D", 5)
    assert row.to_dict() == {
        "urlkey": "org,example,lanterns)/2005/03/kite-day.html",
        "timestamp": "20050401120000",
        "original": KITE,
        "mimetype": "text/html",
        "statuscode": "200",
        "digest": "D",
        "length": 5,
        "capture_ts": "2005-04-01T12:00:00Z",
    }


@pytest.mark.parametrize(
    "fields",
    [
        {"timestamp": "2005"},
        {"timestamp": "20051301000000"},
        {"timestamp": 20050401120000},
        {"original": ""},
        {"urlkey": None},
        {"length": "5"},
        {"length": True},
        {"digest": 5},
    ],
)
def test_cdx_row_refuses_bad_fields(fields: dict[str, Any]) -> None:
    good: dict[str, Any] = {
        "urlkey": "k",
        "timestamp": "20050401120000",
        "original": KITE,
        "mimetype": None,
        "statuscode": None,
        "digest": None,
        "length": None,
    }
    CdxRow(**good)
    with pytest.raises(ValueError):
        CdxRow(**{**good, **fields})


def test_memento_to_dict_leaves_out_the_body() -> None:
    memento = Memento(
        url=KITE,
        timestamp="20050401120000",
        status=200,
        headers=[("Content-Type", "text/html")],
        body=b"12345",
        replay_url="r",
        raw_url="w",
    )
    data = memento.to_dict()
    assert "body" not in data
    assert data == {
        "url": KITE,
        "timestamp": "20050401120000",
        "status": 200,
        "headers": [["Content-Type", "text/html"]],
        "replay_url": "r",
        "raw_url": "w",
        "body_bytes": 5,
    }
    json.dumps(data)


def test_wayback_needs_its_parts() -> None:
    with pytest.raises(ValueError):
        Wayback(None, None, None)  # type: ignore[arg-type]
