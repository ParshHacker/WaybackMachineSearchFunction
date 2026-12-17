"""Tests for pastsearch.keys: tokens, per-caller limits, the daily IP pseudonym and usage counts."""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import re
import sqlite3
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from pastsearch import keys as keys_module
from pastsearch.keys import KeyStore, TokenInfo
from tests.helpers import DAY, T0, FakeClock

# T0 is 2026-03-01 12:00:00 UTC, so the next UTC midnight is 12 hours away.
TO_MIDNIGHT = 43200

OPERATOR_TOKEN = "operator-token-for-tests-0123456789abcdef"
ROUTE = "/v1/search_past"

PLANS = {
    "anonymous": {"per_minute": 3, "per_day": 5},
    "free": {"per_minute": 2, "per_day": 4},
    "research": {"per_minute": 0, "per_day": 0},
    "daily": {"per_minute": 0, "per_day": 3},
    "operator": {"per_minute": 0, "per_day": 0},
}


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "keys.db"


@pytest.fixture
def ks(db_path: Path, clock: FakeClock) -> Iterator[KeyStore]:
    store = KeyStore(db_path, PLANS, clock=clock, operator_token=OPERATOR_TOKEN)
    yield store
    store.close()


def _file_bytes(db_path: Path) -> bytes:
    """Every byte SQLite keeps for ``db_path``: the database, its WAL and shared-memory files."""
    return b"".join(p.read_bytes() for p in sorted(db_path.parent.glob(db_path.name + "*")))


def _at(clock: FakeClock, when: float) -> None:
    clock.now = float(when)


# ------------------------------------------------------------------ tokens


def test_a_new_token_is_long_random_and_url_safe(ks: KeyStore) -> None:
    first = ks.create_token("example lab")
    second = ks.create_token("example lab")
    assert first != second
    for token in (first, second):
        assert len(token) >= 43  # secrets.token_urlsafe(32)
        assert re.fullmatch(r"[A-Za-z0-9_-]+", token)


def test_a_token_is_stored_only_as_its_sha256(ks: KeyStore, db_path: Path) -> None:
    token = ks.create_token("example lab", "free")
    digest = hashlib.sha256(token.encode()).hexdigest()
    for data in (_file_bytes(db_path), None):
        if data is None:
            ks.close()
            data = _file_bytes(db_path)
        assert token.encode() not in data
        assert token[:16].encode() not in data
        assert digest.encode() in data  # the scan does see what is stored


def test_authenticate_returns_the_token_info(ks: KeyStore) -> None:
    token = ks.create_token("  example lab  ", "research")
    info = ks.authenticate(token)
    assert info == TokenInfo(
        id=info.id if info else -1,
        label="example lab",
        plan="research",
        created_at="2026-03-01T12:00:00Z",
        revoked=False,
    )
    assert info is not None and info.id >= 1
    assert ks.authenticate(f" {token}\n") == info


@pytest.mark.parametrize("token", ["", "   ", "not-a-token", "x" * 5000, "été"])
def test_an_unknown_token_gives_none(ks: KeyStore, token: str) -> None:
    ks.create_token("example lab")
    assert ks.authenticate(token) is None


@pytest.mark.parametrize("token", [None, 42, b"bytes"])
def test_authenticate_refuses_a_non_string(ks: KeyStore, token: object) -> None:
    with pytest.raises(ValueError):
        ks.authenticate(token)  # type: ignore[arg-type]


def test_a_revoked_token_is_refused(ks: KeyStore) -> None:
    token = ks.create_token("example lab")
    info = ks.authenticate(token)
    assert info is not None
    assert ks.revoke(info.id) is True
    assert ks.authenticate(token) is None
    assert ks.revoke(info.id) is False  # already revoked
    assert ks.revoke(info.id + 100) is False  # unknown
    assert ks.revoke(0) is False  # the operator token lives in the environment
    assert [t.revoked for t in ks.list_tokens()] == [True]


@pytest.mark.parametrize("token_id", ["1", 1.0, True, None])
def test_revoke_refuses_a_non_integer(ks: KeyStore, token_id: object) -> None:
    with pytest.raises(ValueError):
        ks.revoke(token_id)  # type: ignore[arg-type]


