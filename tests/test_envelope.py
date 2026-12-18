"""envelope.py: one response shape for every route and tool, typed errors and their HTTP statuses.

Pure functions: nothing here touches the network, the disk or a clock.
"""

from __future__ import annotations

import binascii
import datetime as datetime_module
import json
import math
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any

import pytest

import pastsearch
from pastsearch.coverage import Coverage
from pastsearch.envelope import (
    API_VERSION,
    ERROR_KINDS,
    HTTP_STATUS,
    MAX_MESSAGE_CHARS,
    UNREADABLE_CONTEXT,
    BadRequest,
    as_bad_request,
    error,
    error_kind_of,
    from_exception,
    http_status,
    jsonable,
    ok,
    retry_after_seconds,
)
from pastsearch.net import (
    ArchiveBusy,
    BudgetExhausted,
    CapExceeded,
    Excluded,
    NetError,
    NotArchived,
    Offline,
    PastsearchError,
    RateLimited,
)
from tests.helpers import FakeClock

KEYS = ["ok", "data", "error", "coverage", "warnings", "request", "api", "version"]

# The table the assignment fixes, in the order of the shared vocabulary.
EXPECTED_STATUS = {
    "bad_request": 400,
    "not_found": 404,
    "unauthorized": 401,
    "forbidden_mode": 403,
    "rate_limited": 429,
    "upstream_rate_limited": 429,
    "offline": 503,
    "cap_exceeded": 429,
    "budget_exhausted": 429,
    "archive_busy": 503,
    "timeout": 504,
    "excluded": 451,
    "internal": 500,
}

SECRET = "s3cr3t-detail"


def roundtrip(envelope: dict[str, Any]) -> str:
    """Strict JSON text of the envelope; it must read back as the same value."""
    text = json.dumps(envelope, allow_nan=False)
    assert json.loads(text) == envelope
    return text


def a_coverage() -> Coverage:
    cov = Coverage(clock=FakeClock())
    cov.lane("local").searched(2, ms=12, window=("2008", "2010"))
    cov.lane("wayback").skipped("skipped_offline", "nothing was sent")
    return cov


# ------------------------------------------------------------------ vocabulary


def test_api_version_and_error_kinds_are_the_shared_vocabulary() -> None:
    assert API_VERSION == "v1"
    assert ERROR_KINDS == (
        "bad_request",
        "not_found",
        "unauthorized",
        "forbidden_mode",
        "rate_limited",
        "upstream_rate_limited",
        "offline",
        "cap_exceeded",
        "budget_exhausted",
        "archive_busy",
        "timeout",
        "excluded",
        "internal",
    )


# -------------------------------------------------------------------------- ok


def test_ok_envelope_has_every_key_in_a_fixed_order() -> None:
    env = ok(
        {"hits": [{"url": "http://example.com/", "ts": "20090101000000"}]},
        warnings=["the arquivo lane was slow"],
        request={"q": "netbook", "from": "2008", "to": "2010"},
    )
    assert list(env) == KEYS
    assert env["ok"] is True
    assert env["data"] == {"hits": [{"url": "http://example.com/", "ts": "20090101000000"}]}
    assert env["error"] is None
    assert env["coverage"] is None
    assert env["warnings"] == ["the arquivo lane was slow"]
    assert env["request"] == {"q": "netbook", "from": "2008", "to": "2010"}
    assert env["api"] == "v1"
    assert env["version"] == pastsearch.__version__
    roundtrip(env)


def test_ok_defaults() -> None:
    env = ok(None)
    assert env == {
        "ok": True,
        "data": None,
        "error": None,
        "coverage": None,
        "warnings": [],
        "request": None,
        "api": "v1",
        "version": pastsearch.__version__,
    }


def test_ok_takes_a_coverage_record_or_its_dict() -> None:
    cov = a_coverage()
    assert ok([], coverage=cov)["coverage"] == cov.to_dict()
    assert ok([], coverage=cov.to_dict())["coverage"] == cov.to_dict()
    roundtrip(ok([], coverage=cov))


def test_ok_copies_its_input_into_plain_json() -> None:
    hit = {"url": "http://example.org/", "years": (2008, 2009)}
    env = ok({"hits": [hit]}, warnings=("one", "two"), request={"lanes": ("local", "arquivo")})
    assert env["data"] == {"hits": [{"url": "http://example.org/", "years": [2008, 2009]}]}
    assert env["warnings"] == ["one", "two"]
    assert env["request"] == {"lanes": ["local", "arquivo"]}
    hit["url"] = "http://changed.example.org/"
    assert env["data"]["hits"][0]["url"] == "http://example.org/"


