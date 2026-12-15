"""net.py: buckets, per-answer cap, offline detector, rate-limit holds, time-outs, User-Agent.

All HTTP goes to an httpx.MockTransport; the clock is fake and sleeping only
moves it (or, for the thread tests, only records the wait), so nothing here
touches the network or really sleeps.
"""

from __future__ import annotations

import contextvars
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from pastsearch.config import Config
from pastsearch.net import (
    DEFAULT_RETRY_AFTER,
    MIN_RETRY_AFTER,
    AnswerBudget,
    CapExceeded,
    Net,
    NetError,
    Offline,
    PastsearchError,
    RateLimited,
    TokenBucket,
    Uplink,
    answer_budget,
    archive_kind,
    current_budget,
    parse_retry_after,
    submit_in_context,
)
from tests.helpers import T0, FakeClock, FakeServer, Responder, fail_with

CDX = "https://web.archive.org/cdx/search/cdx?url=example.com&output=json"
AVAILABLE = "https://archive.org/wayback/available?url=example.com"
PAGE = "https://web.archive.org/web/20090101000000id_/http://example.com/"
OTHER = "https://index.commoncrawl.org/collinfo.json"
ARQUIVO = "https://arquivo.pt/textsearch?q=netbook"
HN = "https://hn.algolia.com/api/v1/search?query=netbook"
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
        assert net.get(CDX, kind="cdx", uncapped=True).status_code == 200
    assert server.times[0] == T0  # the first one is not delayed
    assert gaps(server.times) == pytest.approx([2.5] * 4)  # 60 s / 24


def test_tool_page_fetches_go_out_at_two_per_second(make_net) -> None:
    net, server = make_net()
    for _ in range(4):
        net.get(PAGE, kind="wayback_page", uncapped=True)
    assert gaps(server.times) == pytest.approx([0.5] * 3)


def test_worker_flag_adds_the_one_per_second_worker_bucket(make_net) -> None:
    net, server = make_net()
    for _ in range(4):
        net.get(PAGE, kind="wayback_page", worker=True)
    assert gaps(server.times) == pytest.approx([1.0] * 3)


def test_worker_and_tools_share_the_page_bucket(make_net) -> None:
    net, server = make_net()
    net.get(PAGE, kind="wayback_page", worker=True)  # t=0: worker slot 0, page slot 0
    net.get(PAGE, kind="wayback_page", uncapped=True)  # page slot 0.5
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
            futures = [
                pool.submit(net.get, PAGE, kind="wayback_page", uncapped=True) for _ in range(8)
            ]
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
    for attempt, url in enumerate((OTHER, ARQUIVO, HN)):  # three services, one uplink
        assert not net.uplink.offline, attempt
        with pytest.raises(NetError):
            net.get(url, kind="other")
    assert net.uplink.offline
    assert server.calls == 3
    sleeps_before = list(clock.sleeps)
    for kind, url in (("other", OTHER), ("cdx", CDX), ("wayback_page", PAGE), ("live", LIVE)):
        with pytest.raises(Offline):
            net.get(url, kind=kind, uncapped=True)
    assert server.calls == 3  # nothing sent while offline
    assert clock.sleeps == sleeps_before  # and nothing waited: it fails at once


def test_offline_budget_is_not_spent(make_net) -> None:
    net, server = make_net(fail_with(httpx.ConnectError))
    for url in (OTHER, ARQUIVO, HN):
        with pytest.raises(NetError):
            net.get(url, kind="other")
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
            net.get(CDX, kind="cdx", uncapped=True)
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
        net.get(CDX, kind="cdx", uncapped=True)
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
        net.get(CDX, kind="cdx", uncapped=True)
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
    assert net.get(CDX, kind="cdx", uncapped=True).status_code == 200
    assert server.calls == 3


