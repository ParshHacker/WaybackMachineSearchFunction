"""A small typed client of the operator's own pastsearch server (the HTTP API under /v1).

It talks only to a pastsearch server: the address given as ``base_url``, by default
``http://127.0.0.1:8000``. It never sends a request to an archive, and nothing in it
knows an archive's address. The server does the archive work, within its own limits.

Every tool method returns the server's whole envelope (``ok``, ``data``, ``error``,
``coverage``, ``warnings``, ``request``, ``api``, ``version``), so the caller keeps
the coverage statement and the warnings. An error envelope, or an error in the shape
the OpenAI-compatible routes use, is raised as the ``ApiError`` subclass of its kind
(``ERROR_CLASSES``), carrying ``retry_after_s`` and the HTTP status. A response that is
neither raises ``ProtocolError``. A server that cannot be reached raises
``OfflineError``; one that does not answer in time raises ``UpstreamTimeoutError``.
Their messages never hold the server's address, the token or a question.

Example (against ``pastsearch demo``)::

    from pastsearch.client import Client

    with Client() as client:
        env = client.search_past("rain barrels", date_to="2004")
        for hit in env["data"]["hits"]:
            print(hit["label"], hit["capture_ts"], hit["replay_url"])
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx

from pastsearch.envelope import ERROR_KINDS
from pastsearch.tools import TOOL_NAMES

__all__ = [
    "DEFAULT_BASE_URL",
    "ERROR_CLASSES",
    "ApiError",
    "HttpClient",
    "ArchiveBusyError",
    "BadRequestError",
    "BudgetExhaustedError",
    "CapExceededError",
    "Client",
    "ExcludedError",
    "ForbiddenModeError",
    "InternalError",
    "NotFoundError",
    "OfflineError",
    "ProtocolError",
    "RateLimitedError",
    "UnauthorizedError",
    "UpstreamRateLimitedError",
    "UpstreamTimeoutError",
]

DEFAULT_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_MODEL = "pastsearch-extractive"

UNREACHABLE_MESSAGE = "the pastsearch server could not be reached"
NO_ANSWER_MESSAGE = "the pastsearch server did not answer in time"
NOT_JSON_MESSAGE = "the server's answer is not JSON"
UNKNOWN_SHAPE_MESSAGE = "the server's answer is neither an envelope nor an OpenAI object"
NO_MESSAGE = "the server gave no message"

_TOKEN_RE = re.compile(r"[\x21-\x7e]{1,512}")
_MAX_MESSAGE_CHARS = 500


# ------------------------------------------------------------------ errors


class ApiError(Exception):
    """An error envelope (or an OpenAI-shaped error) from the server, as an exception.

    ``kind`` is one of ``envelope.ERROR_KINDS``; ``message`` is the server's own
    message (it never holds a token); ``retry_after_s`` is the whole number of
    seconds the server asked the caller to wait, or None; ``status`` is the HTTP
    status (0 when no response arrived); ``envelope`` is the error envelope as
    received, or None when there was none. ``str(exc)`` is ``"<kind>: <message>"``.
    """

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        retry_after_s: int | None = None,
        status: int = 0,
        envelope: Mapping[str, Any] | None = None,
    ) -> None:
        """Keep the fields. Never raises for any value: an error must always be buildable."""
        self.kind: str = str(kind)
        self.message: str = str(message)
        self.retry_after_s: int | None = retry_after_s
        self.status: int = status
        self.envelope: dict[str, Any] | None = None if envelope is None else dict(envelope)
        super().__init__(f"{self.kind}: {self.message}")


class BadRequestError(ApiError):
    """bad_request (400): the request was not valid; the message says why."""


class NotFoundError(ApiError):
    """not_found (404): no such route, capture, answer, hit or model."""


class UnauthorizedError(ApiError):
    """unauthorized (401): the token is missing, malformed, unknown or revoked."""


class ForbiddenModeError(ApiError):
    """forbidden_mode (403): the request's mode may not do this (for example host_as_of in shared mode)."""