def test_list_tokens_never_shows_a_token_or_its_hash(ks: KeyStore) -> None:
    tokens = [ks.create_token(f"example lab {n}", plan) for n, plan in enumerate(["free", "daily"])]
    listed = ks.list_tokens()
    assert [(t.label, t.plan, t.revoked) for t in listed] == [
        ("example lab 0", "free", False),
        ("example lab 1", "daily", False),
    ]
    assert listed[0].id < listed[1].id
    text = repr(listed) + repr([dataclasses.asdict(t) for t in listed])
    for token in tokens:
        assert token not in text
        assert hashlib.sha256(token.encode()).hexdigest() not in text


@pytest.mark.parametrize("plan", ["anonymous", "operator", "gold", "", None])
def test_create_token_refuses_a_reserved_or_unknown_plan(ks: KeyStore, plan: object) -> None:
    with pytest.raises(ValueError):
        ks.create_token("example lab", plan)  # type: ignore[arg-type]


@pytest.mark.parametrize("label", ["", "   ", "two\nlines", "tab\there", "x" * 201, None, 7])
def test_create_token_refuses_a_bad_label(ks: KeyStore, label: object) -> None:
    with pytest.raises(ValueError):
        ks.create_token(label)  # type: ignore[arg-type]


def test_tokens_survive_reopening_the_file(db_path: Path, clock: FakeClock) -> None:
    with KeyStore(db_path, PLANS, clock=clock) as first:
        token = first.create_token("example lab", "daily")
    with KeyStore(db_path, PLANS, clock=clock) as second:
        info = second.authenticate(token)
        assert info is not None and info.plan == "daily"


# --------------------------------------------------------- operator token


def test_the_operator_token_authenticates_as_plan_operator_with_id_0(ks: KeyStore) -> None:
    assert ks.authenticate(OPERATOR_TOKEN) == TokenInfo(
        id=0, label="operator", plan="operator", created_at=None, revoked=False
    )
    assert ks.authenticate(OPERATOR_TOKEN[:-1] + "X") is None
    assert ks.authenticate(OPERATOR_TOKEN + "X") is None


def test_the_operator_token_is_compared_in_constant_time(
    ks: KeyStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[object, object]] = []
    real = hmac.compare_digest

    def spy(a: bytes, b: bytes) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(keys_module.hmac, "compare_digest", spy)
    operator_digest = hashlib.sha256(OPERATOR_TOKEN.encode()).digest()

    assert ks.authenticate(OPERATOR_TOKEN) is not None
    assert (hashlib.sha256(OPERATOR_TOKEN.encode()).digest(), operator_digest) in calls

    calls.clear()
    wrong = OPERATOR_TOKEN[:-1] + "X"  # same length, one character off
    assert ks.authenticate(wrong) is None
    assert (hashlib.sha256(wrong.encode()).digest(), operator_digest) in calls


def test_without_an_operator_token_no_token_is_the_operator(
    db_path: Path, clock: FakeClock
) -> None:
    for unset in (None, "", "   "):
        with KeyStore(db_path, PLANS, clock=clock, operator_token=unset) as store:
            assert store.authenticate(OPERATOR_TOKEN) is None
            assert store.authenticate("") is None


@pytest.mark.parametrize("token", ["short", "x" * 31, 12345])
def test_a_weak_or_wrong_operator_token_is_refused(
    db_path: Path, clock: FakeClock, token: object
) -> None:
    with pytest.raises(ValueError):
        KeyStore(db_path, PLANS, clock=clock, operator_token=token)  # type: ignore[arg-type]


def test_tokens_configured(db_path: Path, clock: FakeClock) -> None:
    with KeyStore(db_path, PLANS, clock=clock) as store:
        assert store.tokens_configured() is False
        info = store.authenticate(store.create_token("example lab"))
        assert store.tokens_configured() is True
        assert info is not None
        store.revoke(info.id)
        assert store.tokens_configured() is False
    with KeyStore(db_path, PLANS, clock=clock, operator_token=OPERATOR_TOKEN) as store:
        assert store.tokens_configured() is True


