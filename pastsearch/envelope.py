"""One response shape for every HTTP route and MCP tool.

Every answer pastsearch gives, whether it worked or not, is a plain JSON object
with the same keys in the same order::

    {
      "ok": true,            # false for an error
      "data": ...,           # the result; null for an error
      "error": null,         # {"kind", "message", "retry_after_s"} for an error
      "coverage": {...},     # what was searched and skipped (coverage.py), or null
      "warnings": ["..."],   # short notes for the caller
      "request": {...},      # the request as it was understood, or null
      "api": "v1",           # API_VERSION
      "version": "0.1.0"     # pastsearch.__version__
    }

``ok`` and ``error`` build an envelope, ``from_exception`` turns an exception
into an error envelope (and never raises for one), ``BadRequest`` is the
exception a route raises when it refuses the caller's input, and
``http_status`` gives the HTTP status that goes with an envelope. Error kinds come from one fixed list, ``ERROR_KINDS``, so a caller (a
person, a program or an AI) can branch on ``error.kind`` and wait
``error.retry_after_s`` seconds without reading the message.

This module must never:

* put the text of an unexpected exception into an envelope: it can hold paths,
  URLs, query text or secrets. Only an exception class that declares an
  ``error_kind`` shows its text. A plain ``ValueError`` does not: the standard
  library and other packages raise it too, with stored data and paths in its
  text (``int()``, ``datetime.fromisoformat``, ``Path.relative_to``). The code
  that checks a caller's arguments raises ``BadRequest``, or turns the
  ``ValueError`` of its own checks into one with ``as_bad_request``;
* use an error kind outside ``ERROR_KINDS``;
* return anything ``json.dumps`` cannot write (no sets, dates, bytes, NaN).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Any

from pastsearch import __version__
from pastsearch.net import ArchiveBusy, CapExceeded, NetError, Offline, RateLimited

__all__ = [
    "API_VERSION",
    "ERROR_KINDS",
    "HTTP_STATUS",
    "MAX_MESSAGE_CHARS",
    "UNREADABLE_CONTEXT",
    "BadRequest",
    "as_bad_request",
    "error",
    "error_kind_of",
    "from_exception",
    "http_status",
    "jsonable",
    "ok",
    "retry_after_seconds",
]

API_VERSION = "v1"

ERROR_KINDS: tuple[str, ...] = (
    "bad_request",
    "not_found",
    "unauthorized",
    "forbidden_mode",
    "rate_limited",  # this server's own limit for the caller
    "upstream_rate_limited",  # an archive answered 429
    "offline",
    "cap_exceeded",
    "budget_exhausted",
    "archive_busy",
    "timeout",
    "excluded",
    "internal",
)

HTTP_STATUS: Mapping[str, int] = MappingProxyType(
    {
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
)

MAX_MESSAGE_CHARS = 500
_MAX_DEPTH = 100  # deeper than any real response; a cycle stops here

_INTERNAL_MESSAGE = "Internal error."
# The warning of an error envelope whose request or coverage could not be written as JSON.
UNREADABLE_CONTEXT = "The request or the coverage of this answer could not be shown."
_FIXED_MESSAGES = {
    "offline": "pastsearch is offline: the network looks down, so nothing was sent. Try again later.",
    "archive_busy": (
        "Another pastsearch process is sending to the Archive. "
        "Try again later, or send the request to that process."
    ),
    "timeout": "A request to an upstream source timed out.",
    "bad_request": "The request was not valid.",
}


# ------------------------------------------------------------------ plain JSON


def jsonable(value: Any) -> Any:
    """A copy of ``value`` made only of plain JSON types; ``ValueError`` if that is impossible.

    Kept: ``None``, ``bool``, ``str``, ``int`` and finite ``float`` (subclasses
    such as enums become the plain type); a mapping with string keys becomes a
    ``dict`` in the same order; a ``list`` or ``tuple`` becomes a ``list``.
    Anything else (a set, a date, bytes, NaN or infinity, an object, a key that
    is not a string, a cycle) raises ``ValueError``: dates and the like must be
    put into the project's own text forms by the caller, not guessed here.
    """
    return _plain(value, 0)


def _plain(value: Any, depth: int) -> Any:
    if depth > _MAX_DEPTH:
        raise ValueError(f"value nested deeper than {_MAX_DEPTH} levels (or a cycle)")
    if value is None or isinstance(value, bool):  # bool cannot be subclassed
        return value
    if isinstance(value, str):
        return str.__str__(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{value!r} is not a JSON number")
        return float(value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"JSON keys must be strings, got {type(key).__name__}")
            out[str.__str__(key)] = _plain(item, depth + 1)
        return out
    if isinstance(value, list | tuple):
        return [_plain(item, depth + 1) for item in value]
    raise ValueError(f"a {type(value).__name__} is not a plain JSON value")


def _one_line(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    """Whitespace collapsed to single spaces and cut to ``limit`` characters (ending ``...``)."""
    line = " ".join(text.split())
    if len(line) > limit:
        line = line[: limit - 3].rstrip() + "..."
    return line


def retry_after_seconds(value: float | None) -> int | None:
    """The ``retry_after_s`` of an envelope: whole seconds, rounded up, or None.

    A wait is never shortened by rounding. ``value`` must be None or a finite
    number of at least 0 (not a bool or a string), else ``ValueError``.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"retry_after_s must be a number of seconds, got {value!r}")
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"retry_after_s must be finite and at least 0, got {value!r}")
    return math.ceil(value)