@pytest.mark.parametrize(
    "data",
    [
        {1, 2},
        datetime(2009, 1, 1, tzinfo=UTC),
        math.nan,
        {"score": math.inf},
        {1: "a key that is not a string"},
        b"bytes",
        object(),
    ],
    ids=["set", "datetime", "nan", "inf", "int-key", "bytes", "object"],
)
def test_ok_refuses_data_json_cannot_write(data: object) -> None:
    with pytest.raises(ValueError):
        ok(data)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"warnings": "one warning as a bare string"},
        {"warnings": ["fine", 3]},
        {"warnings": None},
        {"request": ["q", "netbook"]},
        {"request": "q=netbook"},
        {"coverage": "searched everything"},
        {"coverage": 42},
    ],
)
def test_ok_refuses_bad_warnings_request_or_coverage(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        ok({}, **kwargs)


# ----------------------------------------------------------------------- error


def test_error_envelope_has_the_same_keys() -> None:
    env = error("not_found", "no capture of http://example.com/ in the store")
    assert list(env) == KEYS
    assert env["ok"] is False
    assert env["data"] is None
    assert env["error"] == {
        "kind": "not_found",
        "message": "no capture of http://example.com/ in the store",
        "retry_after_s": None,
    }
    assert list(env["error"]) == ["kind", "message", "retry_after_s"]
    assert env["warnings"] == []
    assert env["api"] == "v1"
    assert env["version"] == pastsearch.__version__
    roundtrip(env)


def test_error_carries_coverage_and_request() -> None:
    cov = a_coverage()
    env = error("offline", "nothing was sent", coverage=cov, request={"q": "netbook"})
    assert env["coverage"] == cov.to_dict()
    assert env["request"] == {"q": "netbook"}


@pytest.mark.parametrize("kind", ERROR_KINDS)
def test_error_accepts_every_shared_kind(kind: str) -> None:
    assert error(kind, "message")["error"]["kind"] == kind


@pytest.mark.parametrize(
    "kind", ["", "Bad_Request", "rate-limited", "teapot", "ok", None, 404, ["internal"]]
)
def test_error_refuses_a_kind_outside_the_vocabulary(kind: object) -> None:
    with pytest.raises(ValueError):
        error(kind, "message")  # type: ignore[arg-type]


@pytest.mark.parametrize("message", ["", "   ", None, 5])
def test_error_refuses_an_empty_or_missing_message(message: object) -> None:
    with pytest.raises(ValueError):
        error("internal", message)  # type: ignore[arg-type]


def test_error_message_is_one_bounded_line() -> None:
    assert error("bad_request", "line one\nline two\r\n\tthree")["error"]["message"] == (
        "line one line two three"
    )
    long = error("bad_request", "x" * 5000)["error"]["message"]
    assert len(long) <= MAX_MESSAGE_CHARS
    assert long.endswith("...")


@pytest.mark.parametrize(("given", "expected"), [(59.2, 60), (30, 30), (0, 0), (0.01, 1)])
def test_retry_after_is_whole_seconds_rounded_up(given: float, expected: int) -> None:
    env = error("upstream_rate_limited", "wait", retry_after_s=given)
    assert env["error"]["retry_after_s"] == expected
    assert type(env["error"]["retry_after_s"]) is int
    assert retry_after_seconds(given) == expected


@pytest.mark.parametrize("given", [-1, math.nan, math.inf, True, "60"])
def test_retry_after_refuses_bad_values(given: object) -> None:
    with pytest.raises(ValueError):
        error("upstream_rate_limited", "wait", retry_after_s=given)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        retry_after_seconds(given)  # type: ignore[arg-type]


def test_retry_after_seconds_of_none_is_none() -> None:
    assert retry_after_seconds(None) is None


# ----------------------------------------------------------------- http_status


def test_http_status_table_is_the_fixed_one_in_vocabulary_order() -> None:
    assert dict(HTTP_STATUS) == EXPECTED_STATUS
    assert [HTTP_STATUS[kind] for kind in ERROR_KINDS] == [
        400, 404, 401, 403, 429, 429, 503, 429, 429, 503, 504, 451, 500,
    ]  # fmt: skip


@pytest.mark.parametrize("kind", ERROR_KINDS)
def test_http_status_of_each_error_kind(kind: str) -> None:
    assert http_status(error(kind, "message")) == EXPECTED_STATUS[kind]


def test_http_status_of_ok_is_200() -> None:
    assert http_status(ok({"hits": []})) == 200
    assert http_status(ok(None, coverage=a_coverage())) == 200


def test_http_status_table_is_read_only() -> None:
    with pytest.raises(TypeError):
        HTTP_STATUS["internal"] = 200  # type: ignore[index]


@pytest.mark.parametrize(
    "envelope",
    [
        None,
        {},
        {"ok": "yes"},
        {"ok": False},
        {"ok": False, "error": None},
        {"ok": False, "error": {"kind": "teapot"}},
        {"ok": False, "error": {"kind": ["internal"]}},
        "ok",
    ],
)
def test_http_status_refuses_what_is_not_an_envelope(envelope: object) -> None:
    with pytest.raises(ValueError):
        http_status(envelope)  # type: ignore[arg-type]


# -------------------------------------------------------------- from_exception


@pytest.mark.parametrize(
    ("exc", "kind", "retry"),
    [
        (Offline("uplink offline after repeated network failures"), "offline", None),
        (
            RateLimited("archive.org answered HTTP 429", retry_after=59.2, host="archive.org"),
            "upstream_rate_limited",
            60,
        ),
        (CapExceeded("per-answer cap of 6 reached", cap=6, used=6), "cap_exceeded", None),
        (ArchiveBusy("another pastsearch process holds the lock"), "archive_busy", None),
        (NetError("GET timed out", url="https://example.net/", timed_out=True), "timeout", None),
        (BadRequest("date_from must be a date, got 'soon'"), "bad_request", None),
        (ValueError("date_from must be a date, got 'soon'"), "internal", None),
        (NetError("GET failed (ConnectError)", url="https://example.net/"), "internal", None),
        (NetError("body too big", url="https://example.net/", too_large=True), "internal", None),
        (PastsearchError("something on purpose"), "internal", None),
        (RuntimeError("boom"), "internal", None),
        (KeyError("key"), "internal", None),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, BaseException) else str(value),
)
def test_from_exception_maps_each_exception(
    exc: BaseException, kind: str, retry: int | None
) -> None:
    env = from_exception(exc)
    assert env["ok"] is False
    assert env["error"]["kind"] == kind
    assert env["error"]["retry_after_s"] == retry
    assert env["error"]["message"]
    assert error_kind_of(exc) == kind
    assert http_status(env) == EXPECTED_STATUS[kind]
    roundtrip(env)


def test_a_bad_request_keeps_its_text_on_one_line() -> None:
    env = from_exception(BadRequest("date_from must be a date,\ngot 'soon'"))
    assert env["error"]["message"] == "date_from must be a date, got 'soon'"
    assert http_status(env) == 400


def test_a_bad_request_with_no_text_still_has_a_message() -> None:
    assert from_exception(BadRequest())["error"]["message"] == "The request was not valid."
    assert from_exception(ValueError())["error"]["message"] == "Internal error."


# Review finding truth-11: the text of a ValueError is shown only for a class that opts in.


def test_a_library_value_error_never_shows_its_text() -> None:
    try:
        PurePosixPath("/srv/operator-data/warc/2026/a.warc.gz").relative_to("/srv/other")
    except ValueError as exc:
        caught = exc
    envelope = from_exception(caught)
    assert envelope["error"]["kind"] == "internal"
    assert "/srv/operator-data" not in json.dumps(envelope)
    try:
        int("secret-token-abc123")
    except ValueError as exc:
        caught = exc
    assert "secret-token-abc123" not in json.dumps(from_exception(caught))
    assert http_status(from_exception(caught)) == 500


def test_value_error_subclasses_without_a_kind_are_internal() -> None:
    for exc in (binascii.Error("Incorrect padding " + SECRET), UnicodeError(SECRET)):
        env = from_exception(exc)
        assert env["error"]["kind"] == "internal" and SECRET not in roundtrip(env)


def test_as_bad_request_converts_only_a_plain_value_error() -> None:
    plain = as_bad_request(ValueError("limit must be from 1 to 100"))
    assert isinstance(plain, BadRequest) and isinstance(plain, ValueError)
    assert from_exception(plain)["error"] == {
        "kind": "bad_request",
        "message": "limit must be from 1 to 100",
        "retry_after_s": None,
    }
    for other in (
        UnicodeError("x"),
        json.JSONDecodeError("Expecting value", "{", 0),
        binascii.Error("x"),
        RuntimeError("x"),
        Offline("x"),
        BadRequest("already one"),
    ):
        assert as_bad_request(other) is other


# Review finding truth-12: the error path itself must not fail.


def test_from_exception_itself_never_raises() -> None:
    class Odd(Exception):
        error_kind = "bad_request"

        def __str__(self) -> str:
            raise RuntimeError("no text")

    envelope = from_exception(ValueError("x"), request={"when": datetime_module.date(2009, 1, 1)})
    assert envelope["ok"] is False
    assert envelope["request"] is None and envelope["coverage"] is None
    assert envelope["warnings"] == [UNREADABLE_CONTEXT]
    roundtrip(envelope)
    capped = from_exception(CapExceeded("cap", cap=None))  # type: ignore[arg-type]
    assert capped["ok"] is False
    assert capped["error"]["message"] == "This answer may make no archive requests."
    odd = from_exception(Odd())
    assert odd["ok"] is False
    assert odd["error"] == {
        "kind": "bad_request",
        "message": "The request was not valid.",
        "retry_after_s": None,
    }


def test_an_unreadable_coverage_is_left_out_of_the_error_envelope() -> None:
    envelope = from_exception(RuntimeError("x"), coverage=object(), request={"q": "zebra"})
    assert envelope["coverage"] is None and envelope["request"] is None
    assert envelope["warnings"] == [UNREADABLE_CONTEXT]
    plain = from_exception(RuntimeError("x"), coverage={"lanes": []}, request={"q": "zebra"})
    assert plain["warnings"] == [] and plain["request"] == {"q": "zebra"}


def test_rate_limited_names_the_host_and_the_wait() -> None:
    env = from_exception(RateLimited(SECRET, retry_after=12.0, host="archive.org"))
    message = env["error"]["message"]
    assert "archive.org" in message
    assert "12" in message
    assert SECRET not in message


def test_cap_exceeded_names_the_cap() -> None:
    message = from_exception(CapExceeded(SECRET, cap=6, used=6))["error"]["message"]
    assert "6" in message
    assert SECRET not in message


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError(f"failed while reading /srv/{SECRET}/pastsearch.db"),
        KeyError(SECRET),
        TypeError(f"unsupported operand {SECRET}"),
        OSError(2, "No such file or directory", f"/archive/{SECRET}"),
        PastsearchError(f"on purpose but not for callers: {SECRET}"),
        NetError(f"GET https://{SECRET}.example.net/ failed", url=f"https://{SECRET}.example.net/"),
        NetError(f"GET https://{SECRET}.example.net/ timed out", timed_out=True),
        NetError(f"GET https://example.net/?q={SECRET}: too big", too_large=True),
        Offline(f"uplink offline; probing {SECRET}"),
        ArchiveBusy(f"another pastsearch process holds /srv/{SECRET}/archive.lock"),
        CapExceeded(SECRET, cap=6, used=6),
        RateLimited(SECRET, retry_after=30.0, host="archive.org"),
        json.JSONDecodeError(f"Expecting value near {SECRET}", "{", 0),
        UnicodeDecodeError("utf-8", SECRET.encode(), 0, 1, f"invalid start byte {SECRET}"),
    ],
    ids=lambda exc: type(exc).__name__,
)
def test_an_error_envelope_never_leaks_the_text_of_an_unexpected_exception(
    exc: BaseException,
) -> None:
    env = from_exception(exc)
    assert SECRET not in roundtrip(env)