# ------------------------------------------------------------------ limits


def test_per_minute_and_per_day_limits_with_retry_after(ks: KeyStore, clock: FakeClock) -> None:
    info = ks.authenticate(ks.create_token("example lab", "free"))  # 2 a minute, 4 a day
    ip = "192.0.2.10"
    assert ks.check_limits(info, ip, ROUTE) == (True, 0)  # T0
    _at(clock, T0 + 10)
    assert ks.check_limits(info, ip, ROUTE) == (True, 0)
    _at(clock, T0 + 20)
    assert ks.check_limits(info, ip, ROUTE) == (False, 40)  # the T0 call leaves at T0+60
    _at(clock, T0 + 59)
    assert ks.check_limits(info, ip, ROUTE) == (False, 1)
    _at(clock, T0 + 60)  # exactly when retry-after said; refused calls did not count
    assert ks.check_limits(info, ip, ROUTE) == (True, 0)
    _at(clock, T0 + 61)
    assert ks.check_limits(info, ip, ROUTE) == (False, 9)  # T0+10 leaves at T0+70
    _at(clock, T0 + 70)
    assert ks.check_limits(info, ip, ROUTE) == (True, 0)  # the 4th call today
    _at(clock, T0 + 200)
    assert ks.check_limits(info, ip, ROUTE) == (False, TO_MIDNIGHT - 200)
    _at(clock, T0 + TO_MIDNIGHT - 1)
    assert ks.check_limits(info, ip, ROUTE) == (False, 1)
    _at(clock, T0 + TO_MIDNIGHT)  # a new UTC day
    assert ks.check_limits(info, ip, ROUTE) == (True, 0)


def test_retry_after_is_rounded_up_to_whole_seconds(ks: KeyStore, clock: FakeClock) -> None:
    info = ks.authenticate(ks.create_token("example lab", "free"))
    ks.check_limits(info, None, ROUTE)
    ks.check_limits(info, None, ROUTE)
    _at(clock, T0 + 20.5)
    assert ks.check_limits(info, None, ROUTE) == (False, 40)  # 39.5 s
    _at(clock, T0 + 59.999)
    assert ks.check_limits(info, None, ROUTE) == (False, 1)


def test_when_both_limits_are_spent_retry_after_is_the_longer_wait(
    ks: KeyStore, clock: FakeClock
) -> None:
    info = ks.authenticate(ks.create_token("example lab", "free"))
    for when in (T0, T0 + 1, T0 + 60, T0 + 61):
        _at(clock, when)
        assert ks.check_limits(info, None, ROUTE) == (True, 0)
    _at(clock, T0 + 62)  # the minute is full (wait 58 s) and so is the day
    assert ks.check_limits(info, None, ROUTE) == (False, TO_MIDNIGHT - 62)


def test_a_day_only_limit(ks: KeyStore, clock: FakeClock) -> None:
    info = ks.authenticate(ks.create_token("example lab", "daily"))  # 0 a minute, 3 a day
    assert [ks.check_limits(info, None, ROUTE)[0] for _ in range(4)] == [True, True, True, False]
    assert ks.check_limits(info, None, ROUTE) == (False, TO_MIDNIGHT)


@pytest.mark.parametrize("plan", ["research", "operator"])
def test_an_unlimited_plan_is_never_refused(ks: KeyStore, plan: str) -> None:
    token = OPERATOR_TOKEN if plan == "operator" else ks.create_token("example lab", plan)
    info = ks.authenticate(token)
    assert info is not None and info.plan == plan
    assert all(ks.check_limits(info, "192.0.2.10", ROUTE) == (True, 0) for _ in range(500))


def test_limits_are_per_token(ks: KeyStore) -> None:
    one = ks.authenticate(ks.create_token("example lab", "free"))
    two = ks.authenticate(ks.create_token("example lab", "free"))
    assert [ks.check_limits(one, None, ROUTE)[0] for _ in range(3)] == [True, True, False]
    assert ks.check_limits(two, None, ROUTE) == (True, 0)
    # A token caller and an anonymous caller at the same address do not share either.
    assert ks.check_limits(None, "192.0.2.10", ROUTE) == (True, 0)