class RateLimitedError(ApiError):
    """rate_limited (429): this server's own limit for the caller; wait retry_after_s seconds."""


class UpstreamRateLimitedError(ApiError):
    """upstream_rate_limited (429): an archive asked for a pause; wait retry_after_s seconds."""


class OfflineError(ApiError):
    """offline (503): the server's network is down; also raised when the server cannot be reached."""


class CapExceededError(ApiError):
    """cap_exceeded (429): one call would need more archive requests than one call may make."""


class BudgetExhaustedError(ApiError):
    """budget_exhausted (429): a daily allowance of archive requests is spent."""


class ArchiveBusyError(ApiError):
    """archive_busy (503): another pastsearch process is the one that sends to the Archive."""


class UpstreamTimeoutError(ApiError):
    """timeout (504): an upstream request or the server's deadline ran out; also raised when the
    server does not answer within the client's own timeout."""


class ExcludedError(ApiError):
    """excluded (451): the address is excluded by the exclusion ledger."""


class InternalError(ApiError):
    """internal (500): something failed inside the server; the message holds no detail."""


class ProtocolError(InternalError):
    """A response that is neither an envelope nor an OpenAI object (for example not JSON at all)."""


_CLASS_OF_KIND: dict[str, type[ApiError]] = {
    "bad_request": BadRequestError,
    "not_found": NotFoundError,
    "unauthorized": UnauthorizedError,
    "forbidden_mode": ForbiddenModeError,
    "rate_limited": RateLimitedError,
    "upstream_rate_limited": UpstreamRateLimitedError,
    "offline": OfflineError,
    "cap_exceeded": CapExceededError,
    "budget_exhausted": BudgetExhaustedError,
    "archive_busy": ArchiveBusyError,
    "timeout": UpstreamTimeoutError,
    "excluded": ExcludedError,
    "internal": InternalError,
}
# In the order of envelope.ERROR_KINDS; a kind added there without a class here fails at import.
ERROR_CLASSES: Mapping[str, type[ApiError]] = MappingProxyType(
    {kind: _CLASS_OF_KIND[kind] for kind in ERROR_KINDS}
)


# ------------------------------------------------------------------ the HTTP client it uses


@runtime_checkable
class HttpClient(Protocol):
    """What ``Client`` needs of the HTTP client passed as ``http``: an ``httpx.Client``, or a
    client with the same ``request`` and ``close`` (Starlette's ``TestClient`` is one: in
    Starlette 1.10 it is built on the ``httpx2`` package, not on ``httpx``). The response must
    have ``status_code``, ``headers`` and ``content`` as an ``httpx.Response`` has."""

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        """Send one request and return its response."""
        ...

    def close(self) -> None:
        """Close the client."""
        ...


def _transport_failure(exc: BaseException) -> str | None:
    """ "timeout" or "offline" for a transport failure of httpx or of an httpx-compatible
    client (matched by the class names httpx defines, so a client built on another package of
    the same design is read the same way); None for any other exception."""
    names = {cls.__name__ for cls in type(exc).__mro__}
    if isinstance(exc, httpx.TimeoutException) or "TimeoutException" in names:
        return "timeout"
    if isinstance(exc, httpx.TransportError) or "TransportError" in names:
        return "offline"
    return None


# ------------------------------------------------------------------ helpers


def _check_base_url(base_url: object) -> str:
    """The base URL without a trailing slash; ValueError unless http(s) with a host and no query."""
    if not isinstance(base_url, str) or not base_url or base_url != base_url.strip():
        raise ValueError("base_url must be an http or https address")
    if any(ord(c) < 0x21 or ord(c) == 0x7F or c == "\\" for c in base_url):
        raise ValueError("base_url must be an http or https address")
    try:
        parts = urlsplit(base_url)
        port = parts.port  # reading it checks it
    except ValueError:
        raise ValueError("base_url must be an http or https address") from None
    del port
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise ValueError("base_url must be an http or https address with a host")
    if parts.query or parts.fragment or "?" in base_url or "#" in base_url:
        raise ValueError("base_url must not have a query or a fragment")
    if parts.username is not None or parts.password is not None:
        raise ValueError("base_url must not hold a user name or password; pass token= instead")
    return base_url.rstrip("/")