def test_429_without_retry_after_holds_for_the_default(make_net, clock) -> None:
    replies = iter([httpx.Response(429)])
    net, server = make_net(lambda r: next(replies, httpx.Response(200)))
    with pytest.raises(RateLimited) as info:
        net.get(PAGE, kind="wayback_page", uncapped=True)
    assert info.value.retry_after == DEFAULT_RETRY_AFTER == 60.0
    clock.advance(59.0)
    with pytest.raises(RateLimited):
        net.get(PAGE, kind="wayback_page", uncapped=True)
    clock.advance(2.0)
    assert net.get(PAGE, kind="wayback_page", uncapped=True).status_code == 200
    assert server.calls == 2


def test_503_with_retry_after_is_a_rate_limit_but_plain_503_is_returned(make_net) -> None:
    replies = iter([httpx.Response(503), httpx.Response(503, headers={"Retry-After": "30"})])
    net, server = make_net(lambda r: next(replies, httpx.Response(200)))
    assert net.get(CDX, kind="cdx", uncapped=True).status_code == 503
    with pytest.raises(RateLimited) as info:
        net.get(CDX, kind="cdx", uncapped=True)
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
            response = net.get(url, kind=kind, uncapped=True)
        except NetError:
            pass
        else:
            assert response.status_code >= 400  # handed back to the caller as it came
        assert server.calls == 1, (kind, url)


def test_parse_retry_after() -> None:
    assert parse_retry_after("120") == 120.0
    assert parse_retry_after(" 17 ") == 17.0
    assert parse_retry_after(" 7 ") == MIN_RETRY_AFTER == 10.0  # a 429 always means a real pause
    assert parse_retry_after(None) == DEFAULT_RETRY_AFTER
    assert parse_retry_after("soon") == DEFAULT_RETRY_AFTER
    assert parse_retry_after("-5") == DEFAULT_RETRY_AFTER
    assert parse_retry_after("0") == DEFAULT_RETRY_AFTER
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
    net.get(CDX, kind="cdx", uncapped=True)
    timeout = server.requests[0].extensions["timeout"]
    assert (timeout["connect"], timeout["read"]) == (4.0, 4.0)


def test_user_agent_is_sent_on_every_request(make_net) -> None:
    net, server = make_net(contact="https://operator.example.invalid/contact")
    expected = net.cfg.user_agent
    assert expected.startswith("pastsearch/") and "(+https://operator.example.invalid" in expected
    net.get(CDX, kind="cdx", uncapped=True)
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
    assert net.before_request("wayback_page", uncapped=True) == pytest.approx(0.5)


def test_after_request_drives_the_offline_detector(make_net, clock) -> None:
    net, _ = make_net()
    for _ in range(5):
        net.after_request("live", ok=False)
    assert not net.uplink.offline
    for _ in range(3):
        net.after_request("cdx", ok=False)
    assert net.uplink.offline
    with pytest.raises(Offline):
        net.before_request("cdx", uncapped=True)
    clock.advance(30.0)
    net.before_request("cdx", uncapped=True)  # the probe
    net.after_request("cdx", ok=True)
    assert not net.uplink.offline
    net.before_request("other")


def test_after_request_with_retry_after_holds_the_archive(make_net, clock) -> None:
    net, server = make_net()
    net.after_request("cdx", ok=True, retry_after=30.0)
    with pytest.raises(RateLimited) as info:
        net.before_request("cdx", uncapped=True)
    assert info.value.retry_after == pytest.approx(30.0)
    with pytest.raises(RateLimited):
        net.before_request("wayback_page", url=PAGE, uncapped=True)
    with pytest.raises(RateLimited):
        net.get(CDX, kind="cdx", uncapped=True)  # get honours a hold set by the split accounting
    assert server.calls == 0
    net.before_request("other", url=OTHER)  # another host is not held
    clock.advance(30.0)
    net.before_request("cdx", uncapped=True)
    assert net.get(CDX, kind="cdx", uncapped=True).status_code == 200