def test_anonymous_callers_in_one_ipv4_slash_24_share_a_bucket(ks: KeyStore) -> None:
    # The anonymous plan allows 3 a minute.
    assert ks.check_limits(None, "192.0.2.10", ROUTE) == (True, 0)
    assert ks.check_limits(None, "192.0.2.10", ROUTE) == (True, 0)
    assert ks.check_limits(None, "192.0.2.200", ROUTE) == (True, 0)
    assert ks.check_limits(None, "192.0.2.10", ROUTE)[0] is False
    assert ks.check_limits(None, "192.0.2.99", ROUTE)[0] is False
    assert ks.check_limits(None, "::ffff:192.0.2.77", ROUTE)[0] is False  # mapped IPv4
    assert ks.check_limits(None, "192.0.3.10", ROUTE) == (True, 0)  # the next /24
    assert ks.check_limits(None, "198.51.100.1", ROUTE) == (True, 0)


def test_anonymous_callers_in_one_ipv6_slash_48_share_a_bucket(ks: KeyStore) -> None:
    for ip in ("2001:db8:1:1::1", "2001:db8:1:ffff::2", "2001:db8:1::"):
        assert ks.check_limits(None, ip, ROUTE) == (True, 0)
    assert ks.check_limits(None, "2001:db8:1:abcd::9", ROUTE)[0] is False
    assert ks.check_limits(None, "2001:db8:2::1", ROUTE) == (True, 0)  # the next /48


def test_callers_without_a_readable_address_share_one_bucket(ks: KeyStore) -> None:
    for ip in (None, "testclient", ""):
        assert ks.check_limits(None, ip, ROUTE) == (True, 0)
    assert ks.check_limits(None, "unix-socket", ROUTE)[0] is False
    assert ks.check_limits(None, "192.0.2.10", ROUTE) == (True, 0)


def test_the_anonymous_pseudonym_follows_the_prefix(ks: KeyStore) -> None:
    same = ks.anonymous_id("192.0.2.10")
    assert re.fullmatch(r"[0-9a-f]{64}", same)
    assert ks.anonymous_id("192.0.2.250") == same
    assert ks.anonymous_id("::ffff:192.0.2.1") == same
    assert ks.anonymous_id("192.0.3.10") != same
    assert ks.anonymous_id("2001:db8:1:1::1") == ks.anonymous_id("2001:db8:1:2::1")
    assert ks.anonymous_id("2001:db8:1:1::1") != ks.anonymous_id("2001:db8:2:1::1")
    assert ks.anonymous_id(None) == ks.anonymous_id("testclient") != same


def test_the_ip_hmac_key_rotates_at_the_utc_day(ks: KeyStore, clock: FakeClock) -> None:
    morning = ks.anonymous_id("192.0.2.10")
    _at(clock, T0 + TO_MIDNIGHT - 1)  # 23:59:59 the same UTC day
    assert ks.anonymous_id("192.0.2.10") == morning
    _at(clock, T0 + TO_MIDNIGHT)  # 00:00:00 the next day
    next_day = ks.anonymous_id("192.0.2.10")
    assert next_day != morning
    _at(clock, T0 + TO_MIDNIGHT + 3600)
    assert ks.anonymous_id("192.0.2.10") == next_day


def test_two_stores_never_share_the_ip_key(db_path: Path, clock: FakeClock) -> None:
    with KeyStore(db_path, PLANS, clock=clock) as one, KeyStore(db_path, PLANS, clock=clock) as two:
        assert one.anonymous_id("192.0.2.10") != two.anonymous_id("192.0.2.10")