def _check_timeout(timeout: object) -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, int | float):
        raise ValueError("timeout must be a number of seconds")
    value = float(timeout)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("timeout must be a finite number of seconds above 0")
    return value


def _retry_after(error: Mapping[str, Any], headers: httpx.Headers) -> int | None:
    """error.retry_after_s when it is a whole number of at least 0, else the Retry-After header."""
    value = error.get("retry_after_s")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    header = headers.get("retry-after")
    if header is not None and header.strip().isdigit():
        return int(header.strip())
    return None


def _message(value: object) -> str:
    if isinstance(value, str) and value.strip():
        return value[:_MAX_MESSAGE_CHARS]
    return NO_MESSAGE


def _is_envelope(body: object) -> bool:
    return (
        isinstance(body, dict)
        and isinstance(body.get("ok"), bool)
        and "data" in body
        and "error" in body
    )


def _error_from_envelope(body: Mapping[str, Any], response: httpx.Response) -> ApiError:
    error = body.get("error")
    if not isinstance(error, Mapping):
        return ProtocolError(
            "internal", UNKNOWN_SHAPE_MESSAGE, status=response.status_code, envelope=body
        )
    kind = error.get("kind")
    cls = ERROR_CLASSES.get(kind) if isinstance(kind, str) else None
    if cls is None:
        return ProtocolError(
            "internal", UNKNOWN_SHAPE_MESSAGE, status=response.status_code, envelope=body
        )
    return cls(
        kind,
        _message(error.get("message")),
        retry_after_s=_retry_after(error, response.headers),
        status=response.status_code,
        envelope=body,
    )


def _error_from_openai(body: Mapping[str, Any], response: httpx.Response) -> ApiError:
    error = body["error"]
    behind = body.get("x_pastsearch")
    envelope = behind if _is_envelope(behind) else None
    kind = error.get("type")
    cls = ERROR_CLASSES.get(kind) if isinstance(kind, str) else None
    if cls is None:
        return ProtocolError(
            "internal", UNKNOWN_SHAPE_MESSAGE, status=response.status_code, envelope=envelope
        )
    inner = envelope.get("error") if envelope is not None else None
    retry = _retry_after(inner if isinstance(inner, Mapping) else {}, response.headers)
    return cls(
        kind,
        _message(error.get("message")),
        retry_after_s=retry,
        status=response.status_code,
        envelope=envelope,
    )


def _is_openai_error(body: object) -> bool:
    return isinstance(body, dict) and isinstance(body.get("error"), Mapping) and "ok" not in body


def _encode(body: Mapping[str, Any]) -> bytes:
    """The JSON body as UTF-8; ValueError for a value JSON cannot carry (NaN, an infinity, an object)."""
    try:
        return json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
    except (TypeError, ValueError):
        raise ValueError("the parameters cannot be sent as JSON") from None


def _plain(value: Any) -> Any:
    """Tuples (and other non-text sequences given for list parameters) as lists."""
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


# ------------------------------------------------------------------ the client


