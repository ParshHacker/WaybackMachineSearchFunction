"""Cassettes: record a model server's answers once, replay them for every later run (contract 13.6).

A cassette is a JSONL file. The first line is ``{"format":
"pastsearch-cassette/1"}``; every other line is one interaction::

    {"request": {"method", "url", "body_sha256", "headers": {lower-case name: value}},
     "response": {"status", "headers": [[name, value], ...], "body_b64"}}

``RecordingTransport`` wraps a real transport and appends each exchange;
``CassetteTransport`` answers from the file and never touches the network.
Both are ``httpx.BaseTransport``s, passed as ``LLM(..., transport=...)``
(hand-off H7). The secret headers in ``SECRET_HEADERS`` are never written,
in either direction.

A request the cassette cannot answer raises ``CassetteMiss``, a
``LookupError`` and deliberately not an ``httpx.TransportError``: the model
client maps transport errors to "model unavailable", so a miss reported as a
transport error would make the system under test fall back to the extractive
answer and the run would be scored as if nothing were wrong. A
``LookupError`` passes through httpx and the client unchanged and stops the
run. Its message holds the method and the URL without its query, never a
body or a header.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Any

import httpx

__all__ = [
    "CASSETTE_FORMAT",
    "SECRET_HEADERS",
    "CassetteMiss",
    "CassetteTransport",
    "RecordingTransport",
    "request_key",
]

CASSETTE_FORMAT: str = "pastsearch-cassette/1"
SECRET_HEADERS: frozenset[str] = frozenset(
    {"authorization", "cookie", "set-cookie", "x-api-key", "proxy-authorization"}
)

_REQUEST_KEYS = frozenset({"method", "url", "body_sha256", "headers"})
_RESPONSE_KEYS = frozenset({"status", "headers", "body_b64"})
_SHA256_LEN = 64


class CassetteMiss(LookupError):
    """A request the cassette holds no (unused) answer for.

    A ``LookupError``, not an httpx error, so that no client turns it into
    "model unavailable" (contract 13.6). The message names the method and the
    URL without its query.
    """


def _path(path: str | os.PathLike[str]) -> Path:
    if not isinstance(path, str | os.PathLike):
        raise ValueError(f"a cassette path is a path, got {type(path).__name__}")
    text = os.fspath(path)
    if "://" in text:
        raise ValueError(f"remote inputs are refused: {text[:80]}")
    return Path(text)


def _line(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def _format_line() -> str:
    return _line({"format": CASSETTE_FORMAT})


def _body(request: httpx.Request) -> bytes:
    return request.read()


def _public_url(url: httpx.URL) -> str:
    """The URL with no user info, query or fragment, for messages."""
    port = f":{url.port}" if url.port is not None else ""
    return f"{url.scheme}://{url.host}{port}{url.path}"


def request_key(request: httpx.Request) -> tuple[str, str, str]:
    """``(method, str(url), sha256 hex of the body)``: what replay matches a request by."""
    if not isinstance(request, httpx.Request):
        raise ValueError(f"request_key takes an httpx.Request, got {type(request).__name__}")
    return (request.method, str(request.url), hashlib.sha256(_body(request)).hexdigest())


def _request_headers(request: httpx.Request) -> dict[str, str]:
    out: dict[str, str] = {}
    for name, value in request.headers.multi_items():
        key = name.lower()
        if key in SECRET_HEADERS:
            continue
        out[key] = f"{out[key]}, {value}" if key in out else value
    return out


def _response_headers(response: httpx.Response) -> list[list[str]]:
    return [
        [name, value]
        for name, value in response.headers.multi_items()
        if name.lower() not in SECRET_HEADERS
    ]


def _check_interaction(value: object, where: str) -> dict[str, Any]:
    """One checked interaction line; ValueError naming the line when it is malformed."""
    if not isinstance(value, dict) or set(value) != {"request", "response"}:
        raise ValueError(f"{where}: an interaction holds exactly 'request' and 'response'")
    request, response = value["request"], value["response"]
    if not isinstance(request, dict) or set(request) != _REQUEST_KEYS:
        raise ValueError(f"{where}: the request holds {sorted(_REQUEST_KEYS)}")
    if not isinstance(response, dict) or set(response) != _RESPONSE_KEYS:
        raise ValueError(f"{where}: the response holds {sorted(_RESPONSE_KEYS)}")
    if not isinstance(request["method"], str) or not request["method"]:
        raise ValueError(f"{where}: the method is text")
    if not isinstance(request["url"], str) or not request["url"]:
        raise ValueError(f"{where}: the url is text")
    digest = request["body_sha256"]
    if (
        not isinstance(digest, str)
        or len(digest) != _SHA256_LEN
        or any(c not in "0123456789abcdef" for c in digest)
    ):
        raise ValueError(f"{where}: body_sha256 is 64 lower-case hex digits")
    headers = request["headers"]
    if not isinstance(headers, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in headers.items()
    ):
        raise ValueError(f"{where}: the request headers map names to text")
    status = response["status"]
    if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
        raise ValueError(f"{where}: the status is an HTTP status code")
    pairs = response["headers"]
    if not isinstance(pairs, list) or not all(
        isinstance(p, list) and len(p) == 2 and all(isinstance(x, str) for x in p) for p in pairs
    ):
        raise ValueError(f"{where}: the response headers are [name, value] pairs")
    if not isinstance(response["body_b64"], str):
        raise ValueError(f"{where}: body_b64 is base64 text")
    try:
        body = base64.b64decode(response["body_b64"].encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError):
        raise ValueError(f"{where}: body_b64 is not base64") from None
    return {
        "key": (request["method"], request["url"], digest),
        "status": status,
        "headers": [(name, value) for name, value in pairs],
        "body": body,
    }


def _read_cassette(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ValueError(f"the cassette does not exist: {path.name}") from None
    except UnicodeDecodeError:
        raise ValueError(f"the cassette is not UTF-8 text: {path.name}") from None
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not lines:
        raise ValueError(f"{path.name}: the first line must be the format line")
    try:
        head = json.loads(lines[0])
    except json.JSONDecodeError:
        head = None
    if head != {"format": CASSETTE_FORMAT}:
        raise ValueError(f"{path.name}: the first line must be {{'format': '{CASSETTE_FORMAT}'}}")
    out: list[dict[str, Any]] = []
    for number, line in enumerate(lines[1:], start=2):
        where = f"{path.name} line {number}"
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            raise ValueError(f"{where}: not a JSON object") from None
        out.append(_check_interaction(value, where))
    return out


class CassetteTransport(httpx.BaseTransport):
    """Replays a cassette file; never opens a socket.

    The file is read and checked when the transport is built: a missing file,
    a first line that is not the format line, or a malformed line raises
    ``ValueError``. Each request gets the first unused interaction with the
    same ``request_key``; with ``strict_order`` it must be the next unused
    interaction in file order. Anything else raises ``CassetteMiss``. Each
    interaction answers once. Thread-safe.
    """

    def __init__(self, path: str | os.PathLike[str], *, strict_order: bool = False) -> None:
        if not isinstance(strict_order, bool):
            raise ValueError("strict_order must be True or False")
        self._interactions = _read_cassette(_path(path))
        self._used = [False] * len(self._interactions)
        self._strict = strict_order
        self._calls = 0
        self._lock = threading.Lock()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """The recorded response for ``request``; ``CassetteMiss`` when there is none."""
        key = request_key(request)
        with self._lock:
            index = self._find(key)
            if index is None:
                raise CassetteMiss(
                    f"no recorded answer for {request.method} {_public_url(request.url)}"
                )
            self._used[index] = True
            self._calls += 1
            found = self._interactions[index]
        return httpx.Response(
            found["status"], headers=found["headers"], content=found["body"], request=request
        )

    def _find(self, key: tuple[str, str, str]) -> int | None:
        for index, used in enumerate(self._used):
            if used:
                continue
            if self._interactions[index]["key"] == key:
                return index
            if self._strict:
                return None
        return None

    @property
    def calls(self) -> int:
        """How many requests the cassette has answered."""
        with self._lock:
            return self._calls

    def remaining(self) -> int:
        """How many recorded interactions have not been used yet."""
        with self._lock:
            return self._used.count(False)


class RecordingTransport(httpx.BaseTransport):
    """Forwards each request to ``inner`` and appends the exchange to a cassette file.

    The format line is written when the file is new or empty; an existing file
    whose first line is not the format line raises ``ValueError``. Secret
    headers (``SECRET_HEADERS``) are never written. The response handed back
    carries the same status, headers and raw body as the one recorded. Lines
    are written in the order requests finish. ``close`` closes ``inner``.
    """

    def __init__(self, inner: httpx.BaseTransport, path: str | os.PathLike[str]) -> None:
        if not isinstance(inner, httpx.BaseTransport):
            raise ValueError("inner must be an httpx.BaseTransport")
        self._inner = inner
        self._path = _path(path)
        self._lock = threading.Lock()
        if self._path.is_file() and self._path.stat().st_size > 0:
            with self._path.open("r", encoding="utf-8", newline="\n") as handle:
                first = handle.readline()
            if first != _format_line():
                raise ValueError(f"{self._path.name}: not a {CASSETTE_FORMAT} file")

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """Send ``request`` through ``inner``, record the exchange, return the response."""
        body = _body(request)
        response = self._inner.handle_request(request)
        try:
            stream = response.stream
            if not isinstance(stream, httpx.SyncByteStream):
                raise ValueError("the inner transport returned a stream that is not synchronous")
            # The stream itself gives the raw bytes on the wire (still encoded), even when
            # the inner transport handed back a response it had already read.
            raw = b"".join(stream)
        finally:
            response.close()
        entry = {
            "request": {
                "method": request.method,
                "url": str(request.url),
                "body_sha256": hashlib.sha256(body).hexdigest(),
                "headers": _request_headers(request),
            },
            "response": {
                "status": response.status_code,
                "headers": _response_headers(response),
                "body_b64": base64.b64encode(raw).decode("ascii"),
            },
        }
        with self._lock:
            fresh = not self._path.is_file() or self._path.stat().st_size == 0
            with self._path.open("a", encoding="utf-8", newline="\n") as handle:
                if fresh:
                    handle.write(_format_line())
                handle.write(_line(entry))
        return httpx.Response(
            response.status_code,
            headers=response.headers.multi_items(),
            content=raw,
            request=request,
            extensions=response.extensions,
        )

    def close(self) -> None:
        """Close the wrapped transport."""
        self._inner.close()