def test_the_ip_key_and_addresses_never_reach_the_disk(
    ks: KeyStore, clock: FakeClock, db_path: Path
) -> None:
    token = ks.create_token("example lab")
    info = ks.authenticate(token)
    addresses = ["192.0.2.10", "2001:db8:1:1::1"]
    secrets_seen: list[bytes] = []
    keys_seen: list[bytes] = []
    for _ in range(2):
        for ip in addresses:
            ks.check_limits(None, ip, ROUTE)
            ks.check_limits(info, ip, ROUTE)
            ks.meter(None, ROUTE, results=1)
            ks.meter(info, ROUTE, results=1)
            pseudonym = ks.anonymous_id(ip)
            secrets_seen += [pseudonym.encode(), bytes.fromhex(pseudonym)]
        key = ks._ip_key  # the in-memory key of this UTC day (a private attribute)
        keys_seen.append(key)
        secrets_seen += [key, key.hex().encode()]
        clock.advance(DAY)
    assert len(keys_seen[0]) >= 32
    assert keys_seen[0] != keys_seen[1]  # it rotated
    for data in (_file_bytes(db_path), None):
        if data is None:
            ks.close()
            data = _file_bytes(db_path)
        for secret in secrets_seen:
            assert secret not in data
        for ip in addresses + ["192.0.2", "2001:db8:1"]:
            assert ip.encode() not in data