@pytest.mark.parametrize(
    "exc",
    [
        json.JSONDecodeError("Expecting value", "{", 0),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
    ],
    ids=lambda exc: type(exc).__name__,
)
def test_parse_failures_of_upstream_data_are_internal_not_bad_requests(exc: ValueError) -> None:
    # Both are ValueErrors, but they come from reading data, not from the caller's arguments.
    assert from_exception(exc)["error"]["kind"] == "internal"
    assert from_exception(as_bad_request(exc))["error"]["kind"] == "internal"


class _BudgetExhausted(PastsearchError):
    error_kind = "budget_exhausted"


class _Throttled(PastsearchError):
    error_kind = "rate_limited"

    def __init__(self, message: str, retry_after_s: float) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class _Bogus(Exception):
    error_kind = "teapot"


def test_an_exception_class_may_declare_its_error_kind() -> None:
    env = from_exception(_BudgetExhausted("the daily budget of 1000 archive requests is spent"))
    assert env["error"] == {
        "kind": "budget_exhausted",
        "message": "the daily budget of 1000 archive requests is spent",
        "retry_after_s": None,
    }
    assert http_status(env) == 429
    throttled = from_exception(_Throttled("slow down", 2.5))
    assert throttled["error"]["kind"] == "rate_limited"
    assert throttled["error"]["retry_after_s"] == 3