def test_status_snapshot(make_net) -> None:
    net, _ = make_net(lambda r: httpx.Response(429, headers={"Retry-After": "10"}))
    with pytest.raises(RateLimited):
        net.get(CDX, kind="cdx", uncapped=True)
    status = net.status()
    assert status["offline"] is False
    assert status["wayback_requests"] == 1
    assert status["rate_limit_holds"] == {"archive.org": 10.0}
    assert status["user_agent"] == net.cfg.user_agent


# ------------------------------------------- fixes from the adversarial review


def _race_with_a_parked_request(
    cfg: Config,
    clock: FakeClock,
    first_answer: Responder,
    prime: Callable[[Net], object] | None = None,
) -> tuple[Net, FakeServer, AnswerBudget, BaseException | None]:
    """Request A is in flight while request B sits in the CDX bucket; then A's answer lands.

    A (another thread) reaches the server and is held there until B has passed
    every check and is asleep in the bucket. Then A gets ``first_answer`` and
    finishes; only then does B wake up. Any later request is answered 200, so a
    request that should have been refused shows up as sent.
    """
    a_inside, b_parked, a_done = threading.Event(), threading.Event(), threading.Event()
    calls = iter(range(1000))

    def respond(request: httpx.Request) -> httpx.Response:
        if next(calls) > 0:
            return httpx.Response(200, text="sent anyway")
        a_inside.set()
        assert b_parked.wait(5), "B never reached the bucket"
        return first_answer(request)

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        b_parked.set()
        assert a_done.wait(5), "A never finished"

    server = FakeServer(clock, respond)
    net = Net(cfg, transport=httpx.MockTransport(server), clock=clock, sleep=sleep)
    if prime is not None:
        prime(net)

    def request_a() -> None:
        try:
            net.get(CDX, kind="cdx", uncapped=True)
        except PastsearchError:
            pass
        finally:
            a_done.set()

    thread = threading.Thread(target=request_a)
    thread.start()
    raised: BaseException | None = None
    try:
        assert a_inside.wait(5)
        with answer_budget(6) as budget:
            try:
                net.get(CDX, kind="cdx")  # B: takes the next slot, 2.5 s on, and waits
            except PastsearchError as exc:
                raised = exc
    finally:
        thread.join()
        net.close()
    return net, server, budget, raised


def test_a_request_waiting_in_the_bucket_honours_a_hold_set_meanwhile(
    cfg: Config, clock: FakeClock
) -> None:
    net, server, budget, raised = _race_with_a_parked_request(
        cfg, clock, lambda r: httpx.Response(429, headers={"Retry-After": "120"})
    )
    assert isinstance(raised, RateLimited)
    assert server.calls == 1  # B was never sent
    assert budget.used == 0  # and got its spend back
    assert net.wayback_requests == 1


def test_a_request_waiting_in_the_bucket_is_refused_when_the_uplink_flips(
    cfg: Config, clock: FakeClock
) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    def two_failures_on_record(net: Net) -> None:
        for _ in range(2):
            net.after_request("cdx", ok=False, url=CDX)  # A's failure will be the third

    net, server, budget, raised = _race_with_a_parked_request(
        cfg, clock, down, prime=two_failures_on_record
    )
    assert isinstance(raised, Offline)
    assert net.uplink.offline
    assert server.calls == 1  # B was never sent
    assert budget.used == 0


def _short_timestamp_redirects(request: httpx.Request) -> httpx.Response:
    """/web/2009id_/... answers 302 to the full 14-digit memento, as the Wayback does."""
    path = request.url.raw_path.decode()
    if path.startswith("/web/2009id_/"):
        target = path.replace("/web/2009id_/", "/web/20090105123456id_/", 1)
        return httpx.Response(302, headers={"Location": target})
    return httpx.Response(200, text="memento")