class Client:
    """A client of one pastsearch server's HTTP API.

    Use it as a context manager, or call ``close()``. It is not thread-safe beyond
    what the underlying ``httpx.Client`` is. It never follows a redirect and never
    reads proxy settings from the environment (``trust_env=False``), so a request goes
    only to ``base_url``.
    """

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        token: str | None = None,
        timeout: float = 120.0,
        http: httpx.Client | HttpClient | None = None,
    ) -> None:
        """base_url: http(s) with a host and no query (ValueError otherwise). token goes in
        Authorization: Bearer. http: a client to use instead of making one (tests pass Starlette's
        TestClient, an httpx.Client); a client made here has trust_env=False and the timeout,
        and a client passed as ``http`` keeps its own timeout and settings.

        ValueError: a base_url that is not http(s) with a host, or has a query, a fragment or a
        user name; a token that is not 1 to 512 visible ASCII characters (the message never
        holds the token); a timeout that is not a finite number above 0; an ``http`` that is
        neither an ``httpx.Client`` nor a client with callable ``request`` and ``close``
        (``HttpClient``). Never sends a request.
        """
        self.base_url: str = _check_base_url(base_url)
        if token is not None and (not isinstance(token, str) or not _TOKEN_RE.fullmatch(token)):
            raise ValueError("token must be 1 to 512 visible ASCII characters")
        self._token = token
        self.timeout: float = _check_timeout(timeout)
        if http is not None and not (
            isinstance(http, httpx.Client)
            or (callable(getattr(http, "request", None)) and callable(getattr(http, "close", None)))
        ):
            raise ValueError("http must be an httpx.Client or a client with request and close")
        self._owns_http = http is None
        self._http: httpx.Client | HttpClient = (
            http
            if http is not None
            else httpx.Client(timeout=self.timeout, trust_env=False, follow_redirects=False)
        )

    def __repr__(self) -> str:
        """Names the class only: never the address or the token."""
        return "Client(...)"

    # -------------------------------------------------------------- lifetime

    def close(self) -> None:
        """Close the HTTP client when this object made it; a client passed as ``http`` is left
        open for its owner. Idempotent. Never raises."""
        if self._owns_http:
            try:
                self._http.close()
            except Exception:  # pragma: no cover - closing must not fail the caller
                pass

    def __enter__(self) -> Client:
        """This client."""
        return self

    def __exit__(self, *exc: object) -> None:
        """``close()``."""
        self.close()

    # -------------------------------------------------------------- transport

    def _headers(self, *, json_body: bool) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if json_body:
            headers["Content-Type"] = "application/json"
        if self._token is not None:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _send(
        self, method: str, path: str, body: Mapping[str, Any] | None = None
    ) -> httpx.Response:
        """One request to base_url + path. OfflineError or UpstreamTimeoutError on a transport
        failure, with a message that holds no address (the httpx error is not chained)."""
        content = None if body is None else _encode(body)
        try:
            return self._http.request(
                method,
                self.base_url + path,
                content=content,
                headers=self._headers(json_body=content is not None),
            )
        except Exception as exc:
            failure = _transport_failure(exc)
            if failure == "timeout":
                raise UpstreamTimeoutError("timeout", NO_ANSWER_MESSAGE) from None
            if failure == "offline":
                raise OfflineError("offline", UNREACHABLE_MESSAGE) from None
            raise

    @staticmethod
    def _json(response: httpx.Response) -> Any:
        try:
            return json.loads(response.content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise ProtocolError("internal", NOT_JSON_MESSAGE, status=response.status_code) from None

    def _envelope(self, response: httpx.Response) -> dict[str, Any]:
        """The success envelope of a response, or the error it carries, raised."""
        body = self._json(response)
        if _is_envelope(body):
            if body["ok"]:
                return body
            raise _error_from_envelope(body, response)
        if _is_openai_error(body):
            raise _error_from_openai(body, response)
        raise ProtocolError("internal", UNKNOWN_SHAPE_MESSAGE, status=response.status_code)

    def _plain_json(self, response: httpx.Response) -> dict[str, Any]:
        """A JSON object from a route that does not answer with envelopes (OpenAPI, models, chat)."""
        body = self._json(response)
        if _is_envelope(body):
            if body["ok"] and 200 <= response.status_code < 300:
                raise ProtocolError(
                    "internal", UNKNOWN_SHAPE_MESSAGE, status=response.status_code, envelope=body
                )
            raise _error_from_envelope(body, response)
        if _is_openai_error(body):
            raise _error_from_openai(body, response)
        if not isinstance(body, dict) or not 200 <= response.status_code < 300:
            raise ProtocolError("internal", UNKNOWN_SHAPE_MESSAGE, status=response.status_code)
        return body

    # -------------------------------------------------------------- tools

    def call(self, tool: str, **params: Any) -> dict[str, Any]:
        """POST /v1/<tool> with the params whose value is not None as the JSON body. Returns the success
        envelope; raises ERROR_CLASSES[kind] for an error envelope, ProtocolError for anything else,
        OfflineError when the server cannot be reached and UpstreamTimeoutError when it does not answer
        in time (messages without the URL). ValueError for a tool not in TOOL_NAMES, or for a
        parameter value that JSON cannot carry. Validation of the parameters is the server's: a
        bad value comes back as BadRequestError."""
        if not isinstance(tool, str) or tool not in TOOL_NAMES:
            raise ValueError("unknown tool; expected one of " + ", ".join(TOOL_NAMES))
        body = {name: _plain(value) for name, value in params.items() if value is not None}
        return self._envelope(self._send("POST", f"/v1/{tool}", body))

    def search_past(
        self,
        query: str,
        date_from: str | None = None,
        date_to: str | None = None,
        *,
        limit: int = 30,
        lanes: Sequence[str] | None = None,
        rank_mode: str = "gated",
    ) -> dict[str, Any]:
        """search_past: pointers to archived pages on a topic in a period (give date_from,
        date_to or both). Returns the envelope; raises as ``call``. ValueError when lanes is a
        single string instead of a list of lane names."""
        if isinstance(lanes, str):
            raise ValueError("lanes must be a list of lane names, not one string")
        return self.call(
            "search_past",
            query=query,
            date_from=date_from,
            date_to=date_to,
            limit=limit,
            lanes=None if lanes is None else list(lanes),
            rank_mode=rank_mode,
        )

    def search(self, query: str, *, limit: int = 20) -> dict[str, Any]:
        """search: this install's stored pages by their words, with no period and no archive
        request. Returns the envelope; raises as ``call``."""
        return self.call("search", query=query, limit=limit)

    def fetch(self, url: str, *, when: str | None = None, max_chars: int = 20000) -> dict[str, Any]:
        """fetch: one archived capture of an address (the one nearest ``when``, else the newest).
        Stored text is returned in local mode only. Returns the envelope; raises as ``call``."""
        return self.call("fetch", url=url, when=when, max_chars=max_chars)

    def history(
        self,
        url: str | None = None,
        *,
        answer_id: str | None = None,
        hit_id: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        """history: the versions of one address in the Wayback Machine. Give url, or answer_id
        with hit_id (the server refuses both or neither with BadRequestError). Returns the
        envelope; raises as ``call``."""
        return self.call(
            "history",
            url=url,
            answer_id=answer_id,
            hit_id=hit_id,
            date_from=date_from,
            date_to=date_to,
            limit=limit,
        )

    def host_as_of(
        self,
        host: str,
        date_from: str | None = None,
        date_to: str | None = None,
        *,
        max_pages: int = 500,
    ) -> dict[str, Any]:
        """host_as_of: a host's captured pages in a period. Local mode only: a shared server
        answers ForbiddenModeError. Returns the envelope; raises as ``call``."""
        return self.call(
            "host_as_of", host=host, date_from=date_from, date_to=date_to, max_pages=max_pages
        )

    def timeline(
        self,
        query: str,
        date_from: str | None = None,
        date_to: str | None = None,
        *,
        grain: str = "year",
        limit: int = 500,
    ) -> dict[str, Any]:
        """timeline: stored evidence on a topic counted per year or month, by period label.
        Returns the envelope; raises as ``call``."""
        return self.call(
            "timeline", query=query, date_from=date_from, date_to=date_to, grain=grain, limit=limit
        )

    def trails(self, answer_id: str, hit_id: str, *, limit: int = 20) -> dict[str, Any]:
        """trails: where to go next from one hit of an answer (answers expire after 24 hours).
        Returns the envelope; raises as ``call``."""
        return self.call("trails", answer_id=answer_id, hit_id=hit_id, limit=limit)

    def answer_past(
        self,
        question: str,
        date_from: str | None = None,
        date_to: str | None = None,
        *,
        limit: int = 30,
    ) -> dict[str, Any]:
        """answer_past: a short extractive answer with numbered exact quotes and the coverage
        statement (``data.text``; ``data.answer`` is the same as structured data). Without a
        period the server uses everything up to the end of the current year and says so in
        ``warnings``. Returns the envelope; raises as ``call``."""
        return self.call(
            "answer_past", question=question, date_from=date_from, date_to=date_to, limit=limit
        )

    def verify_answer(self, answer: Mapping[str, Any]) -> dict[str, Any]:
        """verify_answer: check an answer's quotes, dates and labels (give ``data.answer`` of
        answer_past unchanged). Returns the envelope with ``data.report``; raises as ``call``.
        ValueError when answer is not a mapping."""
        if not isinstance(answer, Mapping):
            raise ValueError("answer must be the answer object answer_past returned in data.answer")
        return self.call("verify_answer", answer=dict(answer))

    def coverage(self) -> dict[str, Any]:
        """coverage: what this install can search (lanes, fetch steps, sources and licences,
        budgets left today, the exclusion ledger's version, questions_kept_days, the tools of
        this mode). Returns the envelope; raises as ``call``."""
        return self.call("coverage")

    # -------------------------------------------------------------- other routes

    def health(self) -> dict[str, Any]:
        """GET /healthz: the envelope with data {"status": "ok"}; raises as ``call``."""
        return self._envelope(self._send("GET", "/healthz"))

    def openapi(self) -> dict[str, Any]:
        """GET /v1/openapi.json: the OpenAPI 3.1 document of the server, as a dict. Raises
        ProtocolError when the answer is not a JSON object, and the error classes for an error
        envelope."""
        return self._plain_json(self._send("GET", "/v1/openapi.json"))

    def models(self) -> list[str]:
        """GET /v1/models: the ids of the models the OpenAI-compatible endpoint serves to this
        caller's mode, in the server's order. Raises ProtocolError for an answer of another
        shape, and the error classes for an OpenAI-shaped error."""
        body = self._plain_json(self._send("GET", "/v1/models"))
        data = body.get("data")
        if not isinstance(data, list) or not all(
            isinstance(item, Mapping) and isinstance(item.get("id"), str) for item in data
        ):
            raise ProtocolError("internal", UNKNOWN_SHAPE_MESSAGE, status=200)
        return [item["id"] for item in data]

    def chat(
        self,
        question: str,
        *,
        model: str = DEFAULT_MODEL,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        """POST /v1/chat/completions (not streaming) with the window in the "pastsearch" extension.
        Returns the completion object; an OpenAI-shaped error raises ERROR_CLASSES[error.type].

        The question is sent as one user message. Without date_from and date_to the server uses
        answer_past's default period (everything up to the end of the current year). The
        envelope behind the answer is in the completion's ``x_pastsearch``. ProtocolError for a
        success answer that is not a chat.completion object."""
        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": question}],
            "stream": False,
        }
        window = {
            key: value
            for key, value in (("date_from", date_from), ("date_to", date_to))
            if value is not None
        }
        if window:
            body["pastsearch"] = window
        completion = self._plain_json(self._send("POST", "/v1/chat/completions", body))
        if completion.get("object") != "chat.completion" or not isinstance(
            completion.get("choices"), list
        ):
            raise ProtocolError("internal", UNKNOWN_SHAPE_MESSAGE, status=200)
        return completion