def test_a_declared_kind_outside_the_vocabulary_is_internal() -> None:
    env = from_exception(_Bogus(SECRET))
    assert env["error"]["kind"] == "internal"
    assert SECRET not in roundtrip(env)


def test_only_the_class_can_declare_a_kind_not_an_instance() -> None:
    exc = RuntimeError(SECRET)
    exc.error_kind = "bad_request"  # type: ignore[attr-defined]
    env = from_exception(exc)
    assert env["error"]["kind"] == "internal"
    assert SECRET not in roundtrip(env)


def test_a_declared_kind_with_an_unusable_retry_after_still_maps() -> None:
    env = from_exception(_Throttled("slow down", math.nan))
    assert env["error"]["kind"] == "rate_limited"
    assert env["error"]["retry_after_s"] is None


@pytest.mark.parametrize(
    ("exc", "kind", "status", "message", "retry"),
    [
        (
            BudgetExhausted(
                "the daily hn request limit is used up; it resets at 00:00 UTC",
                name="hn",
                retry_after_s=43199.2,
            ),
            "budget_exhausted",
            429,
            "the daily hn request limit is used up; it resets at 00:00 UTC",
            43200,
        ),
        (Excluded(), "excluded", 451, "that address is excluded from this service", None),
        (NotArchived(), "not_found", 404, "no copy of that address was found", None),
    ],
)
def test_the_build2_exceptions_map_to_their_kinds(
    exc: PastsearchError, kind: str, status: int, message: str, retry: int | None
) -> None:
    env = from_exception(exc)
    assert env["error"] == {"kind": kind, "message": message, "retry_after_s": retry}
    assert http_status(env) == status
    text = roundtrip(env)
    assert "://" not in text and "example." not in text  # no address is echoed back