def test_every_redirect_hop_to_the_archive_is_spent_and_paced(make_net) -> None:
    net, server = make_net(_short_timestamp_redirects)
    with answer_budget(6) as budget:
        for n in range(3):
            response = net.get(
                f"https://web.archive.org/web/2009id_/http://example.com/p{n}",
                kind="wayback_page",
            )
            assert response.status_code == 200 and response.text == "memento"
            assert [r.status_code for r in response.history] == [302]
            assert "/web/20090105123456id_/" in str(response.url)
        assert budget.used == 6 == server.calls  # one spend per request on the wire
        with pytest.raises(CapExceeded):
            net.get(
                "https://web.archive.org/web/2009id_/http://example.com/p9", kind="wayback_page"
            )
    assert server.calls == 6
    assert net.wayback_requests == 6
    assert gaps(server.times) == pytest.approx([0.5] * 5)  # hops wait on the page bucket too


def test_a_redirect_hop_past_the_cap_is_not_sent(make_net) -> None:
    net, server = make_net(_short_timestamp_redirects)
    with answer_budget(3) as budget:
        net.get("https://web.archive.org/web/2009id_/http://example.com/a", kind="wayback_page")
        with pytest.raises(
            CapExceeded
        ):  # its first hop is the third request, its second the fourth
            net.get("https://web.archive.org/web/2009id_/http://example.com/b", kind="wayback_page")
        assert budget.used == 3
    assert server.calls == 3


def test_a_request_to_the_archive_is_a_wayback_request_whatever_its_kind(make_net, clock) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "gone.example.com":
            return httpx.Response(301, headers={"Location": PAGE})
        return httpx.Response(200, text="ok")

    net, server = make_net(respond)
    with answer_budget(6) as budget:
        for _ in range(3):
            net.get(PAGE, kind="live")  # e.g. a "live GET first" on a replay link
            net.get("http://gone.example.com/", kind="live")  # a dead site sent to its copy
        assert budget.used == 6
        with pytest.raises(CapExceeded):
            net.get(PAGE, kind="other")
    archive = [host for host in server.hosts() if host == "web.archive.org"]
    assert len(archive) == 6 == net.wayback_requests
    assert server.calls == 9
    assert clock.sleeps  # the page bucket paced them


def test_a_429_on_a_live_request_to_the_archive_still_holds_it(make_net) -> None:
    net, server = make_net(lambda r: httpx.Response(429, headers={"Retry-After": "120"}))
    with answer_budget(6):
        with pytest.raises(RateLimited):
            net.get(PAGE, kind="live")
        with pytest.raises(RateLimited):
            net.get(CDX, kind="cdx")  # held, not sent
    assert server.calls == 1
    assert net.held_for(CDX) == pytest.approx(120.0)


def test_archive_kind_comes_from_the_host_and_path() -> None:
    assert archive_kind(CDX) == "cdx"
    assert archive_kind(AVAILABLE) == "cdx"
    assert archive_kind(PAGE) == "wayback_page"
    assert archive_kind("http://ARCHIVE.org/details/x") == "wayback_page"
    assert archive_kind(OTHER) is None and archive_kind(LIVE) is None
    assert archive_kind("http://notarchive.org/cdx") is None
    assert archive_kind(None) is None


class _Trickle(httpx.SyncByteStream):
    """A body that arrives one byte per read, each read taking ``step`` seconds of fake time."""

    def __init__(self, clock: FakeClock, chunks: int, step: float) -> None:
        self.clock, self.chunks, self.step = clock, chunks, step
        self.read = 0

    def __iter__(self):  # type: ignore[override]
        for _ in range(self.chunks):
            self.clock.advance(self.step)
            self.read += 1
            yield b"x"


@pytest.mark.parametrize("kind, counts", [("other", True), ("live", False)])
def test_a_trickling_body_times_out_as_a_whole(make_net, clock, kind: str, counts: bool) -> None:
    trickle = _Trickle(clock, chunks=10, step=0.6)  # every read is quick, the whole is not
    net, server = make_net(lambda r: httpx.Response(200, stream=trickle), timeout_seconds=1.0)
    with pytest.raises(NetError) as info:
        net.get(OTHER if kind == "other" else LIVE, kind=kind)
    assert info.value.timed_out
    assert trickle.read == 2  # abandoned as soon as the deadline passed
    assert net.uplink.failures == (1 if counts else 0)  # a slow dead blog is not an outage


