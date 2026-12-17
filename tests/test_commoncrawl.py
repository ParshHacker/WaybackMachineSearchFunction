"""Tests for pastsearch.commoncrawl: collinfo, lookup, Range reads, back-off, one request at a time.

Everything is offline: an httpx.MockTransport answers for index.commoncrawl.org
and data.commoncrawl.org, the clocks are fake and nothing really sleeps. The
index lines and records are the invented fixtures copied from staging
(tests/fixtures/cc_*).
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from pathlib import Path

import httpx
import pytest

from pastsearch import commoncrawl
from pastsearch.app import App
from pastsearch.commoncrawl import (
    BACKOFF_KEY,
    COLLINFO_CACHE_KEY,
    COLLINFO_URL,
    DATA_URL,
    CcRecord,
    CcRow,
    CommonCrawl,
    crawl_start,
)
from pastsearch.config import Config
from pastsearch.net import BudgetExhausted, NetError, RateLimited
from tests.helpers import DAY, FakeClock, FakeServer, Responder

FIXTURES = Path(__file__).parent / "fixtures"
COLLINFO = (FIXTURES / "cc_collinfo.json").read_bytes()
WARC = (FIXTURES / "cc_sample.warc.gz").read_bytes()
ARC = (FIXTURES / "cc_sample.arc.gz").read_bytes()
WARC_LINE = (FIXTURES / "cc_index_warc.jsonl").read_text(encoding="utf-8").strip()
ARC_LINE = (FIXTURES / "cc_index_arc.jsonl").read_text(encoding="utf-8").strip()
PREFIX_LINES = (FIXTURES / "cc_index_prefix.jsonl").read_text(encoding="utf-8")

PAGE_URL = "http://lanterns.example.org/2005/03/kite-day.html"
KITES_URL = "http://kites.example.net/"
INDEX = "index.commoncrawl.org"
DATA = "data.commoncrawl.org"
KEPT_IDS = [
    "CC-MAIN-2026-47",
    "CC-MAIN-2013-48",
    "CC-MAIN-2013-20",
    "CC-MAIN-2012",
    "CC-MAIN-2009-2010",
    "CC-MAIN-2008-2009",
    "CC-MAIN-2007-99",
    "CC-NEWS-2016",
]


def make_app(
    cfg: Config, clock: FakeClock, respond: Responder | None = None
) -> tuple[App, FakeServer]:
    server = FakeServer(clock, respond)
    app = App(cfg, httpx.MockTransport(server), clock=clock, sleep=clock.sleep, wall_clock=clock)
    return app, server


def client(app: App) -> CommonCrawl:
    return CommonCrawl(app.net, app.store, app.cfg, wall_clock=app.wall_clock)


def cc_server(
    *,
    collinfo: bytes = COLLINFO,
    collinfo_status: int = 200,
    index_body: bytes = WARC_LINE.encode(),
    index_status: int = 200,
    data: bytes = WARC,
    data_status: int = 206,
) -> Responder:
    """Answers for the two Common Crawl hosts; anything else is a 599 the tests look for."""

    def respond(request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == INDEX and path == "/collinfo.json":
            return httpx.Response(collinfo_status, content=collinfo)
        if host == INDEX:
            return httpx.Response(index_status, content=index_body)
        if host == DATA:
            found = re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers.get("Range", ""))
            if data_status == 206 and found:
                return httpx.Response(206, content=data[int(found[1]) : int(found[2]) + 1])
            return httpx.Response(data_status, content=data)
        return httpx.Response(599)

    return respond


def index_paths(server: FakeServer) -> list[str]:
    return [r.url.path for r in server.requests if r.url.host == INDEX]


# ------------------------------------------------------------------ crawl ids


def test_crawl_start_reads_the_three_id_forms() -> None:
    assert crawl_start("CC-MAIN-2013-48") == date(2013, 11, 25)  # Monday of ISO week 48
    assert crawl_start("CC-MAIN-2013-20") == date(2013, 5, 13)
    assert crawl_start("CC-MAIN-2009-01") == date(2008, 12, 29)  # ISO week 1 starts in 2008
    assert crawl_start("CC-MAIN-2009-2010") == date(2009, 1, 1)
    assert crawl_start("CC-MAIN-2008-2009") == date(2008, 1, 1)
    assert crawl_start("CC-MAIN-2012") == date(2012, 1, 1)


@pytest.mark.parametrize(
    "crawl_id",
    ["CC-MAIN-2007-99", "CC-MAIN-2007-00", "CC-NEWS-2016", "CC-MAIN-0000", "cc-main-2012", "", 7],
)
def test_crawl_start_drops_any_other_form(crawl_id: object) -> None:
    assert crawl_start(crawl_id) is None  # type: ignore[arg-type]


# ------------------------------------------------------------------- collinfo


def test_collinfo_keeps_only_crawls_with_an_id_and_an_index_host_api(
    cfg: Config, clock: FakeClock
) -> None:
    app, server = make_app(cfg, clock, cc_server())
    with app:
        crawls = client(app).collinfo()
    assert [c["id"] for c in crawls] == KEPT_IDS
    assert all(c["cdx-api"].startswith("https://index.commoncrawl.org/") for c in crawls)
    assert server.calls == 1
    assert str(server.requests[0].url) == COLLINFO_URL


def test_collinfo_is_cached_for_seven_days(cfg: Config, clock: FakeClock) -> None:
    app, server = make_app(cfg, clock, cc_server())
    with app:
        cc = client(app)
        first = cc.collinfo()
        assert server.calls == 1
        assert cc.collinfo() == first
        assert server.calls == 1  # the second call made no request
        assert app.store.cache_get(COLLINFO_CACHE_KEY, 7) == first
        clock.advance(7 * DAY - 60)
        cc.collinfo()
        assert server.calls == 1
        clock.advance(120)
        assert cc.collinfo() == first
        assert server.calls == 2  # expired: asked again


@pytest.mark.parametrize(
    ("status", "body"),
    [(500, COLLINFO), (404, b""), (200, b"not json"), (200, b'{"id": "CC-MAIN-2012"}')],
)
def test_an_unusable_collinfo_answer_raises_net_error_and_is_not_cached(
    cfg: Config, clock: FakeClock, status: int, body: bytes
) -> None:
    app, _ = make_app(cfg, clock, cc_server(collinfo=body, collinfo_status=status))
    with app:
        with pytest.raises(NetError):
            client(app).collinfo()
        assert app.store.cache_get(COLLINFO_CACHE_KEY, 7) is None


# --------------------------------------------------------------------- lookup


@pytest.mark.parametrize(
    ("when", "crawl"),
    [
        ("2013-11-20", "CC-MAIN-2013-48"),  # the ISO-week case: 2013-11-25 is 5 days away
        ("2013-06", "CC-MAIN-2013-20"),
        ("2008-06", "CC-MAIN-2008-2009"),  # the 2008-2009 case: nearer 2008-01-01 than 2009
        ("2009-09-01", "CC-MAIN-2009-2010"),
        ("2011-12-30", "CC-MAIN-2012"),
        (None, "CC-MAIN-2026-47"),  # the newest
        ("1999", "CC-MAIN-2008-2009"),
    ],
)
def test_lookup_asks_the_one_crawl_nearest_when(
    cfg: Config, clock: FakeClock, when: str | None, crawl: str
) -> None:
    app, server = make_app(cfg, clock, cc_server())
    with app:
        rows = client(app).lookup(PAGE_URL, when)
    assert index_paths(server) == ["/collinfo.json", f"/{crawl}-index"]
    lookup = server.requests[-1]
    assert list(lookup.url.params.multi_items()) == [
        ("url", PAGE_URL),
        ("output", "json"),
        ("limit", "5"),
    ]
    assert [row.crawl for row in rows] == [crawl]


def test_crawls_outside_collinfo_are_never_queried(cfg: Config, clock: FakeClock) -> None:
    app, server = make_app(cfg, clock, cc_server())
    with app:
        cc = client(app)
        for when in (None, "2005", "2006", "2007-02-15", "2010", "2011-06", "2016", "2030"):
            cc.lookup(PAGE_URL, when)
    allowed = {"/collinfo.json"} | {f"/{crawl_id}-index" for crawl_id in KEPT_IDS[:6]}
    assert set(index_paths(server)) <= allowed
    assert set(server.hosts()) == {INDEX}  # never index.example.net or a look-alike host


def test_no_usable_crawl_gives_no_captures_and_no_index_request(
    cfg: Config, clock: FakeClock
) -> None:
    unusable = json.dumps(
        [
            {"id": "CC-MAIN-2011", "cdx-api": "https://index.example.net/CC-MAIN-2011-index"},
            {"id": "CC-NEWS-2016", "cdx-api": "https://index.commoncrawl.org/CC-NEWS-2016-index"},
        ]
    ).encode()
    app, server = make_app(cfg, clock, cc_server(collinfo=unusable))
    with app:
        assert client(app).lookup(PAGE_URL, "2011") == []
    assert index_paths(server) == ["/collinfo.json"]


def test_lookup_reads_ndjson_lines_and_skips_unreadable_ones(cfg: Config, clock: FakeClock) -> None:
    good = json.loads(WARC_LINE)
    body = "\n".join(
        [
            *PREFIX_LINES.splitlines(),
            "this is not json",
            "",
            json.dumps({k: v for k, v in good.items() if k != "offset"}),
            json.dumps({**good, "filename": "../../etc/passwd"}),
            json.dumps({**good, "filename": "/crawl-data/abs.warc.gz"}),
            json.dumps({**good, "length": "0"}),
            json.dumps({**good, "timestamp": "not a time"}),
            json.dumps({**good, "url": "ftp://lanterns.example.org/"}),
            json.dumps([1, 2, 3]),
        ]
    ).encode()
    app, _ = make_app(cfg, clock, cc_server(index_body=body))
    with app:
        rows = client(app).lookup(KITES_URL, "2009", limit=50)
    assert [(row.url, row.status) for row in rows] == [
        ("http://kites.example.net/", "200"),
        ("http://kites.example.net/build/missing.html", "404"),
        ("http://lanterns.example.org/2005/03/kite-day.html", "200"),
    ]
    first = rows[0]
    assert first == CcRow(
        urlkey="net,example,kites)/",
        timestamp="20090615120000",
        url="http://kites.example.net/",
        mime="text/html",
        status="200",
        digest="3NQINVSEBDHFVAO74Y7IKKC5U3YEWD5S",
        length=187,
        offset=138,
        filename="crawl-data/CC-MAIN-2009-2010/segments/0000000000000/arc/fixture-0001.arc.gz",
        crawl="CC-MAIN-2009-2010",
    )
    assert first.capture_ts == "2009-06-15T12:00:00Z"
    assert first.to_dict()["capture_ts"] == "2009-06-15T12:00:00Z"


def test_lookup_returns_at_most_limit_rows(cfg: Config, clock: FakeClock) -> None:
    app, server = make_app(cfg, clock, cc_server(index_body=PREFIX_LINES.encode()))
    with app:
        rows = client(app).lookup(KITES_URL, "2009", limit=2)
    assert len(rows) == 2
    assert server.requests[-1].url.params["limit"] == "2"


def test_a_404_from_the_index_means_no_captures(cfg: Config, clock: FakeClock) -> None:
    body = b'{"message": "No Captures found for: http://lanterns.example.org/"}'
    app, _ = make_app(cfg, clock, cc_server(index_body=body, index_status=404))
    with app:
        assert client(app).lookup(PAGE_URL) == []


@pytest.mark.parametrize("status", [500, 400, 301])
def test_any_other_index_status_raises_net_error(
    cfg: Config, clock: FakeClock, status: int
) -> None:
    app, _ = make_app(cfg, clock, cc_server(index_body=b"", index_status=status))
    with app:
        with pytest.raises(NetError):
            client(app).lookup(PAGE_URL)


@pytest.mark.parametrize(
    ("url", "when", "limit"),
    [
        ("", None, 5),
        ("lanterns.example.org/a", None, 5),
        ("ftp://lanterns.example.org/a", None, 5),
        (PAGE_URL, "2005-13", 5),
        (PAGE_URL, 1.5, 5),
        (PAGE_URL, True, 5),
        (PAGE_URL, None, 0),
        (PAGE_URL, None, 51),
        (PAGE_URL, None, True),
        (PAGE_URL, None, 2.0),
    ],
)
def test_lookup_refuses_bad_arguments_before_any_request(
    cfg: Config, clock: FakeClock, url: str, when: object, limit: object
) -> None:
    app, server = make_app(cfg, clock, cc_server())
    with app:
        with pytest.raises(ValueError):
            client(app).lookup(url, when, limit=limit)  # type: ignore[arg-type]
    assert server.calls == 0


# --------------------------------------------------------------------- record


def warc_row() -> CcRow:
    row = CcRow.from_json(json.loads(WARC_LINE), "CC-MAIN-2013-48")
    assert row is not None
    return row


def arc_row() -> CcRow:
    row = CcRow.from_json(json.loads(ARC_LINE), "CC-MAIN-2009-2010")
    assert row is not None
    return row


def test_fetch_record_sends_an_inclusive_range_and_reads_the_warc_record(
    cfg: Config, clock: FakeClock
) -> None:
    app, server = make_app(cfg, clock, cc_server())
    row = warc_row()
    with app:
        record = client(app).fetch_record(row)
    assert server.calls == 1
    sent = server.requests[0]
    assert str(sent.url) == DATA_URL + row.filename
    assert sent.headers["Range"] == "bytes=283-1380"  # 283 + 1098 - 1
    assert isinstance(record, CcRecord)
    assert record.url == PAGE_URL
    assert record.timestamp == "20131120101112"
    assert record.status == 200
    assert ("Content-Type", "text/html") in record.headers
    assert b"kite" in record.body.lower() and record.body.lstrip().startswith(b"<")
    assert (record.filename, record.offset, record.length) == (row.filename, 283, 1098)


def test_an_arc_record_is_read_through_arc2warc(cfg: Config, clock: FakeClock) -> None:
    app, server = make_app(cfg, clock, cc_server(data=ARC))
    with app:
        record = client(app).fetch_record(arc_row())
    assert server.requests[0].headers["Range"] == "bytes=138-324"
    assert record.url == KITES_URL
    assert record.timestamp == "20090615120000"
    assert record.status == 200
    assert b"<html" in record.body.lower()


def test_a_200_is_accepted_only_when_it_is_exactly_the_record(
    cfg: Config, clock: FakeClock
) -> None:
    row = warc_row()
    exact = WARC[row.offset : row.offset + row.length]
    app, _ = make_app(cfg, clock, cc_server(data=exact, data_status=200))
    with app:
        assert client(app).fetch_record(row).url == PAGE_URL
    app, _ = make_app(cfg, clock, cc_server(data=WARC, data_status=200))
    with app:
        with pytest.raises(NetError, match="whole file"):
            client(app).fetch_record(row)


@pytest.mark.parametrize("status", [416, 404, 500, 302])
def test_any_other_data_status_raises_net_error(cfg: Config, clock: FakeClock, status: int) -> None:
    app, _ = make_app(cfg, clock, cc_server(data_status=status, data=b""))
    with app:
        with pytest.raises(NetError):
            client(app).fetch_record(warc_row())


@pytest.mark.parametrize(
    "data",
    [b"", b"garbage that is no archive at all", WARC[:283]],  # nothing, junk, a warcinfo only
)
def test_a_body_with_no_readable_record_raises_net_error(
    cfg: Config, clock: FakeClock, data: bytes
) -> None:
    row = replace(warc_row(), offset=0, length=max(1, len(data)))
    app, _ = make_app(cfg, clock, cc_server(data=data))
    with app:
        with pytest.raises(NetError, match="could not be read"):
            client(app).fetch_record(row)


def test_fetch_record_needs_a_cc_row(cfg: Config, clock: FakeClock) -> None:
    app, server = make_app(cfg, clock, cc_server())
    with app:
        with pytest.raises(ValueError):
            client(app).fetch_record(json.loads(WARC_LINE))  # type: ignore[arg-type]
    assert server.calls == 0


def test_from_json_refuses_an_empty_crawl() -> None:
    with pytest.raises(ValueError):
        CcRow.from_json(json.loads(WARC_LINE), " ")


# ------------------------------------------------------------------- back-off


def held(app: App) -> dict[str, float]:
    holds = app.net.holds()
    return {host: round(holds.get(host, 0.0)) for host in (INDEX, DATA)}


@pytest.mark.parametrize("status", [403, 503])
def test_a_refusal_of_collinfo_backs_off_like_one_on_a_lookup(
    cfg: Config, clock: FakeClock, status: int
) -> None:
    app, server = make_app(cfg, clock, cc_server(collinfo_status=status))
    with app:
        with pytest.raises(RateLimited) as info:
            client(app).collinfo()
        assert info.value.retry_after == 3600
        assert info.value.host == "commoncrawl.org"
        assert held(app) == {INDEX: 3600, DATA: 3600}
        assert app.store.meta_get(BACKOFF_KEY.format(day="2026-03-01")) == 1
        assert app.store.cache_get(COLLINFO_CACHE_KEY, 7) is None
        # Held: the next request is refused by Net and never sent.
        with pytest.raises(RateLimited):
            client(app).lookup(PAGE_URL)
        assert server.calls == 1


def test_a_403_on_a_lookup_holds_both_hosts_for_an_hour(cfg: Config, clock: FakeClock) -> None:
    app, server = make_app(cfg, clock, cc_server(index_status=403))
    with app:
        with pytest.raises(RateLimited) as info:
            client(app).lookup(PAGE_URL)
        assert info.value.retry_after == 3600
        assert "HTTP 403" in str(info.value)
        assert held(app) == {INDEX: 3600, DATA: 3600}
        with pytest.raises(RateLimited):
            client(app).fetch_record(warc_row())
        assert DATA not in server.hosts()


def test_a_second_signal_the_same_day_holds_a_day_and_the_next_day_starts_again(
    cfg: Config, clock: FakeClock
) -> None:
    app, server = make_app(cfg, clock, cc_server(data_status=503, data=b""))
    with app:
        cc = client(app)
        with pytest.raises(RateLimited) as first:
            cc.fetch_record(warc_row())
        assert first.value.retry_after == 3600
        clock.advance(3601)  # the hold is over; still 2026-03-01 (13:00 UTC)
        with pytest.raises(RateLimited) as second:
            cc.fetch_record(warc_row())
        assert second.value.retry_after == 86400
        assert held(app) == {INDEX: 86400, DATA: 86400}
        assert app.store.meta_get(BACKOFF_KEY.format(day="2026-03-01")) == 2
        clock.advance(86401)  # the next UTC day
        with pytest.raises(RateLimited) as third:
            cc.fetch_record(warc_row())
        assert third.value.retry_after == 3600
        assert app.store.meta_get(BACKOFF_KEY.format(day="2026-03-02")) == 1
    assert server.calls == 3


def test_the_back_off_count_outlives_a_restart(cfg: Config, clock: FakeClock) -> None:
    app, _ = make_app(cfg, clock, cc_server(index_status=503))
    with app, pytest.raises(RateLimited):
        client(app).lookup(PAGE_URL)
    clock.advance(3601)
    app, _ = make_app(cfg, clock, cc_server(index_status=503))
    with app:
        assert held(app) == {INDEX: 0, DATA: 0}
        with pytest.raises(RateLimited) as info:
            client(app).lookup(PAGE_URL)
        assert info.value.retry_after == 86400


# ---------------------------------------------------------- manners and limits


def test_the_daily_commoncrawl_limit_refuses_with_no_request(cfg: Config, clock: FakeClock) -> None:
    app, server = make_app(replace(cfg, daily_lane_requests={"commoncrawl": 0}), clock, cc_server())
    with app:
        with pytest.raises(BudgetExhausted) as info:
            client(app).lookup(PAGE_URL)
        with pytest.raises(BudgetExhausted):
            client(app).fetch_record(warc_row())
    assert info.value.name == "commoncrawl"
    assert server.calls == 0


def test_requests_spend_the_daily_commoncrawl_counter(cfg: Config, clock: FakeClock) -> None:
    app, server = make_app(replace(cfg, daily_lane_requests={"commoncrawl": 2}), clock, cc_server())
    with app:
        cc = client(app)
        cc.lookup(PAGE_URL)  # collinfo and the index: two requests
        with pytest.raises(BudgetExhausted):
            cc.fetch_record(warc_row())
    assert server.calls == 2


def test_requests_are_paced_at_the_configured_rate(cfg: Config, clock: FakeClock) -> None:
    app, server = make_app(cfg, clock, cc_server())
    with app:
        cc = client(app)
        cc.fetch_record(cc.lookup(PAGE_URL, "2013-11")[0])
    assert server.calls == 3
    gaps = [b - a for a, b in zip(server.times, server.times[1:], strict=False)]
    assert all(gap >= 1.0 for gap in gaps)  # both hosts share one 1/s bucket


class _WatchedLock:
    """A lock that reports when a second caller has to wait for it."""

    def __init__(self, on_wait: Callable[[], None]) -> None:
        self._lock = threading.Lock()
        self._on_wait = on_wait

    def __enter__(self) -> _WatchedLock:
        if not self._lock.acquire(blocking=False):
            self._on_wait()
            self._lock.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self._lock.release()


def test_two_threads_never_have_two_requests_in_flight(
    cfg: Config, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = {"in_flight": 0, "max": 0, "seen": 0}
    guard = threading.Lock()
    first_inside = threading.Event()
    second_waiting = threading.Event()  # the second caller waits on the lock, or got in

    def respond(request: httpx.Request) -> httpx.Response:
        with guard:
            state["in_flight"] += 1
            state["max"] = max(state["max"], state["in_flight"])
            state["seen"] += 1
            seen = state["seen"]
        try:
            if seen == 1:
                first_inside.set()
                second_waiting.wait(timeout=10)
            else:
                second_waiting.set()
            return httpx.Response(200, content=WARC_LINE.encode())
        finally:
            with guard:
                state["in_flight"] -= 1

    monkeypatch.setattr(commoncrawl, "_REQUEST_LOCK", _WatchedLock(second_waiting.set))
    app, server = make_app(cfg, clock, respond)
    with app:
        app.store.cache_put(COLLINFO_CACHE_KEY, json.loads(COLLINFO))
        results: list[list[CcRow]] = []
        errors: list[BaseException] = []

        def run() -> None:
            try:
                results.append(client(app).lookup(PAGE_URL, "2013-11"))
            except BaseException as exc:  # reported below
                errors.append(exc)

        first = threading.Thread(target=run)
        first.start()
        assert first_inside.wait(timeout=10)
        second = threading.Thread(target=run)
        second.start()
        first.join(timeout=10)
        second.join(timeout=10)
    assert errors == []
    assert len(results) == 2 and all(len(rows) == 1 for rows in results)
    assert server.calls == 2
    assert state["max"] == 1


def test_only_the_two_common_crawl_hosts_are_ever_asked(cfg: Config, clock: FakeClock) -> None:
    app, server = make_app(cfg, clock, cc_server())
    with app:
        cc = client(app)
        cc.fetch_record(cc.lookup(PAGE_URL, "2013-11")[0])
        assert app.net.status()["wayback_requests"] == 0
    assert set(server.hosts()) == {INDEX, DATA}