def test_budget_exhausted_just_before_midnight_still_asks_for_a_second() -> None:
    exc = BudgetExhausted(
        "the daily wayback request limit is used up; it resets at 00:00 UTC",
        name="wayback",
        retry_after_s=1.0,
    )
    env = from_exception(exc)
    assert env["error"]["retry_after_s"] == 1
    assert env["error"]["message"].startswith("the daily wayback request limit")


def test_from_exception_carries_coverage_and_request() -> None:
    cov = a_coverage()
    env = from_exception(Offline("down"), coverage=cov, request={"q": "netbook"})
    assert env["coverage"] == cov.to_dict()
    assert env["request"] == {"q": "netbook"}


@pytest.mark.parametrize("value", ["boom", None, 404, ValueError])
def test_from_exception_refuses_what_is_not_an_exception(value: object) -> None:
    with pytest.raises(ValueError):
        from_exception(value)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        error_kind_of(value)  # type: ignore[arg-type]


# ---------------------------------------------------------------- JSON safety


def test_every_envelope_is_json_serialisable() -> None:
    cov = a_coverage()
    envelopes = [
        ok(None),
        ok({"hits": [{"url": "http://example.com/", "score": 1.5, "tags": ("a", "b")}]}),
        ok([1, "two", 3.0, True, None], coverage=cov, warnings=["w"], request={"q": "x"}),
    ]
    envelopes += [error(kind, f"{kind} happened", retry_after_s=1.5) for kind in ERROR_KINDS]
    envelopes += [
        from_exception(exc, coverage=cov, request={"q": "x"})
        for exc in (
            Offline("x"),
            RateLimited("x", retry_after=10.0),
            CapExceeded("x", cap=6),
            ArchiveBusy("x"),
            NetError("x", timed_out=True),
            NetError("x"),
            ValueError("x"),
            RuntimeError("x"),
        )
    ]
    for env in envelopes:
        assert list(env) == KEYS
        roundtrip(env)


def test_jsonable_keeps_plain_values_and_refuses_cycles() -> None:
    assert jsonable({"a": [1, 2.5, "x", None, True, (3, 4)]}) == {
        "a": [1, 2.5, "x", None, True, [3, 4]]
    }
    loop: list[object] = []
    loop.append(loop)
    with pytest.raises(ValueError):
        jsonable(loop)