def _lenient_retry(value: object) -> int | None:
    """``retry_after_seconds``, but None for an unusable value: error handling must not fail."""
    try:
        return retry_after_seconds(value)  # type: ignore[arg-type]
    except ValueError:
        return None


# ------------------------------------------------------------------- envelopes


def _coverage_dict(coverage: Any) -> dict[str, Any] | None:
    if coverage is None:
        return None
    if isinstance(coverage, Mapping):
        return jsonable(coverage)
    to_dict = getattr(coverage, "to_dict", None)
    if callable(to_dict):
        result = to_dict()
        if isinstance(result, Mapping):
            return jsonable(result)
    raise ValueError("coverage must be a Coverage, its to_dict(), or None")


def _request_dict(request: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if request is None:
        return None
    if not isinstance(request, Mapping):
        raise ValueError(f"request must be a mapping or None, got {type(request).__name__}")
    return jsonable(request)


def _warning_list(warnings: Iterable[str]) -> list[str]:
    if isinstance(warnings, str | bytes) or not isinstance(warnings, Iterable):
        raise ValueError("warnings must be a list of strings")
    out: list[str] = []
    for warning in warnings:
        if not isinstance(warning, str):
            raise ValueError(f"each warning must be a string, got {type(warning).__name__}")
        out.append(str.__str__(warning))
    return out


def _envelope(
    is_ok: bool,
    data: Any,
    err: dict[str, Any] | None,
    coverage: Any,
    warnings: Iterable[str],
    request: Mapping[str, Any] | None,
) -> dict[str, Any]:
    return {
        "ok": is_ok,
        "data": data,
        "error": err,
        "coverage": _coverage_dict(coverage),
        "warnings": _warning_list(warnings),
        "request": _request_dict(request),
        "api": API_VERSION,
        "version": __version__,
    }


def ok(
    data: Any,
    coverage: Any = None,
    warnings: Iterable[str] = (),
    request: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """A success envelope: ``ok`` True, ``data`` as plain JSON, ``error`` None.

    ``coverage`` is a ``coverage.Coverage`` (its ``to_dict()`` is taken), such a
    dict, or None. ``warnings`` is a list of strings (a bare string is refused,
    since it would read as one warning per letter). ``request`` is the request
    as understood, a mapping or None. Everything is copied into plain JSON
    types; anything ``json.dumps`` could not write raises ``ValueError``.
    """
    return _envelope(True, jsonable(data), None, coverage, warnings, request)


def error(
    kind: str,
    message: str,
    retry_after_s: float | None = None,
    coverage: Any = None,
    request: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """An error envelope: ``ok`` False, ``data`` None, ``error`` = {kind, message, retry_after_s}.

    ``kind`` must be one of ``ERROR_KINDS`` and ``message`` a non-empty string,
    else ``ValueError``. The message is put on one line and cut to
    ``MAX_MESSAGE_CHARS``. ``retry_after_s`` is None or seconds (whole seconds,
    rounded up, in the envelope; see ``retry_after_seconds``). ``coverage`` and
    ``request`` are as for ``ok``; ``warnings`` is always empty.
    """
    if not isinstance(kind, str) or kind not in ERROR_KINDS:
        raise ValueError(f"unknown error kind {kind!r}; expected one of {ERROR_KINDS}")
    if not isinstance(message, str):
        raise ValueError(f"message must be a string, got {type(message).__name__}")
    text = _one_line(message)
    if not text:
        raise ValueError("message must not be empty")
    err = {"kind": kind, "message": text, "retry_after_s": retry_after_seconds(retry_after_s)}
    return _envelope(False, None, err, coverage, (), request)


# ---------------------------------------------------------------- exceptions


class BadRequest(ValueError):
    """The caller's input was refused; the message says why and is fit to show.

    Raise it where a route or a command checks what the caller sent. It is a
    ``ValueError``, so code that catches that still does. The message must
    describe the input only: never a path, stored data or a secret.
    """

    error_kind = "bad_request"


def as_bad_request(exc: BaseException) -> BaseException:
    """``exc`` as a ``BadRequest`` when it is a plain refusal of an argument; else ``exc`` itself.

    For the boundary where a route has called pastsearch's own argument
    checks, which raise ``ValueError``: an exception whose class is exactly
    ``ValueError`` becomes ``BadRequest`` with the same text. A subclass
    (``UnicodeError``, ``json.JSONDecodeError``, ``binascii.Error``, a class
    with its own ``error_kind``) and everything else is returned unchanged.
    Call it only around code that validates arguments: it cannot tell a
    refusal from a ``ValueError`` raised by mistake deeper down.
    """
    if type(exc) is ValueError:
        try:
            return BadRequest(str(exc))
        except Exception:  # a __str__ that fails: no text to show
            return exc
    return exc


def _declared_kind(exc: BaseException) -> str | None:
    """The ``error_kind`` an exception *class* declares, when it is a shared kind."""
    declared = getattr(type(exc), "error_kind", None)
    if isinstance(declared, str) and declared in ERROR_KINDS:
        return declared
    return None


def error_kind_of(exc: BaseException) -> str:
    """The error kind for an exception; the table ``from_exception`` uses.

    In order: a class attribute ``error_kind`` naming one of ``ERROR_KINDS``
    (how another module's exception declares its kind); ``Offline`` gives
    ``offline``; ``RateLimited`` ``upstream_rate_limited``; ``CapExceeded``
    ``cap_exceeded``; ``ArchiveBusy`` ``archive_busy``; a ``NetError`` that
    timed out ``timeout``; anything else ``internal``. A plain ``ValueError``
    is ``internal`` too, and so is every subclass that declares no kind
    (``UnicodeError``, ``json.JSONDecodeError``, ``binascii.Error``): such
    errors come from the standard library and other packages as well, so
    neither their text nor a 400 status can be trusted. ``BadRequest`` is the
    class that declares ``bad_request``. Raises ``ValueError`` when ``exc`` is
    not an exception.
    """
    if not isinstance(exc, BaseException):
        raise ValueError(f"expected an exception, got {type(exc).__name__}")
    declared = _declared_kind(exc)
    if declared is not None:
        return declared
    if isinstance(exc, Offline):
        return "offline"
    if isinstance(exc, RateLimited):
        return "upstream_rate_limited"
    if isinstance(exc, CapExceeded):
        return "cap_exceeded"
    if isinstance(exc, ArchiveBusy):
        return "archive_busy"
    if isinstance(exc, NetError) and exc.timed_out:
        return "timeout"
    return "internal"


def _describe(exc: BaseException, kind: str) -> tuple[str, int | None]:
    """(message, retry_after_s) for an exception of a known ``kind``; never the text of others."""
    if _declared_kind(exc) is not None:
        # The class opted in, which promises its messages are fit to show.
        fixed = _FIXED_MESSAGES.get(kind, kind.replace("_", " "))
        try:
            text = _one_line(str(exc))
            retry = _lenient_retry(getattr(exc, "retry_after_s", None))
        except Exception:  # a __str__ or a property that fails must not fail the error path
            return fixed, None
        return text or fixed, retry
    if isinstance(exc, RateLimited):
        retry = _lenient_retry(exc.retry_after)
        who = exc.host or "An upstream archive"
        wait = f"Try again in about {retry} s." if retry is not None else "Try again later."
        return f"{who} asked pastsearch to slow down. {wait}", retry
    if isinstance(exc, CapExceeded):
        cap = getattr(exc, "cap", None)
        if isinstance(cap, int) and not isinstance(cap, bool) and cap > 0:
            return f"This answer used all {cap} archive requests it may make.", None
        return "This answer may make no archive requests.", None
    if isinstance(exc, NetError) and not exc.timed_out:
        if exc.too_large:
            return "An upstream answer was larger than the size limit.", None
        return "A request to an upstream source failed.", None
    return _FIXED_MESSAGES.get(kind, _INTERNAL_MESSAGE), None


def from_exception(
    exc: BaseException, coverage: Any = None, request: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The error envelope for an exception, with its kind from ``error_kind_of``.

    Messages are fixed text for the ``pastsearch.net`` exceptions (a URL, a
    path or a query in their text is never echoed): ``Offline`` gives
    ``offline``; ``RateLimited`` gives ``upstream_rate_limited`` with
    ``retry_after_s`` and the host that asked; ``CapExceeded`` gives
    ``cap_exceeded`` with the cap; ``ArchiveBusy`` gives ``archive_busy``; a
    ``NetError`` that timed out gives ``timeout``, any other ``NetError``
    ``internal``. A class that declares ``error_kind`` (``BadRequest`` for
    the caller's input) gives that kind, its own text and its
    ``retry_after_s`` attribute if it has one. Anything else, a plain
    ``ValueError`` included, gives ``internal`` with a message that never
    includes the exception's text.

    This is the error path, so it does not fail for an exception: a
    ``request`` or ``coverage`` that cannot be written as plain JSON is left
    out (None) and the envelope carries the warning ``UNREADABLE_CONTEXT``; a
    ``CapExceeded`` whose cap is not a whole number above 0 gives the "no
    archive requests" message; a declared class whose text cannot be read
    gives the fixed text of its kind. Raises ``ValueError`` only when ``exc``
    is not an exception.
    """
    kind = error_kind_of(exc)
    try:
        message, retry = _describe(exc, kind)
    except Exception:  # an attribute of the exception that fails to read
        message, retry = _FIXED_MESSAGES.get(kind, _INTERNAL_MESSAGE), None
    warnings: list[str] = []
    try:
        shown_coverage = _coverage_dict(coverage)
        shown_request = _request_dict(request)
    except Exception:  # not plain JSON: the error is still reported, without them
        shown_coverage = shown_request = None
        warnings.append(UNREADABLE_CONTEXT)
    result = error(kind, message, retry, coverage=shown_coverage, request=shown_request)
    result["warnings"] = warnings
    return result


# --------------------------------------------------------------- HTTP status


def http_status(envelope: Mapping[str, Any]) -> int:
    """The HTTP status for an envelope: 200 when ``ok``, else by ``error.kind``.

    =======================  ======  =================================================
    error kind               status  meaning
    =======================  ======  =================================================
    (ok)                     200     success
    bad_request              400     the caller's input was refused
    not_found                404     nothing is held under that name
    unauthorized             401     a token is needed, or the one given is not valid
    forbidden_mode           403     not available in this mode (shared or local)
    rate_limited             429     this server's own limit for the caller
    upstream_rate_limited    429     an archive answered 429; see retry_after_s
    offline                  503     the uplink is down; nothing was sent
    cap_exceeded             429     the per-answer cap of archive requests is spent
    budget_exhausted         429     the install's daily request budget is spent
    archive_busy             503     another process holds the Archive lane
    timeout                  504     an upstream request timed out
    excluded                 451     withheld by the exclusion ledger
    internal                 500     anything else; the details are never shown
    =======================  ======  =================================================

    Raises ``ValueError`` for anything that is not an envelope, or an error
    kind outside ``ERROR_KINDS``.
    """
    if not isinstance(envelope, Mapping) or not isinstance(envelope.get("ok"), bool):
        raise ValueError("not an envelope: 'ok' must be true or false")
    if envelope["ok"]:
        return 200
    err = envelope.get("error")
    kind = err.get("kind") if isinstance(err, Mapping) else None
    if not isinstance(kind, str) or kind not in HTTP_STATUS:
        raise ValueError(f"not an error envelope with a known kind: {kind!r}")
    return HTTP_STATUS[kind]
