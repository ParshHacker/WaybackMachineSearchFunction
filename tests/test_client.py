"""Tests of pastsearch/client.py, the small client of a pastsearch server's HTTP API.

Most tests answer with canned envelopes through ``httpx.MockTransport``; the last ones
run the client against the demo server and against a server over a real App and the real
Build 2 functions (no network: every request leaving the process fails the test).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest

from pastsearch import envelope
from pastsearch.client import (
    DEFAULT_BASE_URL,
    ERROR_CLASSES,
    ApiError,
    BadRequestError,
    Client,
    ForbiddenModeError,
    InternalError,
    NotFoundError,
    OfflineError,
    ProtocolError,
    RateLimitedError,
    UnauthorizedError,
    UpstreamRateLimitedError,
    UpstreamTimeoutError,
)
from pastsearch.tools import TOOL_NAMES

TOKEN = "invented-" + "0123456789" * 3  # an invented test value, not a secret
OK_DATA = {"marker": "client_ok"}


class Recorder:
    """A MockTransport handler that records requests and answers with ``respond``."""

    def __init__(self, respond: Callable[[httpx.Request], httpx.Response] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.respond = respond or (lambda request: json_answer(envelope.ok(OK_DATA)))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.respond(request)

    def body(self, index: int = -1) -> Any:
        return json.loads(self.requests[index].content.decode("utf-8"))


def json_answer(
    payload: Any, status: int = 200, headers: dict[str, str] | None = None
) -> httpx.Response:
    return httpx.Response(
        status,
        content=json.dumps(payload).encode("utf-8"),
        headers={"content-type": "application/json", **(headers or {})},
    )


@contextmanager
def client_for(
    recorder: Recorder, *, token: str | None = None, base_url: str = DEFAULT_BASE_URL
) -> Iterator[Client]:
    http = httpx.Client(transport=httpx.MockTransport(recorder))
    try:
        with Client(base_url, token=token, http=http) as client:
            yield client
    finally:
        http.close()


# ------------------------------------------------------------------ requests sent


METHOD_CASES: list[tuple[str, Callable[[Client], Any], dict[str, Any]]] = [
    (
        "search_past",
        lambda c: c.search_past("rain barrels", date_to="2004"),
        {"query": "rain barrels", "date_to": "2004", "limit": 30, "rank_mode": "gated"},
    ),
    (
        "search_past",
        lambda c: c.search_past(
            "rain barrels", "2001", "2004", limit=5, lanes=("local", "arquivo"), rank_mode="brief"
        ),
        {
            "query": "rain barrels",
            "date_from": "2001",
            "date_to": "2004",
            "limit": 5,
            "lanes": ["local", "arquivo"],
            "rank_mode": "brief",
        },
    ),
    ("search", lambda c: c.search("rain barrels"), {"query": "rain barrels", "limit": 20}),
    (
        "fetch",
        lambda c: c.fetch("http://www.example.com/barrels/", when="2004-06"),
        {"url": "http://www.example.com/barrels/", "when": "2004-06", "max_chars": 20000},
    ),
    (
        "history",
        lambda c: c.history("http://www.example.com/barrels/"),
        {"url": "http://www.example.com/barrels/", "limit": 200},
    ),
    (
        "history",
        lambda c: c.history(answer_id="a" + "b" * 26, hit_id="h" + "c" * 16, date_from="2003"),
        {"answer_id": "a" + "b" * 26, "hit_id": "h" + "c" * 16, "date_from": "2003", "limit": 200},
    ),
    (
        "host_as_of",
        lambda c: c.host_as_of("www.example.org", "2004", max_pages=10),
        {"host": "www.example.org", "date_from": "2004", "max_pages": 10},
    ),
    (
        "timeline",
        lambda c: c.timeline("sourdough", "2003", "2006", grain="month"),
        {
            "query": "sourdough",
            "date_from": "2003",
            "date_to": "2006",
            "grain": "month",
            "limit": 500,
        },
    ),
    (
        "trails",
        lambda c: c.trails("a" + "b" * 26, "h" + "c" * 16, limit=3),
        {"answer_id": "a" + "b" * 26, "hit_id": "h" + "c" * 16, "limit": 3},
    ),
    (
        "answer_past",
        lambda c: c.answer_past("How were rain barrels used?", date_to="2004"),
        {"question": "How were rain barrels used?", "date_to": "2004", "limit": 30},
    ),
    (
        "verify_answer",
        lambda c: c.verify_answer({"question": "q", "period": []}),
        {"answer": {"question": "q", "period": []}},
    ),
    ("coverage", lambda c: c.coverage(), {}),
]


@pytest.mark.parametrize(("tool", "invoke", "expected"), METHOD_CASES)
def test_each_method_posts_its_path_and_body_without_none_values(
    tool: str, invoke: Callable[[Client], Any], expected: dict[str, Any]
) -> None:
    recorder = Recorder()
    with client_for(recorder, token=TOKEN) as client:
        env = invoke(client)
    assert env == envelope.ok(OK_DATA)
    [request] = recorder.requests
    assert request.method == "POST"
    assert str(request.url) == f"{DEFAULT_BASE_URL}/v1/{tool}"
    assert recorder.body() == expected
    assert None not in recorder.body().values()
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["content-type"] == "application/json"


def test_every_tool_has_a_method_case() -> None:
    assert {tool for tool, _, _ in METHOD_CASES} == set(TOOL_NAMES)


def test_no_token_sends_no_authorization_header() -> None:
    recorder = Recorder()
    with client_for(recorder) as client:
        client.coverage()
    assert "authorization" not in recorder.requests[0].headers


def test_call_sends_any_tool_and_drops_none() -> None:
    recorder = Recorder()
    with client_for(recorder) as client:
        client.call("search", query="pinhole", limit=None)
    assert recorder.body() == {"query": "pinhole"}


def test_call_refuses_an_unknown_tool_without_sending() -> None:
    recorder = Recorder()
    with client_for(recorder) as client, pytest.raises(ValueError, match="unknown tool"):
        client.call("guide", query="x")
    assert recorder.requests == []


def test_a_value_json_cannot_carry_is_a_value_error_before_sending() -> None:
    recorder = Recorder()
    with client_for(recorder) as client, pytest.raises(ValueError):
        client.call("search", query="x", limit=float("nan"))
    assert recorder.requests == []


def test_lanes_given_as_one_string_is_refused() -> None:
    recorder = Recorder()
    with client_for(recorder) as client, pytest.raises(ValueError, match="lanes"):
        client.search_past("x", date_to="2004", lanes="local")
    assert recorder.requests == []


def test_verify_answer_needs_a_mapping() -> None:
    with client_for(Recorder()) as client, pytest.raises(ValueError):
        client.verify_answer(["not", "an", "answer"])  # type: ignore[arg-type]


def test_a_base_url_with_a_path_prefix_is_kept() -> None:
    recorder = Recorder()
    with client_for(recorder, base_url="https://search.example.org/pastsearch/") as client:
        client.coverage()
    assert str(recorder.requests[0].url) == "https://search.example.org/pastsearch/v1/coverage"


# ------------------------------------------------------------------ errors


@pytest.mark.parametrize("kind", envelope.ERROR_KINDS)
def test_every_error_kind_raises_its_class_with_retry_and_status(kind: str) -> None:
    status = envelope.HTTP_STATUS[kind]
    env = envelope.error(kind, f"message for {kind}", retry_after_s=7)
    recorder = Recorder(lambda request: json_answer(env, status))
    with client_for(recorder) as client, pytest.raises(ApiError) as caught:
        client.coverage()
    exc = caught.value
    assert type(exc) is ERROR_CLASSES[kind]
    assert exc.kind == kind
    assert exc.message == f"message for {kind}"
    assert exc.retry_after_s == 7
    assert exc.status == status
    assert exc.envelope == env
    assert str(exc) == f"{kind}: message for {kind}"


def test_error_classes_cover_the_error_kinds_exactly_and_in_order() -> None:
    assert tuple(ERROR_CLASSES) == envelope.ERROR_KINDS
    classes = list(ERROR_CLASSES.values())
    assert len(set(classes)) == len(classes)
    assert all(issubclass(cls, ApiError) for cls in classes)
    assert ERROR_CLASSES["timeout"] is UpstreamTimeoutError
    assert ERROR_CLASSES["offline"] is OfflineError
    assert issubclass(ProtocolError, InternalError)


def test_retry_after_comes_from_the_header_when_the_envelope_has_none() -> None:
    env = envelope.error("rate_limited", "slow down")
    recorder = Recorder(lambda request: json_answer(env, 429, {"Retry-After": "12"}))
    with client_for(recorder) as client, pytest.raises(RateLimitedError) as caught:
        client.search("x")
    assert caught.value.retry_after_s == 12


def test_no_retry_after_anywhere_gives_none() -> None:
    env = envelope.error("not_found", "no such capture")
    recorder = Recorder(lambda request: json_answer(env, 404))
    with client_for(recorder) as client, pytest.raises(NotFoundError) as caught:
        client.fetch("http://www.example.com/")
    assert caught.value.retry_after_s is None


def test_a_non_json_answer_raises_protocol_error() -> None:
    recorder = Recorder(lambda request: httpx.Response(503, text="Service Unavailable"))
    with client_for(recorder) as client, pytest.raises(ProtocolError) as caught:
        client.coverage()
    assert caught.value.kind == "internal"
    assert caught.value.status == 503


@pytest.mark.parametrize(
    "payload",
    [
        [1, 2, 3],
        {"something": "else"},
        {"ok": False, "data": None, "error": {"kind": "no_such_kind", "message": "x"}},
        {"ok": False, "data": None, "error": "not an object"},
    ],
)
def test_an_answer_of_another_shape_raises_protocol_error(payload: Any) -> None:
    recorder = Recorder(lambda request: json_answer(payload, 500))
    with client_for(recorder) as client, pytest.raises(ProtocolError):
        client.coverage()


def test_connect_error_raises_offline_without_the_address() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect to {request.url}", request=request)

    recorder = Recorder(refuse)
    base = "http://pastsearch-host.example.net:8123"
    with client_for(recorder, base_url=base) as client, pytest.raises(OfflineError) as caught:
        client.search_past("zebra crossings 1999", date_to="1999")
    exc = caught.value
    assert exc.kind == "offline"
    assert exc.status == 0
    for secret in ("example.net", "8123", "pastsearch-host", "zebra"):
        assert secret not in str(exc)
    assert exc.__cause__ is None and exc.__suppress_context__ is True


def test_a_timeout_raises_upstream_timeout_error() -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out reading", request=request)

    with client_for(Recorder(slow)) as client, pytest.raises(UpstreamTimeoutError) as caught:
        client.coverage()
    assert caught.value.kind == "timeout"
    assert "127.0.0.1" not in str(caught.value)


# ------------------------------------------------------------------ construction


@pytest.mark.parametrize(
    "base_url",
    [
        "",
        "127.0.0.1:8000",
        "ftp://www.example.com/",
        "http://",
        "http:///v1",
        "http://www.example.com/?x=1",
        "http://www.example.com/#top",
        "http://user:pw@www.example.com/",
        " http://www.example.com/",
        "http://www.example.com:99999/",
        "http://www.exa mple.com/",
        None,
    ],
)
def test_a_bad_base_url_is_a_value_error(base_url: Any) -> None:
    with pytest.raises(ValueError):
        Client(base_url)


@pytest.mark.parametrize("token", ["", "has space", "x" * 513, "café", 12345])
def test_a_bad_token_is_a_value_error_that_does_not_echo_it(token: Any) -> None:
    with pytest.raises(ValueError) as caught:
        Client(token=token)
    if isinstance(token, str) and token:
        assert token not in str(caught.value)


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), True, "10"])
def test_a_bad_timeout_is_a_value_error(timeout: Any) -> None:
    with pytest.raises(ValueError):
        Client(timeout=timeout)


def test_http_must_be_an_httpx_client() -> None:
    with pytest.raises(ValueError):
        Client(http=object())  # type: ignore[arg-type]


def test_repr_shows_neither_address_nor_token() -> None:
    client = Client("http://pastsearch-host.example.net:8123", token=TOKEN)
    try:
        assert "example.net" not in repr(client) and TOKEN not in repr(client)
    finally:
        client.close()


def test_close_closes_only_a_client_it_made() -> None:
    http = httpx.Client(transport=httpx.MockTransport(Recorder()))
    with Client(http=http):
        pass
    assert not http.is_closed
    http.close()
    own = Client()
    inner = own._http
    own.close()
    own.close()
    assert inner.is_closed
    assert inner.trust_env is False
    assert inner.follow_redirects is False


# ------------------------------------------------------------------ other routes


def test_health_reads_the_envelope() -> None:
    recorder = Recorder(lambda request: json_answer(envelope.ok({"status": "ok"})))
    with client_for(recorder) as client:
        assert client.health()["data"] == {"status": "ok"}
    assert recorder.requests[0].method == "GET"
    assert recorder.requests[0].url.path == "/healthz"


def test_openapi_returns_the_plain_document() -> None:
    doc = {"openapi": "3.1.0", "paths": {}}
    recorder = Recorder(lambda request: json_answer(doc))
    with client_for(recorder) as client:
        assert client.openapi() == doc
    assert recorder.requests[0].url.path == "/v1/openapi.json"


def test_models_returns_the_ids() -> None:
    listing = {
        "object": "list",
        "data": [
            {"id": "pastsearch-extractive", "object": "model", "created": 0, "owned_by": "x"},
            {"id": "pastsearch-librarian", "object": "model", "created": 0, "owned_by": "x"},
        ],
    }
    recorder = Recorder(lambda request: json_answer(listing))
    with client_for(recorder, token=TOKEN) as client:
        assert client.models() == ["pastsearch-extractive", "pastsearch-librarian"]
    assert recorder.requests[0].method == "GET"
    assert recorder.requests[0].url.path == "/v1/models"
    assert recorder.requests[0].headers["authorization"] == f"Bearer {TOKEN}"


def test_models_of_another_shape_is_a_protocol_error() -> None:
    recorder = Recorder(lambda request: json_answer({"object": "list", "data": [{"x": 1}]}))
    with client_for(recorder) as client, pytest.raises(ProtocolError):
        client.models()


COMPLETION = {
    "id": "chatcmpl-" + "0" * 24,
    "object": "chat.completion",
    "created": 0,
    "model": "pastsearch-extractive",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "[1] text"},
            "logprobs": None,
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    "x_pastsearch": envelope.ok({"text": "[1] text"}),
}


def test_chat_sends_the_question_and_the_window_extension() -> None:
    recorder = Recorder(lambda request: json_answer(COMPLETION))
    with client_for(recorder) as client:
        result = client.chat("How did people keep a sourdough starter alive?", date_from="2003")
    assert result == COMPLETION
    request = recorder.requests[0]
    assert request.method == "POST" and request.url.path == "/v1/chat/completions"
    assert recorder.body() == {
        "model": "pastsearch-extractive",
        "messages": [{"role": "user", "content": "How did people keep a sourdough starter alive?"}],
        "stream": False,
        "pastsearch": {"date_from": "2003"},
    }


def test_chat_without_a_window_sends_no_extension() -> None:
    recorder = Recorder(lambda request: json_answer(COMPLETION))
    with client_for(recorder) as client:
        client.chat("q", model="pastsearch-librarian")
    assert "pastsearch" not in recorder.body()
    assert recorder.body()["model"] == "pastsearch-librarian"


def test_an_openai_shaped_error_raises_its_class() -> None:
    env = envelope.error(
        "upstream_rate_limited", "the Archive asked for a pause", retry_after_s=900
    )
    body = {
        "error": {
            "message": "the Archive asked for a pause",
            "type": "upstream_rate_limited",
            "param": None,
            "code": "upstream_rate_limited",
        },
        "x_pastsearch": env,
    }
    recorder = Recorder(lambda request: json_answer(body, 429, {"Retry-After": "900"}))
    with client_for(recorder) as client, pytest.raises(UpstreamRateLimitedError) as caught:
        client.chat("q", date_to="2004")
    assert caught.value.retry_after_s == 900
    assert caught.value.status == 429
    assert caught.value.envelope == env


def test_an_openai_unauthorized_error_without_envelope() -> None:
    body = {"error": {"message": "the token is not valid", "type": "unauthorized"}}
    recorder = Recorder(lambda request: json_answer(body, 401))
    with client_for(recorder) as client, pytest.raises(UnauthorizedError) as caught:
        client.models()
    assert caught.value.envelope is None and caught.value.retry_after_s is None


def test_a_chat_answer_that_is_not_a_completion_is_a_protocol_error() -> None:
    recorder = Recorder(lambda request: json_answer({"object": "list", "data": []}))
    with client_for(recorder) as client, pytest.raises(ProtocolError):
        client.chat("q")


def test_an_error_envelope_from_a_plain_route_raises() -> None:
    env = envelope.error("not_found", "there is no such route")
    recorder = Recorder(lambda request: json_answer(env, 404))
    with client_for(recorder) as client, pytest.raises(NotFoundError):
        client.openapi()


def test_a_405_envelope_raises_bad_request() -> None:
    env = envelope.error("bad_request", "this route does not accept that method")
    recorder = Recorder(lambda request: json_answer(env, 405, {"Allow": "POST"}))
    with client_for(recorder) as client, pytest.raises(BadRequestError) as caught:
        client.coverage()
    assert caught.value.status == 405


# ------------------------------------------------------------------ against real servers


def test_against_the_demo_search_past_has_hits_and_chat_completes() -> None:
    mock = pytest.importorskip("pastsearch.mock")
    from starlette.testclient import TestClient

    demo = mock.build_demo(mode="shared", plans=mock.UNLIMITED_PLANS)
    try:
        with TestClient(demo.asgi, base_url=DEFAULT_BASE_URL) as http:
            client = Client(http=http)
            env = client.search_past("rain barrels", date_to="2004")
            assert env["ok"] is True and env["data"]["hits"]
            assert client.health()["data"] == {"status": "ok"}
            assert "pastsearch-extractive" in client.models()
            completion = client.chat(
                "How did people keep a sourdough starter alive?",
                date_from="2003",
                date_to="2006",
            )
            assert completion["choices"][0]["message"]["content"]
            assert completion["x_pastsearch"]["ok"] is True
            with pytest.raises(ForbiddenModeError):
                client.host_as_of("www.example.com", "2004")
            with pytest.raises(BadRequestError):
                client.search_past("rain barrels")
    finally:
        demo.close()