def test_a_shorter_per_call_timeout_bounds_the_whole_exchange_too(make_net, clock) -> None:
    trickle = _Trickle(clock, chunks=10, step=0.6)
    net, _ = make_net(lambda r: httpx.Response(200, stream=trickle))
    with pytest.raises(NetError) as info:
        net.get(LIVE, kind="live", timeout=1.0)
    assert info.value.timed_out and trickle.read == 2


def test_a_body_over_max_body_bytes_is_refused(make_net, clock) -> None:
    net, _ = make_net(lambda r: httpx.Response(200, content=b"y" * 200), max_body_bytes=100)
    with pytest.raises(NetError) as info:
        net.get(LIVE, kind="live")
    assert info.value.too_large and not info.value.timed_out
    assert not net.uplink.offline and net.uplink.failures == 0  # the far end did answer

    # A declared length over the cap is refused before a byte of the body is read.
    trickle = _Trickle(clock, chunks=10, step=0.0)
    net2, _ = make_net(
        lambda r: httpx.Response(200, headers={"Content-Length": "999999"}, stream=trickle),
        max_body_bytes=100,
    )
    with pytest.raises(NetError) as declared:
        net2.get(LIVE, kind="live")
    assert declared.value.too_large and trickle.read == 0


def test_a_live_request_never_takes_the_probe_slot(make_net, clock) -> None:
    state = {"archive_up": False}

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "old-blog.example.com":
            raise httpx.ConnectError("dead blog", request=request)
        if not state["archive_up"]:
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(200, text="ok")

    net, server = make_net(respond)
    for _ in range(3):
        with pytest.raises(NetError):
            net.get(CDX, kind="cdx", uncapped=True)
    assert net.uplink.offline
    state["archive_up"] = True
    clock.advance(30.0)  # a probe is due
    with pytest.raises(Offline):
        net.get(LIVE, kind="live")  # refused at once; the slot is left for the Archive
    assert server.calls == 3
    assert net.get(CDX, kind="cdx", uncapped=True).status_code == 200  # the probe
    assert not net.uplink.offline


def test_a_request_refused_by_the_cap_does_not_burn_the_probe(make_net, clock) -> None:
    replies = iter([None, None, None])

    def respond(request: httpx.Request) -> httpx.Response:
        if next(replies, "up") is None:
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(200, text="ok")

    net, server = make_net(respond)
    for _ in range(3):
        with pytest.raises(NetError):
            net.get(CDX, kind="cdx", uncapped=True)
    clock.advance(30.0)
    with answer_budget(0), pytest.raises(CapExceeded):
        net.get(CDX, kind="cdx")
    assert net.get(CDX, kind="cdx", uncapped=True).status_code == 200  # the probe was still there
    assert not net.uplink.offline and server.calls == 4


def test_one_dead_service_does_not_take_the_uplink_offline(make_net) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host in ("searxng", "arquivo.pt"):
            raise httpx.ConnectError("stopped container", request=request)
        return httpx.Response(200, text="ok")

    net, server = make_net(respond)
    for _ in range(5):
        with pytest.raises(NetError):
            net.get("http://searxng:8080/search?q=netbook&format=json", kind="other")
    assert not net.uplink.offline and net.uplink.failures == 5
    assert net.get(CDX, kind="cdx", uncapped=True).status_code == 200  # the Archive still answers

    # Failures across two services with no success between them do flip it.
    for url in ("http://searxng:8080/search?q=a", ARQUIVO, "http://searxng:8080/search?q=b"):
        with pytest.raises(NetError):
            net.get(url, kind="other")
    assert net.uplink.offline


