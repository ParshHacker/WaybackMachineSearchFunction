"""net.py: buckets, per-answer cap, offline detector, rate-limit holds, time-outs, User-Agent.

All HTTP goes to an httpx.MockTransport; the clock is fake and sleeping only
moves it (or, for the thread tests, only records the wait), so nothing here
touches the network or really sleeps.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from pastsearch.config import Config
from pastsearch.net import (
    DEFAULT_RETRY_AFTER,
    AnswerBudget,
    CapExceeded,
    Net,
    NetError,
    Offline,
    RateLimited,
    TokenBucket,
    Uplink,
    answer_budget,
    current_budget,
    parse_retry_after,
    submit_in_context,
)
from tests.helpers import T0, FakeClock, FakeServer, fail_with

CDX = "https://web.archive.org/cdx/search/cdx?url=example.com&output=json"
AVAILABLE = "https://archive.org/wayback/available?url=example.com"
PAGE = "https://web.archive.org/web/20090101000000id_/http://example.com/"
OTHER = "https://index.commoncrawl.org/collinfo.json"
LIVE = "http://old-blog.example.com/2009/01/post.html"


def gaps(times: list[float]) -> list[float]:
    return [b - a for a, b in zip(times, times[1:], strict=False)]


# --------------------------------------------------------------- TokenBucket


def test_token_bucket_spaces_calls_evenly(clock: FakeClock) -> None:
    bucket = TokenBucket(2.0, clock=clock, sleep=clock.sleep)
    waits, times = [], []
    for _ in range(5):
        waits.append(bucket.acquire())
        times.append(clock())
    assert waits[0] == 0.0
    assert waits[1:] == pytest.approx([0.5] * 4)
    assert gaps(times) == pytest.approx([0.5] * 4)


def test_token_bucket_never_bursts_after_idle(clock: FakeClock) -> None:
    bucket = TokenBucket(1.0, clock=clock, sleep=clock.sleep)
    bucket.acquire()
    clock.advance(100.0)  # a long idle spell earns no burst
    assert bucket.acquire() == 0.0
    assert bucket.acquire() == pytest.approx(1.0)
    assert bucket.acquire() == pytest.approx(1.0)


def test_token_bucket_under_threads_gives_distinct_evenly_spaced_slots() -> None:
    frozen = FakeClock(frozen=True)  # every thread sees the same instant
    bucket = TokenBucket(4.0, clock=frozen, sleep=frozen.sleep)
    n = 16
    start = threading.Barrier(n)
    waits: list[float] = []
    lock = threading.Lock()

    def worker() -> None:
        start.wait()
        waited = bucket.acquire()
        with lock:
            waits.append(waited)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # One permit per slot, slots 0.25 s apart: never two in the same interval.
    assert sorted(waits) == pytest.approx([i * 0.25 for i in range(n)])
    assert sorted(frozen.sleeps) == pytest.approx([i * 0.25 for i in range(1, n)])


def test_token_bucket_rejects_a_rate_that_is_not_positive() -> None:
    with pytest.raises(ValueError):
        TokenBucket(0)
    with pytest.raises(ValueError):
        TokenBucket(-1.0)


# ------------------------------------------------------------------ buckets in Net


def test_cdx_requests_go_out_at_24_per_minute(make_net, clock: FakeClock) -> None:
    net, server = make_net()
    assert net.cdx_bucket.rate * 60 == pytest.approx(24.0)
    for _ in range(5):
        assert net.get(CDX, kind="cdx").status_code == 200
    assert server.times[0] == T0  # the first one is not delayed
    assert gaps(server.times) == pytest.approx([2.5] * 4)  # 60 s / 24


def test_tool_page_fetches_go_out_at_two_per_second(make_net) -> None:
    net, server = make_net()
    for _ in range(4):
        net.get(PAGE, kind="wayback_page")
    assert gaps(server.times) == pytest.approx([0.5] * 3)


def test_worker_flag_adds_the_one_per_second_worker_bucket(make_net) -> None:
    net, server = make_net()
    for _ in range(4):
        net.get(PAGE, kind="wayback_page", worker=True)
    assert gaps(server.times) == pytest.approx([1.0] * 3)


def test_worker_and_tools_share_the_page_bucket(make_net) -> None:
    net, server = make_net()
    net.get(PAGE, kind="wayback_page", worker=True)  # t=0: worker slot 0, page slot 0
    net.get(PAGE, kind="wayback_page")  # page slot 0.5
    net.get(PAGE, kind="wayback_page", worker=True)  # worker slot 1.0, page slot 1.0
    net.get(PAGE, kind="wayback_page", worker=True)  # worker slot 2.0
    start = server.times[0]
    assert [t - start for t in server.times] == pytest.approx([0.0, 0.5, 1.0, 2.0])


def test_page_bucket_is_shared_by_threads(cfg: Config) -> None:
    frozen = FakeClock(frozen=True)  # every thread sees the same instant
    server = FakeServer(frozen)
    net = Net(cfg, transport=httpx.MockTransport(server), clock=frozen, sleep=frozen.sleep)
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(net.get, PAGE, kind="wayback_page") for _ in range(8)]
            for future in futures:
                assert future.result().status_code == 200
    finally:
        net.close()
    assert server.calls == 8
    assert sorted(frozen.sleeps) == pytest.approx([0.5 * i for i in range(1, 8)])


def test_other_and_live_requests_wait_on_no_bucket(make_net, clock: FakeClock) -> None:
    net, server = make_net()
    for _ in range(5):
        net.get(OTHER, kind="other")
        net.get(LIVE, kind="live")
    assert server.calls == 10
    assert clock.sleeps == []
    assert net.wayback_requests == 0


# ----------------------------------------------------------------- AnswerBudget


def test_answer_budget_unit() -> None:
    budget = AnswerBudget(2)
    assert (budget.cap, budget.used, budget.remaining) == (2, 0, 2)
    budget.spend()
    budget.spend()
    assert (budget.used, budget.remaining) == (2, 0)
    with pytest.raises(CapExceeded) as info:
        budget.spend()
    assert info.value.cap == 2
    assert budget.used == 2
    with pytest.raises(CapExceeded):
        AnswerBudget(0).spend()


def test_seventh_wayback_request_raises_and_is_not_sent(make_net) -> None:
    net, server = make_net()
    with answer_budget(6) as budget:
        for _ in range(3):
            net.get(CDX, kind="cdx")
            net.get(PAGE, kind="wayback_page")
        assert budget.used == 6 and budget.remaining == 0
        with pytest.raises(CapExceeded):
            net.get(PAGE, kind="wayback_page")
        with pytest.raises(CapExceeded):
            net.get(AVAILABLE, kind="cdx")
    assert server.calls == 6
    assert net.wayback_requests == 6


def test_other_and_live_requests_do_not_spend_the_budget(make_net) -> None:
    net, server = make_net()
    with answer_budget(6) as budget:
        for _ in range(10):
            net.get(OTHER, kind="other")
            net.get(LIVE, kind="live")
        assert budget.used == 0
        for _ in range(6):
            net.get(CDX, kind="cdx")
        with pytest.raises(CapExceeded):
            net.get(CDX, kind="cdx")
        net.get(OTHER, kind="other")  # still allowed once the Wayback cap is spent
        net.get(LIVE, kind="live")
    assert server.calls == 28


def test_budget_is_shared_by_threads_started_with_submit_in_context(make_net) -> None:
    net, server = make_net()
    outcomes: list[str] = []
    with answer_budget(6) as budget, ThreadPoolExecutor(max_workers=4) as pool:
        futures = [submit_in_context(pool, net.get, PAGE, kind="wayback_page") for _ in range(10)]
        seen = [submit_in_context(pool, current_budget) for _ in range(4)]
        for future in futures:
            try:
                future.result()
                outcomes.append("sent")
            except CapExceeded:
                outcomes.append("capped")
        assert all(f.result() is budget for f in seen)
    assert outcomes.count("sent") == 6
    assert outcomes.count("capped") == 4
    assert budget.used == 6
    assert server.calls == 6


def test_answer_budget_is_reentrant() -> None:
    assert current_budget() is None
    with answer_budget(6) as outer:
        outer.spend()
        with answer_budget(100) as inner:  # joins the outer budget; its own cap is ignored
            assert inner is outer
            assert current_budget() is outer
            for _ in range(5):
                inner.spend()
            with pytest.raises(CapExceeded):
                inner.spend()
        assert current_budget() is outer
        assert outer.used == 6
    assert current_budget() is None


def test_answer_budget_default_cap_is_six() -> None:
    with answer_budget() as budget:
        assert budget.cap == 6


def test_without_an_open_budget_there_is_no_per_answer_cap(make_net) -> None:
    net, server = make_net()
    for _ in range(8):
        net.get(PAGE, kind="wayback_page", worker=True)
    assert server.calls == 8
    assert net.wayback_requests == 8


# ----------------------------------------------------------------- offline detector


def test_uplink_unit_flips_and_probes(clock: FakeClock) -> None:
    uplink = Uplink(3, 30.0, clock)
    uplink.record_failure()
    uplink.record_failure()
    uplink.record_success()  # not consecutive any more
    uplink.record_failure()
    uplink.record_failure()
    assert not uplink.offline and uplink.allow_attempt()
    uplink.record_failure()
    assert uplink.offline
    assert not uplink.allow_attempt()
    clock.advance(30.0)
    assert uplink.allow_attempt()  # the probe
    assert not uplink.allow_attempt()  # only one per window
    uplink.record_success()
    assert not uplink.offline and uplink.failures == 0


def test_offline_after_three_consecutive_failures_and_no_send(make_net, clock) -> None:
    net, server = make_net(fail_with(httpx.ConnectError))
    for attempt in range(3):
        assert not net.uplink.offline, attempt
        with pytest.raises(NetError):
            net.get(OTHER, kind="other")
    assert net.uplink.offline
    assert server.calls == 3
    sleeps_before = list(clock.sleeps)
    for kind, url in (("other", OTHER), ("cdx", CDX), ("wayback_page", PAGE), ("live", LIVE)):
        with pytest.raises(Offline):
            net.get(url, kind=kind)
    assert server.calls == 3  # nothing sent while offline
    assert clock.sleeps == sleeps_before  # and nothing waited: it fails at once


def test_offline_budget_is_not_spent(make_net) -> None:
    net, server = make_net(fail_with(httpx.ConnectError))
    for _ in range(3):
        with pytest.raises(NetError):
            net.get(OTHER, kind="other")
    with answer_budget(6) as budget:
        with pytest.raises(Offline):
            net.get(CDX, kind="cdx")
        assert budget.used == 0


def test_one_probe_per_window_then_back_online_on_success(make_net, clock) -> None:
    state = {"up": False}

    def respond(request: httpx.Request) -> httpx.Response:
        if not state["up"]:
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(200, text="ok")

    net, server = make_net(respond)
    for _ in range(3):
        with pytest.raises(NetError):
            net.get(CDX, kind="cdx")
    assert net.uplink.offline and server.calls == 3

    clock.advance(10.0)
    with pytest.raises(Offline):
        net.get(OTHER, kind="other")
    assert server.calls == 3

    clock.advance(25.0)  # past the 30 s probe window
    with pytest.raises(NetError):
        net.get(OTHER, kind="other")  # the probe goes out, and fails
    assert server.calls == 4 and net.uplink.offline
    with pytest.raises(Offline):
        net.get(OTHER, kind="other")  # a second request in the same window is refused
    assert server.calls == 4

    state["up"] = True
    clock.advance(30.0)
    assert net.get(OTHER, kind="other").status_code == 200  # the next probe succeeds
    assert not net.uplink.offline
    for _ in range(3):
        net.get(OTHER, kind="other")
    assert server.calls == 8


def test_any_http_status_counts_as_the_uplink_being_up(make_net) -> None:
    statuses = iter([None, None, 404, None, None])

    def respond(request: httpx.Request) -> httpx.Response:
        status = next(statuses)
        if status is None:
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(status)

    net, _ = make_net(respond)
    for _ in range(2):
        with pytest.raises(NetError):
            net.get(OTHER, kind="other")
    assert net.get(OTHER, kind="other").status_code == 404  # resets the count
    for _ in range(2):
        with pytest.raises(NetError):
            net.get(OTHER, kind="other")
    assert not net.uplink.offline and net.uplink.failures == 2


def test_live_failures_never_count_towards_offline(make_net) -> None:
    net, server = make_net(fail_with(httpx.ConnectError))
    for _ in range(2):
        with pytest.raises(NetError):
            net.get(OTHER, kind="other")
    for _ in range(5):
        with pytest.raises(NetError):
            net.get(LIVE, kind="live")  # dead blogs, NXDOMAIN: not an outage
    assert not net.uplink.offline
    assert net.uplink.failures == 2
    assert server.calls == 7


def test_timeout_is_a_net_error_and_an_infrastructure_failure(make_net) -> None:
    net, server = make_net(fail_with(httpx.ReadTimeout))
    with pytest.raises(NetError) as info:
        net.get(CDX, kind="cdx")
    assert info.value.timed_out
    assert isinstance(info.value.__cause__, httpx.ReadTimeout)
    assert net.uplink.failures == 1
    assert server.calls == 1  # not retried


def test_bad_urls_are_rejected_without_sending_or_counting(make_net) -> None:
    net, server = make_net()
    with answer_budget(6) as budget:
        for url in ("ftp://example.com/file", "mailto:someone@example.invalid", "http://"):
            with pytest.raises(NetError):
                net.get(url, kind="wayback_page")
        assert budget.used == 0
    assert server.calls == 0
    assert net.uplink.failures == 0


def test_unknown_kind_is_an_error(make_net) -> None:
    net, server = make_net()
    with pytest.raises(ValueError):
        net.get(OTHER, kind="sideways")
    with pytest.raises(ValueError):
        net.before_request("sideways")
    assert server.calls == 0


# -------------------------------------------------------------- rate-limit holds


def test_429_with_retry_after_raises_and_holds_the_archive(make_net, clock) -> None:
    replies = iter([httpx.Response(429, headers={"Retry-After": "120"})])

    def respond(request: httpx.Request) -> httpx.Response:
        return next(replies, httpx.Response(200, text="ok"))

    net, server = make_net(respond)
    with pytest.raises(RateLimited) as info:
        net.get(CDX, kind="cdx")
    assert info.value.retry_after == pytest.approx(120.0)
    assert server.calls == 1  # never retried
    assert not net.uplink.offline

    clock.advance(60.0)
    with answer_budget(6) as budget:
        with pytest.raises(RateLimited) as held:
            net.get(CDX, kind="cdx")
        assert held.value.retry_after == pytest.approx(60.0, abs=1.0)
        with pytest.raises(RateLimited):
            net.get(PAGE, kind="wayback_page")
        with pytest.raises(RateLimited):
            net.get(AVAILABLE, kind="cdx")  # archive.org and web.archive.org are one service
        assert budget.used == 0  # a held request spends nothing
    assert server.calls == 1  # and is not sent

    assert net.get(OTHER, kind="other").status_code == 200  # other hosts are not held
    assert server.calls == 2

    clock.advance(61.0)
    assert net.get(CDX, kind="cdx").status_code == 200
    assert server.calls == 3


def test_429_without_retry_after_holds_for_the_default(make_net, clock) -> None:
    replies = iter([httpx.Response(429)])
    net, server = make_net(lambda r: next(replies, httpx.Response(200)))
    with pytest.raises(RateLimited) as info:
        net.get(PAGE, kind="wayback_page")
    assert info.value.retry_after == DEFAULT_RETRY_AFTER == 60.0
    clock.advance(59.0)
    with pytest.raises(RateLimited):
        net.get(PAGE, kind="wayback_page")
    clock.advance(2.0)
    assert net.get(PAGE, kind="wayback_page").status_code == 200
    assert server.calls == 2


def test_503_with_retry_after_is_a_rate_limit_but_plain_503_is_returned(make_net) -> None:
    replies = iter([httpx.Response(503), httpx.Response(503, headers={"Retry-After": "30"})])
    net, server = make_net(lambda r: next(replies, httpx.Response(200)))
    assert net.get(CDX, kind="cdx").status_code == 503
    with pytest.raises(RateLimited) as info:
        net.get(CDX, kind="cdx")
    assert info.value.retry_after == pytest.approx(30.0)
    assert server.calls == 2


def test_nothing_is_ever_retried(make_net) -> None:
    cases = [
        ("other", OTHER, lambda r: httpx.Response(429, headers={"Retry-After": "5"})),
        ("live", LIVE, lambda r: httpx.Response(503)),
        ("cdx", CDX, lambda r: httpx.Response(500)),
        ("wayback_page", PAGE, lambda r: httpx.Response(502)),
        ("cdx", CDX, fail_with(httpx.ConnectError)),
        ("live", LIVE, fail_with(httpx.ConnectTimeout)),
    ]
    for kind, url, respond in cases:
        net, server = make_net(respond)
        try:
            response = net.get(url, kind=kind)
        except NetError:
            pass
        else:
            assert response.status_code >= 400  # handed back to the caller as it came
        assert server.calls == 1, (kind, url)


def test_parse_retry_after() -> None:
    assert parse_retry_after("120") == 120.0
    assert parse_retry_after(" 7 ") == 7.0
    assert parse_retry_after(None) == DEFAULT_RETRY_AFTER
    assert parse_retry_after("soon") == DEFAULT_RETRY_AFTER
    assert parse_retry_after("-5") == 0.0
    assert parse_retry_after("999999999") == 86400.0
    later = format_datetime(datetime.now(UTC) + timedelta(seconds=90), usegmt=True)
    assert parse_retry_after(later) == pytest.approx(90.0, abs=3.0)


# ------------------------------------------------------- time-outs and identity


def test_timeouts_are_the_configured_15_seconds(make_net) -> None:
    net, server = make_net()
    assert net.cfg.timeout_seconds == 15.0
    assert net.client.timeout.connect == 15.0
    assert net.client.timeout.read == 15.0
    net.get(OTHER, kind="other")
    net.get(LIVE, kind="live", timeout=5.0)  # a caller may shorten it...
    net.get(LIVE, kind="live", timeout=600.0)  # ...but never lengthen it
    seen = [request.extensions["timeout"] for request in server.requests]
    assert (seen[0]["connect"], seen[0]["read"]) == (15.0, 15.0)
    assert (seen[1]["connect"], seen[1]["read"]) == (5.0, 5.0)
    assert (seen[2]["connect"], seen[2]["read"]) == (15.0, 15.0)


def test_timeout_follows_the_config(make_net) -> None:
    net, server = make_net(timeout_seconds=4.0)
    net.get(CDX, kind="cdx")
    timeout = server.requests[0].extensions["timeout"]
    assert (timeout["connect"], timeout["read"]) == (4.0, 4.0)


def test_user_agent_is_sent_on_every_request(make_net) -> None:
    net, server = make_net(contact="https://operator.example.invalid/contact")
    expected = net.cfg.user_agent
    assert expected.startswith("pastsearch/") and "(+https://operator.example.invalid" in expected
    net.get(CDX, kind="cdx")
    net.get(PAGE, kind="wayback_page", worker=True)
    net.get(OTHER, kind="other", params={"q": "x"})
    net.get(LIVE, kind="live", headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"})
    assert server.calls == 4
    assert [r.headers["user-agent"] for r in server.requests] == [expected] * 4
    assert server.requests[3].headers["accept"] == "text/html"
    assert server.requests[2].url.params["q"] == "x"


def test_redirects_are_followed_unless_asked_not_to(make_net) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/old":
            return httpx.Response(301, headers={"Location": "http://old-blog.example.com/new"})
        return httpx.Response(200, text="moved here")

    net, server = make_net(respond)
    response = net.get("http://old-blog.example.com/old", kind="live")
    assert response.status_code == 200 and str(response.url).endswith("/new")
    assert all(r.headers["user-agent"] == net.cfg.user_agent for r in server.requests)
    response = net.get("http://old-blog.example.com/old", kind="live", follow_redirects=False)
    assert response.status_code == 301


# -------------------------------------------------- before_request / after_request


def test_before_request_does_the_same_accounting_as_get(make_net, clock) -> None:
    net, server = make_net()
    with answer_budget(3) as budget:
        assert net.before_request("cdx") == 0.0
        assert net.before_request("cdx") == pytest.approx(2.5)  # the CDX bucket
        assert net.before_request("wayback_page", worker=True) == 0.0
        assert budget.used == 3
        with pytest.raises(CapExceeded):
            net.before_request("wayback_page")
        net.before_request("other")
        net.before_request("live")
        assert budget.used == 3
    assert net.wayback_requests == 3
    assert server.calls == 0  # the accounting itself sends nothing

    # The worker flag waits on both page buckets, as get does.
    clock.advance(100.0)
    net.before_request("wayback_page", worker=True)
    assert net.before_request("wayback_page", worker=True) == pytest.approx(1.0)
    assert net.before_request("wayback_page") == pytest.approx(0.5)


def test_after_request_drives_the_offline_detector(make_net, clock) -> None:
    net, _ = make_net()
    for _ in range(5):
        net.after_request("live", ok=False)
    assert not net.uplink.offline
    for _ in range(3):
        net.after_request("cdx", ok=False)
    assert net.uplink.offline
    with pytest.raises(Offline):
        net.before_request("cdx")
    clock.advance(30.0)
    net.before_request("cdx")  # the probe
    net.after_request("cdx", ok=True)
    assert not net.uplink.offline
    net.before_request("other")


def test_after_request_with_retry_after_holds_the_archive(make_net, clock) -> None:
    net, server = make_net()
    net.after_request("cdx", ok=True, retry_after=30.0)
    with pytest.raises(RateLimited) as info:
        net.before_request("cdx")
    assert info.value.retry_after == pytest.approx(30.0)
    with pytest.raises(RateLimited):
        net.before_request("wayback_page", url=PAGE)
    with pytest.raises(RateLimited):
        net.get(CDX, kind="cdx")  # get honours a hold set by the split accounting
    assert server.calls == 0
    net.before_request("other", url=OTHER)  # another host is not held
    clock.advance(30.0)
    net.before_request("cdx")
    assert net.get(CDX, kind="cdx").status_code == 200


def test_status_snapshot(make_net) -> None:
    net, _ = make_net(lambda r: httpx.Response(429, headers={"Retry-After": "10"}))
    with pytest.raises(RateLimited):
        net.get(CDX, kind="cdx")
    status = net.status()
    assert status["offline"] is False
    assert status["wayback_requests"] == 1
    assert status["rate_limit_holds"] == {"archive.org": 10.0}
    assert status["user_agent"] == net.cfg.user_agent