def test_no_column_is_named_for_query_text_or_addresses(ks: KeyStore, db_path: Path) -> None:
    ks.meter(None, ROUTE, results=1)
    ks.create_token("example lab")
    forbidden = re.compile(r"query|question|search|ask|text|addr|prefix|client|host|url|agent")
    conn = sqlite3.connect(db_path)
    try:
        tables = [
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        assert {"tokens", "usage"} <= set(tables)
        names = list(tables)
        for table in tables:
            names += [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
    finally:
        conn.close()
    for name in names:
        lowered = name.lower()
        words = re.split(r"[^a-z0-9]+", lowered)
        assert "ip" not in words, name
        assert "q" not in words, name
        assert not forbidden.search(lowered), name


def test_refused_calls_do_not_extend_the_wait(ks: KeyStore, clock: FakeClock) -> None:
    info = ks.authenticate(ks.create_token("example lab", "free"))
    ks.check_limits(info, None, ROUTE)
    ks.check_limits(info, None, ROUTE)
    for second in range(1, 60):
        _at(clock, T0 + second)
        assert ks.check_limits(info, None, ROUTE) == (False, 60 - second)
    _at(clock, T0 + 60)
    assert ks.check_limits(info, None, ROUTE) == (True, 0)


def test_a_clock_that_steps_back_never_locks_a_caller_out(ks: KeyStore, clock: FakeClock) -> None:
    info = ks.authenticate(ks.create_token("example lab", "free"))
    _at(clock, T0 + 3000)
    ks.check_limits(info, None, ROUTE)
    ks.check_limits(info, None, ROUTE)
    # 50 minutes earlier: the two calls move back with the step (Fable review
    # gates-17), so they still count, but the wait is a minute, not 50.
    _at(clock, T0)
    assert ks.check_limits(info, None, ROUTE) == (False, 60)
    _at(clock, T0 + 60)
    allowed, wait = ks.check_limits(info, None, ROUTE)
    assert allowed is True and wait == 0


def test_the_anonymous_table_is_bounded(db_path: Path, clock: FakeClock) -> None:
    plans = dict(PLANS, anonymous={"per_minute": 1, "per_day": 0})
    with KeyStore(db_path, plans, clock=clock, max_anonymous_callers=2) as store:
        assert store.check_limits(None, "192.0.2.1", ROUTE)[0] is True
        assert store.check_limits(None, "192.0.2.1", ROUTE)[0] is False  # counted
        assert store.check_limits(None, "198.51.100.1", ROUTE)[0] is True
        assert store.check_limits(None, "203.0.113.1", ROUTE)[0] is True  # evicts the oldest
        assert store.check_limits(None, "192.0.2.1", ROUTE)[0] is True  # forgotten


def test_check_limits_is_thread_safe(db_path: Path) -> None:
    clock = FakeClock(frozen=True)
    plans = dict(PLANS, daily={"per_minute": 1000, "per_day": 1000})
    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # switch threads as often as possible to expose a race
    try:
        with KeyStore(db_path, plans, clock=clock) as store:
            info = store.authenticate(store.create_token("example lab", "daily"))
            barrier = threading.Barrier(8)
            allowed: list[bool] = []
            lock = threading.Lock()

            def hammer() -> None:
                barrier.wait()
                for _ in range(250):
                    ok, _wait = store.check_limits(info, None, ROUTE)
                    with lock:
                        allowed.append(ok)

            threads = [threading.Thread(target=hammer) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
    finally:
        sys.setswitchinterval(old_interval)
    assert allowed.count(True) == 1000
    assert len(allowed) == 2000


def test_yesterdays_anonymous_windows_are_dropped_at_the_rotation(
    ks: KeyStore, clock: FakeClock
) -> None:
    for n in range(10):
        ks.check_limits(None, f"192.0.{n}.1", ROUTE)
    assert len(ks._anonymous_windows) == 10  # a private attribute: memory, not behaviour
    _at(clock, T0 + TO_MIDNIGHT)
    ks.check_limits(None, "192.0.2.1", ROUTE)
    assert len(ks._anonymous_windows) == 1


@pytest.mark.parametrize(
    ("info", "ip", "route"),
    [
        ("not-info", None, ROUTE),
        (None, 3232235777, ROUTE),
        (None, None, ""),
        (None, None, "/v1/search_past?q=old+phones"),
        (None, None, None),
    ],
)
def test_check_limits_refuses_bad_input(
    ks: KeyStore, info: object, ip: object, route: object
) -> None:
    with pytest.raises(ValueError):
        ks.check_limits(info, ip, route)  # type: ignore[arg-type]


def test_a_token_whose_plan_was_removed_falls_back_to_the_anonymous_limits(
    db_path: Path, clock: FakeClock
) -> None:
    with KeyStore(db_path, PLANS, clock=clock) as first:
        token = first.create_token("example lab", "research")  # unlimited
    plans = {name: limits for name, limits in PLANS.items() if name != "research"}
    with KeyStore(db_path, plans, clock=clock) as second:
        info = second.authenticate(token)
        assert info is not None and info.plan == "research"
        results = [second.check_limits(info, None, ROUTE)[0] for _ in range(4)]
        assert results == [True, True, True, False]  # anonymous: 3 a minute


# ------------------------------------------------------------------- plans


@pytest.mark.parametrize(
    "plans",
    [
        None,
        [],
        {"free": {"per_minute": 1, "per_day": 1}},
        dict(PLANS, operator=None),
        dict(PLANS, free={"per_minute": -1, "per_day": 0}),
        dict(PLANS, free={"per_minute": True, "per_day": 0}),
        dict(PLANS, free={"per_minute": 1.5, "per_day": 0}),
        dict(PLANS, free={"per_minute": 1}),
        dict(PLANS, free={"per_minute": 1, "per_day": 1, "per_hour": 1}),
        {**PLANS, 7: {"per_minute": 1, "per_day": 1}},
        {**PLANS, " ": {"per_minute": 1, "per_day": 1}},
    ],
)
def test_bad_plans_are_refused(db_path: Path, plans: object) -> None:
    with pytest.raises(ValueError):
        KeyStore(db_path, plans)  # type: ignore[arg-type]


def test_the_plans_are_copied(db_path: Path, clock: FakeClock) -> None:
    plans = {name: dict(limits) for name, limits in PLANS.items()}
    with KeyStore(db_path, plans, clock=clock) as store:
        plans["anonymous"]["per_minute"] = 0
        results = [store.check_limits(None, "192.0.2.1", ROUTE)[0] for _ in range(4)]
    assert results == [True, True, True, False]


# ------------------------------------------------------------------- usage


def test_usage_report_sums_across_days_and_routes(ks: KeyStore, clock: FakeClock) -> None:
    lab_a = ks.authenticate(ks.create_token("lab A", "free"))
    lab_b = ks.authenticate(ks.create_token("lab B", "research"))
    operator = ks.authenticate(OPERATOR_TOKEN)
    assert lab_a is not None and lab_b is not None
    # 2026-03-01
    ks.meter(lab_a, ROUTE, results=10, upstream_requests=2)
    ks.meter(lab_a, ROUTE, results=5)
    ks.meter(lab_a, "/v1/fetch", results=1)
    ks.meter(None, ROUTE, results=3)
    ks.meter(operator, ROUTE, results=7)
    # 2026-03-02
    clock.advance(DAY)
    ks.meter(lab_a, ROUTE, results=1, tokens_in=100, tokens_out=50, upstream_requests=1)
    ks.meter(lab_b, "/mcp", results=2)
    ks.meter(None, ROUTE)
    # 2026-04-01
    clock.advance(30 * DAY)
    ks.meter(lab_a, ROUTE, results=99)

    def row(token_id: int, label: str, plan: str, route: str, **counts: int) -> dict[str, object]:
        base = dict(calls=0, results=0, tokens_in=0, tokens_out=0, upstream_requests=0)
        return dict(token_id=token_id, label=label, plan=plan, route=route, **(base | counts))

    assert ks.usage_report("2026-03") == [
        row(0, "anonymous", "anonymous", ROUTE, calls=2, results=3),
        row(0, "operator", "operator", ROUTE, calls=1, results=7),
        row(lab_a.id, "lab A", "free", "/v1/fetch", calls=1, results=1),
        row(
            lab_a.id,
            "lab A",
            "free",
            ROUTE,
            calls=3,
            results=16,
            tokens_in=100,
            tokens_out=50,
            upstream_requests=3,
        ),  # fmt: skip
        row(lab_b.id, "lab B", "research", "/mcp", calls=1, results=2),
    ]
    assert ks.usage_report("2026-04") == [
        row(lab_a.id, "lab A", "free", ROUTE, calls=1, results=99)
    ]
    assert ks.usage_report("2026-02") == []


def test_usage_survives_reopening_and_counts_revoked_tokens(
    db_path: Path, clock: FakeClock
) -> None:
    with KeyStore(db_path, PLANS, clock=clock) as first:
        info = first.authenticate(first.create_token("lab A"))
        first.meter(info, ROUTE, results=4)
        assert info is not None
        first.revoke(info.id)
    with KeyStore(db_path, PLANS, clock=clock) as second:
        second.meter(info, ROUTE, results=1)  # a request served just before the revocation
        (only,) = second.usage_report("2026-03")
    assert (only["label"], only["calls"], only["results"]) == ("lab A", 2, 5)


@pytest.mark.parametrize(
    ("info", "route", "counts"),
    [
        ("not-info", ROUTE, {}),
        (None, "", {}),
        (None, "   ", {}),
        (None, "/v1/search_past?q=old+phones", {}),
        (None, "/v1/search past", {}),
        (None, "/v1/x#frag", {}),
        (None, "/" + "x" * 300, {}),
        (None, None, {}),
        (None, ROUTE, {"results": -1}),
        (None, ROUTE, {"tokens_in": 1.5}),
        (None, ROUTE, {"tokens_out": True}),
        (None, ROUTE, {"upstream_requests": "2"}),
    ],
)
def test_meter_refuses_bad_input(
    ks: KeyStore, info: object, route: object, counts: dict[str, object]
) -> None:
    with pytest.raises(ValueError):
        ks.meter(info, route, **counts)  # type: ignore[arg-type]
    assert ks.usage_report("2026-03") == []


@pytest.mark.parametrize(
    "month", ["2026-3", "2026-13", "2026-00", "March", "202603", "", None, 202603]
)
def test_usage_report_refuses_a_bad_month(ks: KeyStore, month: object) -> None:
    with pytest.raises(ValueError):
        ks.usage_report(month)  # type: ignore[arg-type]


# ------------------------------------------------------- fixes from the M1a review


def test_the_minute_window_holds_across_the_utc_midnight(db_path: Path, clock: FakeClock) -> None:
    plans = dict(PLANS, anonymous={"per_minute": 5, "per_day": 0})
    with KeyStore(db_path, plans, clock=clock) as store:
        _at(clock, T0 + TO_MIDNIGHT - 0.5)  # half a second before a UTC midnight
        before = [store.check_limits(None, "192.0.2.10", ROUTE) for _ in range(5)]
        assert before == [(True, 0)] * 5
        _at(clock, T0 + TO_MIDNIGHT + 0.5)  # the pseudonym has changed
        after = [store.check_limits(None, "192.0.2.77", ROUTE) for _ in range(5)]
        assert after == [(False, 59)] * 5  # the same /24: the calls before midnight count
        assert store.check_limits(None, "198.51.100.1", ROUTE) == (True, 0)  # another prefix
        _at(clock, T0 + TO_MIDNIGHT + 59.5)
        assert store.check_limits(None, "192.0.2.10", ROUTE) == (True, 0)
        # A minute after the rotation yesterday's key and windows are gone from memory.
        _at(clock, T0 + TO_MIDNIGHT + 61)
        store.check_limits(None, "203.0.113.1", ROUTE)
        assert store._previous_ip_key is None and store._previous_windows == {}


def test_the_day_count_still_starts_again_at_midnight(db_path: Path, clock: FakeClock) -> None:
    plans = dict(PLANS, anonymous={"per_minute": 0, "per_day": 2})
    with KeyStore(db_path, plans, clock=clock) as store:
        _at(clock, T0 + TO_MIDNIGHT - 10)
        assert [store.check_limits(None, "192.0.2.10", ROUTE)[0] for _ in range(3)] == [
            True,
            True,
            False,
        ]
        _at(clock, T0 + TO_MIDNIGHT + 1)
        assert store.check_limits(None, "192.0.2.10", ROUTE) == (True, 0)


@pytest.mark.parametrize(
    "route",
    [
        "/v1/search_past/zzsecretquestionzz-about-my-neighbour",
        "/v1/fetch/http:%2F%2Fexample.com%2Fprivate",
        "/v1/host_as_of/example.com",
        "/v1/unknown",
        "mcp:anything",
    ],
)
def test_only_known_route_names_are_metered_or_limited(
    ks: KeyStore, db_path: Path, route: str
) -> None:
    with pytest.raises(ValueError) as caught:
        ks.meter(None, route)
    assert route not in str(caught.value)
    with pytest.raises(ValueError) as caught:
        ks.check_limits(None, None, route)
    assert route not in str(caught.value)
    assert ks.usage_report("2026-03") == []
    assert route.encode("ascii") not in _file_bytes(db_path)


def test_every_listed_route_is_accepted_and_a_server_may_pass_its_own(
    db_path: Path, clock: FakeClock
) -> None:
    with KeyStore(db_path, PLANS, clock=clock) as store:
        for route in sorted(keys_module.ROUTES):
            store.meter(None, route)
        assert len(store.usage_report("2026-03")) == len(keys_module.ROUTES)
    with KeyStore(db_path, PLANS, clock=clock, routes=["/v2/search"]) as store:
        store.meter(None, "/v2/search")
        with pytest.raises(ValueError):
            store.meter(None, ROUTE)
    for bad in ("/v1/search", [], ["/v1/x?q=1"], [None], 7):
        with pytest.raises(ValueError):
            KeyStore(db_path, PLANS, clock=clock, routes=bad)  # type: ignore[arg-type]


def test_error_messages_never_repeat_what_they_refuse(ks: KeyStore) -> None:
    secret = "zzsecretquestionzz about my neighbour"
    for route in (f"/v1/search_past?q={secret}", f"/v1/search_past#{secret}", secret):
        with pytest.raises(ValueError) as caught:
            ks.meter(None, route)
        assert "zzsecretquestionzz" not in str(caught.value)
        with pytest.raises(ValueError) as caught:
            ks.check_limits(None, None, route)
        assert "zzsecretquestionzz" not in str(caught.value)
    with pytest.raises(ValueError) as caught:
        ks.check_limits(None, ("203.0.113.77", 51234), ROUTE)  # type: ignore[arg-type]
    assert "203.0.113.77" not in str(caught.value) and "tuple" in str(caught.value)
    with pytest.raises(ValueError) as caught:
        ks.meter(OPERATOR_TOKEN, ROUTE)  # type: ignore[arg-type]  # a token where info belongs
    assert OPERATOR_TOKEN not in str(caught.value)