def test_a_zero_or_past_retry_after_still_holds(make_net, clock) -> None:
    replies = iter([httpx.Response(429, headers={"Retry-After": "0"})])
    net, server = make_net(lambda r: next(replies, httpx.Response(200)))
    with pytest.raises(RateLimited) as info:
        net.get(PAGE, kind="wayback_page", uncapped=True)
    assert info.value.retry_after == DEFAULT_RETRY_AFTER
    clock.advance(1.0)
    with pytest.raises(RateLimited):
        net.get(PAGE, kind="wayback_page", uncapped=True)
    assert server.calls == 1


def test_an_http_date_retry_after_is_measured_against_the_response_date(make_net) -> None:
    served = datetime(2015, 10, 21, 7, 28, 0, tzinfo=UTC)  # the server's clock, years off ours
    headers = {
        "Date": format_datetime(served, usegmt=True),
        "Retry-After": format_datetime(served + timedelta(seconds=300), usegmt=True),
    }
    net, _ = make_net(lambda r: httpx.Response(429, headers=headers))
    with pytest.raises(RateLimited) as info:
        net.get(CDX, kind="cdx", uncapped=True)
    assert info.value.retry_after == pytest.approx(300.0)
    assert parse_retry_after(headers["Retry-After"], now=served) == pytest.approx(300.0)


def test_after_request_floors_a_tiny_hold(make_net) -> None:
    net, _ = make_net()
    net.after_request("cdx", ok=True, retry_after=0.0)
    assert net.held_for() == pytest.approx(DEFAULT_RETRY_AFTER)
    net2, _ = make_net()
    net2.after_request("cdx", ok=True, retry_after=2.0)
    assert net2.held_for() == pytest.approx(MIN_RETRY_AFTER)


def test_a_wayback_request_outside_any_budget_fails_loudly(make_net) -> None:
    net, server = make_net()
    for url, kind in ((CDX, "cdx"), (PAGE, "wayback_page"), (PAGE, "live")):
        with pytest.raises(RuntimeError, match="answer_budget"):
            net.get(url, kind=kind)
    with pytest.raises(RuntimeError):
        net.before_request("cdx")
    assert server.calls == 0 and net.wayback_requests == 0
    net.get(OTHER, kind="other")  # other kinds need no budget
    net.get(CDX, kind="cdx", worker=True)  # the frontier worker says why it is uncapped
    net.get(CDX, kind="cdx", uncapped=True)
    assert server.calls == 3


def test_a_thread_that_did_not_copy_the_context_cannot_escape_the_cap(make_net) -> None:
    net, server = make_net()
    with answer_budget(6) as budget:
        # A thread started without submit_in_context runs in a context of its own:
        # Context().run is that, the same on every Python version.
        with pytest.raises(RuntimeError):
            contextvars.Context().run(net.get, CDX, kind="cdx")
        assert budget.used == 0
    assert server.calls == 0


def test_a_capped_request_takes_no_bucket_slot(make_net, clock) -> None:
    net, server = make_net()
    with answer_budget(1):
        net.get(PAGE, kind="wayback_page")
        sleeps, now = len(clock.sleeps), clock()
        for _ in range(3):
            with pytest.raises(CapExceeded):
                net.get(PAGE, kind="wayback_page")
        assert (len(clock.sleeps), clock()) == (sleeps, now)  # nothing waited for a slot
    with answer_budget(6):
        net.get(PAGE, kind="wayback_page")
    assert gaps(server.times) == pytest.approx([0.5])  # the next slot after the last real one


def test_offline_is_reported_before_a_hold(make_net) -> None:
    net, server = make_net()
    net.after_request("cdx", ok=True, retry_after=60.0)
    for _ in range(3):
        net.after_request("cdx", ok=False)
    with pytest.raises(Offline):
        net.get(CDX, kind="cdx", uncapped=True)
    with pytest.raises(Offline):
        net.before_request("cdx", uncapped=True)
    assert server.calls == 0


def test_the_environment_proxy_is_never_used(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    with Net(cfg) as net:  # no transport: the production path
        assert net.client.trust_env is False
        assert net.client._mounts == {}  # noqa: SLF001 - no proxy transport mounted
