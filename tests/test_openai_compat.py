"""The OpenAI-compatible endpoint (pastsearch/openai_compat.py): models, chat, streaming, errors.

Every test is offline: the App's Net sends to an httpx.MockTransport around a
FakeServer, and the clocks are fake. The stand-ins of tests/trackc_standins.py
play Build 2, except in the tests at the end, which call the real Build 2
functions (tools.BUILD2) over a temporary store with no network at all.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
import threading
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.testclient import TestClient

from pastsearch import envelope, tools
from pastsearch.httpsec import (
    CROSS_SITE_MESSAGE,
    Gate,
    GateRefusal,
    SecurityHeadersMiddleware,
    ServerSettings,
    envelope_response,
)
from pastsearch.models import Page
from pastsearch.net import Offline, RateLimited
from pastsearch.openai_compat import (
    ACCEPTED_IGNORED,
    ANSWER_BUDGET_MESSAGE,
    ANSWER_CALLS_MESSAGE,
    CHUNK_CHARS,
    EXTRACTIVE_MODEL_ID,
    LIBRARIAN_MODEL_ID,
    MAX_MESSAGES,
    MAX_TOOL_CALLS_PER_ANSWER,
    BlockingToolCaller,
    ChatAnswer,
    ChatMessage,
    ChatModel,
    ChatRequest,
    ModelRegistry,
    ToolCaller,
    chunks,
    completion,
    default_models,
    extractive_answerer,
    openai_error,
    parse_chat_request,
    routes,
    split_content,
)
from tests.helpers import FakeClock, FakeServer
from tests.trackc_standins import (
    OPERATOR_TOKEN,
    Plan,
    Rig,
    make_app,
    make_keystore,
    make_rig,
    open_responder,
)

CHAT = "/v1/chat/completions"
MODELS = "/v1/models"
SHARED = {"X-Forwarded-For": "203.0.113.9"}  # a forwarding header makes any request shared
LOCAL = {"Authorization": f"Bearer {OPERATOR_TOKEN}"}  # the operator's token gives local mode
WINDOW_2005 = {"date_from": "2005", "date_to": "2005"}
ID_RE = re.compile(r"^chatcmpl-[0-9a-f]{24}$")


# ------------------------------------------------------------------ helpers


def chat_body(question: str = "zebra crossings", **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": EXTRACTIVE_MODEL_ID,
        "messages": [{"role": "user", "content": question}],
    }
    body.update(extra)
    return body


def build(
    rig: Rig,
    *,
    settings: ServerSettings | None = None,
    models: ModelRegistry | None = None,
    extra: tuple[Route, ...] = (),
) -> Starlette:
    """A Starlette app of routes(...) plus extra routes, under SecurityHeadersMiddleware."""
    settings = settings or ServerSettings()
    gate = Gate(rig.app.cfg, rig.keystore)
    models = models if models is not None else default_models(settings)
    return Starlette(
        routes=[*routes(rig.runner, gate, settings, models), *extra],
        middleware=[Middleware(SecurityHeadersMiddleware)],
    )


def side_routes(rig: Rig) -> tuple[Route, ...]:
    """/healthz and an anonymous-friendly /v1/coverage, for the starvation test."""
    gate = Gate(rig.app.cfg, rig.keystore)

    async def healthz(request: Request) -> Response:
        return envelope_response(envelope.ok({"status": "ok"}))

    async def coverage(request: Request) -> Response:
        try:
            caller = await gate.admit(request.scope, "/v1/coverage")
        except GateRefusal as refusal:
            return refusal.response()
        outcome = await rig.runner.call(
            "coverage", {}, mode=caller.mode, deadline_s=30.0, caller_key=caller.key
        )
        return envelope_response(outcome.envelope)

    return (
        Route("/healthz", healthz, methods=["GET"]),
        Route("/v1/coverage", coverage, methods=["GET"]),
    )


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    """A rig with a local configuration: the operator token gives local, SHARED gives shared."""
    made = make_rig(tmp_path, mode="local", respond=open_responder())
    try:
        yield made
    finally:
        made.close()


@pytest.fixture
def shared_rig(tmp_path: Path) -> Iterator[Rig]:
    made = make_rig(tmp_path / "shared", mode="shared")
    try:
        yield made
    finally:
        made.close()


def calls_named(rig: Rig, name: str) -> list[Any]:
    return [c for c in rig.standins.calls if c.name == name]


def events(text: str) -> list[str]:
    """The data lines of a server-sent event stream, in order."""
    out = []
    for block in text.split("\n\n"):
        if block:
            assert block.startswith("data: "), block
            out.append(block[len("data: ") :])
    assert text.endswith("\n\n")
    return out


def assert_openai_error(response: httpx.Response, status: int, kind: str) -> dict[str, Any]:
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"error", "x_pastsearch"}
    assert body["error"]["type"] == kind
    assert body["error"]["code"] == kind
    assert body["error"]["param"] is None
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    assert body["x_pastsearch"]["ok"] is False
    assert body["x_pastsearch"]["error"]["kind"] == kind
    return body


class HoldEvent(threading.Event):
    """An event that says when someone has started to wait on it."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()

    def wait(self, timeout: float | None = None) -> bool:
        self.entered.set()
        return super().wait(timeout)


# ------------------------------------------------------------------- models


def test_models_lists_the_extractive_model_in_both_modes(rig: Rig) -> None:
    with TestClient(build(rig)) as client:
        local = client.get(MODELS, headers=LOCAL)
        shared = client.get(MODELS, headers=SHARED)
    for response in (local, shared):
        assert response.status_code == 200
        assert response.json() == {
            "object": "list",
            "data": [
                {
                    "id": EXTRACTIVE_MODEL_ID,
                    "object": "model",
                    "created": 0,
                    "owned_by": "pastsearch",
                }
            ],
        }
        assert response.headers["x-content-type-options"] == "nosniff"


def test_models_and_chat_follow_the_extractive_modes_setting(rig: Rig) -> None:
    settings = ServerSettings(openai_extractive_modes=("local",))
    with TestClient(build(rig, settings=settings)) as client:
        shared = client.get(MODELS, headers=SHARED)
        local = client.get(MODELS, headers=LOCAL)
        refused = client.post(CHAT, json=chat_body(pastsearch=WINDOW_2005), headers=SHARED)
        served = client.post(CHAT, json=chat_body(pastsearch=WINDOW_2005), headers=LOCAL)
    assert shared.json() == {"object": "list", "data": []}
    assert [m["id"] for m in local.json()["data"]] == [EXTRACTIVE_MODEL_ID]
    body = assert_openai_error(refused, 404, "not_found")
    assert body["error"]["message"] == "that model is not served here in this mode"
    assert served.status_code == 200
    assert calls_named(rig, "extractive_answer")[0].args[4] == "local"


def test_models_refuses_a_query_parameter(rig: Rig) -> None:
    with TestClient(build(rig)) as client:
        response = client.get(MODELS, params={"x": "1"}, headers=SHARED)
    assert_openai_error(response, 400, "bad_request")


def test_default_models_is_empty_when_switched_off() -> None:
    assert default_models(ServerSettings(openai_extractive_modes=())).ids("shared") == []
    assert default_models(ServerSettings(openai_extractive_modes=())).ids("local") == []
    models = default_models(ServerSettings())
    assert models.ids("shared") == [EXTRACTIVE_MODEL_ID]
    assert models.ids("local") == [EXTRACTIVE_MODEL_ID]
    assert models.get(EXTRACTIVE_MODEL_ID, "shared") is not None


# --------------------------------------------------------------------- chat


def test_chat_answers_with_the_extractive_answer(shared_rig: Rig) -> None:
    rig = shared_rig
    with TestClient(build(rig)) as client:
        response = client.post(CHAT, json=chat_body(pastsearch=WINDOW_2005))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert ID_RE.fullmatch(body["id"])
    assert body["object"] == "chat.completion"
    assert body["created"] == int(rig.clock())
    assert body["model"] == EXTRACTIVE_MODEL_ID
    assert body["usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    (choice,) = body["choices"]
    assert choice["index"] == 0 and choice["finish_reason"] == "stop" and choice["logprobs"] is None
    assert choice["message"]["role"] == "assistant"
    content = choice["message"]["content"]

    env = body["x_pastsearch"]
    assert env["ok"] is True and env["request"]["tool"] == "answer_past"
    assert list(env["data"]) == ["answer", "text", "validation"]
    assert content == env["data"]["text"]
    lines = content.splitlines()
    assert any(line.startswith('[1] "') for line in lines)
    assert any(line.startswith('[2] "') for line in lines)
    assert "Period asked about: 2005 to 2005." in content  # coverage.render_coverage
    assert content.index("[1]") < content.index("Searched:")

    (call,) = calls_named(rig, "extractive_answer")
    assert call.args[1:] == ("zebra crossings", "2005", "2005", "shared")
    assert call.kwargs == {"limit": 30}
    assert call.thread.startswith("pastsearch-tool")


def test_chat_without_the_extension_uses_the_default_period(shared_rig: Rig) -> None:
    rig = shared_rig
    with TestClient(build(rig)) as client:
        response = client.post(CHAT, json=chat_body("zebra crossings in 2005"))
    assert response.status_code == 200
    env = response.json()["x_pastsearch"]
    (call,) = calls_named(rig, "extractive_answer")
    # The question is never read for dates: the FakeClock's year ends the period.
    assert call.args[1:] == ("zebra crossings in 2005", None, "2026", "shared")
    assert env["warnings"] == [
        "no period was given, so the period is everything up to the end of 2026"
    ]


def test_chat_takes_the_question_from_text_parts_and_the_extension_limit(shared_rig: Rig) -> None:
    rig = shared_rig
    body = {
        "model": EXTRACTIVE_MODEL_ID,
        "messages": [
            {"role": "system", "content": "be brief"},
            {"role": "assistant", "content": None},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "  zebra"},
                    {"type": "text", "text": "crossings  "},
                ],
            },
        ],
        "temperature": 0.2,
        "max_tokens": 5,
        "n": 1,
        "response_format": {"type": "text"},
        "pastsearch": {"date_from": "2004", "date_to": "2005-06", "limit": 7},
    }
    with TestClient(build(rig)) as client:
        response = client.post(CHAT, json=body)
    assert response.status_code == 200
    (call,) = calls_named(rig, "extractive_answer")
    assert call.args[1:] == ("zebra\ncrossings", "2004", "2005-06", "shared")
    assert call.kwargs == {"limit": 7}


def test_chat_streams_the_same_answer(shared_rig: Rig) -> None:
    rig = shared_rig
    with TestClient(build(rig)) as client:
        plain = client.post(CHAT, json=chat_body(pastsearch=WINDOW_2005)).json()
        streamed = client.post(CHAT, json=chat_body(pastsearch=WINDOW_2005, stream=True))
        with_usage = client.post(
            CHAT,
            json=chat_body(
                pastsearch=WINDOW_2005, stream=True, stream_options={"include_usage": True}
            ),
        )
    content = plain["choices"][0]["message"]["content"]
    assert content

    assert streamed.status_code == 200
    assert streamed.headers["content-type"].startswith("text/event-stream")
    assert streamed.headers["cache-control"] == "no-store"
    items = events(streamed.text)
    assert items[-1] == "[DONE]"
    parsed = [json.loads(item) for item in items[:-1]]
    first, *pieces, stop = parsed
    assert first["object"] == "chat.completion.chunk"
    assert ID_RE.fullmatch(first["id"]) and first["model"] == EXTRACTIVE_MODEL_ID
    assert first["created"] == int(rig.clock())
    assert first["choices"] == [
        {
            "index": 0,
            "delta": {"role": "assistant", "content": ""},
            "logprobs": None,
            "finish_reason": None,
        }
    ]
    assert "".join(p["choices"][0]["delta"]["content"] for p in pieces) == content
    assert all(p["choices"][0]["finish_reason"] is None for p in pieces)
    assert all(p["id"] == first["id"] for p in parsed)
    assert stop["choices"] == [{"index": 0, "delta": {}, "logprobs": None, "finish_reason": "stop"}]
    assert stop["x_pastsearch"]["ok"] is True
    assert stop["x_pastsearch"]["data"]["text"] == content
    assert all("usage" not in p for p in parsed)

    items = events(with_usage.text)
    assert items[-1] == "[DONE]"
    usage = json.loads(items[-2])
    assert usage["choices"] == [] and usage["object"] == "chat.completion.chunk"
    assert usage["usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    assert "x_pastsearch" in json.loads(items[-3])


LONG_QUESTION = "z" * 501


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (chat_body(colour="blue"), "unknown field colour"),
        (chat_body(n=2), "only n = 1 is supported"),
        (
            {
                "model": EXTRACTIVE_MODEL_ID,
                "messages": [
                    {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}
                ],
            },
            "only text content is supported",
        ),
        (
            {
                "model": EXTRACTIVE_MODEL_ID,
                "messages": [
                    {"role": "user", "content": "zebra"},
                    {"role": "assistant", "content": "ok"},
                ],
            },
            "the last message must come from the user",
        ),
        (chat_body("   "), "the last user message is empty"),
        (chat_body(LONG_QUESTION), None),
        (chat_body(pastsearch={"window": "2005"}), "unknown field pastsearch.window"),
        ([1, 2], "the request body must be a JSON object"),
    ],
)
def test_chat_refuses_bad_requests_in_openai_shape(
    shared_rig: Rig, body: Any, message: str | None
) -> None:
    with TestClient(build(shared_rig)) as client:
        response = client.post(CHAT, json=body)
    out = assert_openai_error(response, 400, "bad_request")
    if message is not None:
        assert out["error"]["message"] == message
    else:  # the question's length is answer_past's check
        assert out["x_pastsearch"]["request"]["tool"] == "answer_past"
        assert calls_named(shared_rig, "extractive_answer") == []
    assert "zzzzzzzz" not in response.text


def test_chat_refuses_a_query_string_and_a_body_that_is_not_json(shared_rig: Rig) -> None:
    with TestClient(build(shared_rig)) as client:
        query = client.post(CHAT, params={"model": "x"}, json=chat_body())
        not_json = client.post(
            CHAT, content=b"{not json", headers={"content-type": "application/json"}
        )
        wrong_type = client.post(CHAT, content=b"{}", headers={"content-type": "text/plain"})
        get = client.get(CHAT)
    for response in (query, not_json, wrong_type):
        assert_openai_error(response, 400, "bad_request")
    assert get.status_code == 405
    assert calls_named(shared_rig, "extractive_answer") == []


def test_unknown_model_is_404(shared_rig: Rig) -> None:
    with TestClient(build(shared_rig)) as client:
        response = client.post(CHAT, json={**chat_body(), "model": "gpt-elsewhere"})
    assert_openai_error(response, 404, "not_found")
    assert shared_rig.standins.calls == []


def test_tool_failures_keep_their_kind_status_and_retry_after(tmp_path: Path) -> None:
    plan = Plan(fail={"extractive_answer": Offline("x")})
    rig = make_rig(tmp_path, plan=plan)
    try:
        with TestClient(build(rig)) as client:
            offline = client.post(CHAT, json=chat_body(pastsearch=WINDOW_2005))
            plan.fail["extractive_answer"] = RateLimited("slow down", retry_after=60)
            limited = client.post(CHAT, json=chat_body(pastsearch=WINDOW_2005))
    finally:
        rig.close()
    assert_openai_error(offline, 503, "offline")
    assert "retry-after" not in offline.headers
    body = assert_openai_error(limited, 429, "upstream_rate_limited")
    assert limited.headers["retry-after"] == "60"
    assert body["x_pastsearch"]["error"]["retry_after_s"] == 60


def test_withheld_answer_is_500(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, plan=Plan(report_ok=False))
    try:
        with TestClient(build(rig)) as client:
            response = client.post(CHAT, json=chat_body(pastsearch=WINDOW_2005))
    finally:
        rig.close()
    body = assert_openai_error(response, 500, "internal")
    assert body["error"]["message"] == tools.WITHHELD_MESSAGE


def test_invalid_token_is_401_and_the_plan_limit_is_429(tmp_path: Path) -> None:
    plans = {
        "anonymous": {"per_minute": 1, "per_day": 0},
        "free": {"per_minute": 0, "per_day": 0},
        "operator": {"per_minute": 0, "per_day": 0},
    }
    rig = make_rig(tmp_path, plans=plans)
    try:
        with TestClient(build(rig)) as client:
            bad = client.post(
                CHAT, json=chat_body(), headers={"Authorization": "Bearer not-a-real-token"}
            )
            first = client.post(CHAT, json=chat_body(pastsearch=WINDOW_2005))
            second = client.post(CHAT, json=chat_body(pastsearch=WINDOW_2005))
            models = client.get(MODELS)
    finally:
        rig.close()
    assert_openai_error(bad, 401, "unauthorized")
    assert bad.headers["www-authenticate"] == 'Bearer realm="pastsearch"'
    assert "not-a-real-token" not in bad.text
    assert first.status_code == 200
    assert_openai_error(second, 429, "rate_limited")
    assert int(second.headers["retry-after"]) >= 1
    assert_openai_error(models, 429, "rate_limited")


def test_cross_site_browser_request_is_refused_in_local_mode(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, mode="local", operator_token=None)
    try:
        app = build(rig)
        with TestClient(
            app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)
        ) as client:
            own = client.post(CHAT, json=chat_body(pastsearch=WINDOW_2005))
            foreign = client.post(
                CHAT,
                json=chat_body(pastsearch=WINDOW_2005),
                headers={"Sec-Fetch-Site": "cross-site"},
            )
    finally:
        rig.close()
    assert own.status_code == 200
    assert own.json()["x_pastsearch"]["request"]["mode"] == "local"
    body = assert_openai_error(foreign, 403, "forbidden_mode")
    assert body["error"]["message"] == CROSS_SITE_MESSAGE


# --------------------------------------------------------- the model hook


def test_a_registered_model_is_served_in_its_modes_on_an_answerer_thread(rig: Rig) -> None:
    seen: dict[str, Any] = {}

    def guide(request: ChatRequest, tools_: ToolCaller) -> ChatAnswer:
        seen["thread"] = threading.current_thread().name
        seen["request"] = request
        env = tools_.call("search_past", {"query": "zebra", "date_from": "2005"})
        return ChatAnswer(f"found {len(env['data']['hits'])} pages", env, tokens_in=3, tokens_out=4)

    models = default_models(ServerSettings())
    models.register(ChatModel("test-guide", frozenset({"local"}), answer=guide))
    with pytest.raises(ValueError):
        models.register(ChatModel("test-guide", frozenset({"local"}), answer=guide))
    body = {**chat_body("rain barrels"), "model": "test-guide"}
    with TestClient(build(rig, models=models)) as client:
        loop_thread = client.portal.call(lambda: threading.current_thread().name)
        local_list = client.get(MODELS, headers=LOCAL).json()
        shared_list = client.get(MODELS, headers=SHARED).json()
        refused = client.post(CHAT, json=body, headers=SHARED)
        served = client.post(CHAT, json=body, headers=LOCAL)
    assert [m["id"] for m in local_list["data"]] == [EXTRACTIVE_MODEL_ID, "test-guide"]
    assert [m["id"] for m in shared_list["data"]] == [EXTRACTIVE_MODEL_ID]
    assert_openai_error(refused, 404, "not_found")
    assert served.status_code == 200
    out = served.json()
    assert out["choices"][0]["message"]["content"] == "found 4 pages"  # 3 hits + the local-only one
    assert out["usage"] == {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
    assert out["x_pastsearch"]["request"]["tool"] == "search_past"
    assert seen["thread"].startswith("pastsearch-answer")
    assert seen["thread"] != loop_thread
    (call,) = calls_named(rig, "search_past")
    assert call.thread.startswith("pastsearch-tool")
    assert call.args[6] == "local"
    assert seen["request"].mode == "local" and seen["request"].question == "rain barrels"
    assert seen["request"].messages == (ChatMessage("user", "rain barrels"),)


def test_one_chat_answer_shares_one_budget_of_archive_requests(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, plan=Plan(archive_requests=3))  # 4 Archive requests a shared fetch
    envs: list[dict[str, Any]] = []

    def fetcher(request: ChatRequest, tools_: ToolCaller) -> ChatAnswer:
        for _ in range(3):
            envs.append(tools_.call("fetch", {"url": "https://www.example.com/zebra-2005.html"}))
        return ChatAnswer("fetched", envs[0])

    models = ModelRegistry()
    models.register(ChatModel("test-fetcher", frozenset({"shared"}), answer=fetcher))
    try:
        assert rig.app.cfg.per_answer_cap == 6
        with TestClient(build(rig, models=models)) as client:
            response = client.post(CHAT, json={**chat_body(), "model": "test-fetcher"})
        assert response.status_code == 200
        assert envs[0]["ok"] is True
        assert envs[1]["ok"] is False and envs[1]["error"]["kind"] == "cap_exceeded"
        assert envs[2]["ok"] is False and envs[2]["error"]["kind"] == "cap_exceeded"
        assert envs[2]["error"]["message"] == ANSWER_BUDGET_MESSAGE
        assert len(calls_named(rig, "fetch")) == 2
        assert rig.server.calls == 6
        usage = rig.keystore.usage_report("2026-03")
        (row,) = [r for r in usage if r["route"] == CHAT]
        assert row["upstream_requests"] == 6
        assert row["results"] == 1
    finally:
        rig.close()


def test_one_chat_answer_makes_at_most_twelve_tool_calls(shared_rig: Rig) -> None:
    rig = shared_rig
    envs: list[dict[str, Any]] = []

    def looper(request: ChatRequest, tools_: ToolCaller) -> ChatAnswer:
        for _ in range(MAX_TOOL_CALLS_PER_ANSWER + 3):
            envs.append(tools_.call("coverage", {}))
        return ChatAnswer("looped", envs[0])

    models = ModelRegistry()
    models.register(ChatModel("test-looper", frozenset({"shared", "local"}), answer=looper))
    with TestClient(build(rig, models=models)) as client:
        response = client.post(CHAT, json={**chat_body(), "model": "test-looper"})
    assert response.status_code == 200
    assert all(env["ok"] for env in envs[:MAX_TOOL_CALLS_PER_ANSWER])
    for env in envs[MAX_TOOL_CALLS_PER_ANSWER:]:
        assert env["error"]["kind"] == "cap_exceeded"
        assert env["error"]["message"] == ANSWER_CALLS_MESSAGE
    assert len(calls_named(rig, "lanes_of")) == MAX_TOOL_CALLS_PER_ANSWER


# ------------------------------------------------------ answerer threads


def test_answerers_do_not_starve_the_server(shared_rig: Rig) -> None:
    rig = shared_rig
    release = threading.Event()
    started = threading.Semaphore(0)

    def holder(request: ChatRequest, tools_: ToolCaller) -> ChatAnswer:
        started.release()
        release.wait(10)
        return ChatAnswer("held", envelope.ok({"held": True}))

    models = ModelRegistry()
    models.register(ChatModel("test-holder", frozenset({"shared"}), answer=holder))
    body = {**chat_body(), "model": "test-holder"}
    held: list[httpx.Response] = []
    with TestClient(build(rig, models=models, extra=side_routes(rig))) as client:

        def send() -> None:
            held.append(client.post(CHAT, json=body))

        threads = [threading.Thread(target=send) for _ in range(tools.ANSWERER_THREADS)]
        try:
            for thread in threads:
                thread.start()
            for _ in threads:
                assert started.acquire(timeout=10)
            busy = client.post(CHAT, json=body)
            health = client.get("/healthz")
            coverage = client.get("/v1/coverage")
        finally:
            release.set()
            for thread in threads:
                thread.join(10)
    out = assert_openai_error(busy, 429, "rate_limited")
    assert busy.headers["retry-after"] == "1"
    assert out["error"]["message"] == tools.BUSY_MESSAGE
    assert health.status_code == 200
    assert coverage.status_code == 200 and coverage.json()["ok"] is True
    assert len(held) == tools.ANSWERER_THREADS
    assert all(r.status_code == 200 for r in held)


def test_an_answerer_that_raises_gives_500_without_its_text(
    shared_rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(request: ChatRequest, tools_: ToolCaller) -> ChatAnswer:
        raise RuntimeError("secret quartz")

    def wrong(request: ChatRequest, tools_: ToolCaller) -> ChatAnswer:
        raise ValueError("secret quartz in a value error")

    models = ModelRegistry()
    models.register(ChatModel("test-broken", frozenset({"shared"}), answer=broken))
    models.register(ChatModel("test-wrong", frozenset({"shared"}), answer=wrong))
    caplog.set_level(logging.DEBUG)
    with TestClient(build(shared_rig, models=models)) as client:
        first = client.post(CHAT, json={**chat_body(), "model": "test-broken"})
        second = client.post(CHAT, json={**chat_body(), "model": "test-wrong"})
    for response in (first, second):
        assert_openai_error(response, 500, "internal")
        assert "quartz" not in response.text
    assert "quartz" not in caplog.text
    assert "RuntimeError" in caplog.text


def test_the_caller_key_reaches_the_runner(tmp_path: Path) -> None:
    hold = HoldEvent()
    rig = make_rig(tmp_path, plan=Plan(block=hold), caller_concurrency=1)
    first: list[httpx.Response] = []
    try:
        with TestClient(build(rig)) as client:
            thread = threading.Thread(
                target=lambda: first.append(
                    client.post(CHAT, json=chat_body(pastsearch=WINDOW_2005))
                )
            )
            try:
                thread.start()
                assert hold.entered.wait(10)
                second = client.post(CHAT, json=chat_body(pastsearch=WINDOW_2005))
            finally:
                hold.set()
                thread.join(10)
    finally:
        rig.close()
    body = assert_openai_error(second, 429, "rate_limited")
    assert body["x_pastsearch"]["error"]["message"] == tools.CALLER_BUSY_MESSAGE
    assert first[0].status_code == 200


def test_chat_is_metered_once_with_the_results_of_answer_past(
    shared_rig: Rig, tmp_path: Path
) -> None:
    rig = shared_rig
    with TestClient(build(rig)) as client:
        ok = client.post(CHAT, json=chat_body("zebra quartz", pastsearch=WINDOW_2005)).json()
        client.post(CHAT, json=chat_body(colour="blue"))  # refused after the gate: metered, 0
        client.get(MODELS)
    answer = ok["x_pastsearch"]["data"]["answer"]
    expected = len(answer["period"]) + len(answer["later_copies"])
    assert expected == 3
    rows = {r["route"]: r for r in rig.keystore.usage_report("2026-03")}
    assert rows[CHAT]["calls"] == 2
    assert rows[CHAT]["results"] == expected
    assert rows[CHAT]["upstream_requests"] == 0
    assert rows[MODELS]["calls"] == 1 and rows[MODELS]["results"] == 1
    files = list((tmp_path / "shared").glob("keys-test.db*"))
    assert files
    for file in files:
        assert b"quartz" not in file.read_bytes()


# ------------------------------------------------- BlockingToolCaller alone


def test_blocking_tool_caller_gives_each_call_what_is_left_of_the_deadline(
    shared_rig: Rig,
) -> None:
    clock = FakeClock()
    caller = BlockingToolCaller(shared_rig.runner, "shared", 30.0, {}, clock=clock)
    first = caller.call("coverage", {})
    assert first["ok"] is True
    clock.advance(31)
    late = caller.call("coverage", {})
    assert late["error"]["kind"] == "timeout"
    assert late["error"]["message"] == "the request did not finish within 30 s"
    assert caller.calls == 1
    assert len(calls_named(shared_rig, "lanes_of")) == 1


def test_blocking_tool_caller_passes_unknown_tools_and_bad_arguments_to_the_runner(
    shared_rig: Rig,
) -> None:
    caller = BlockingToolCaller(shared_rig.runner, "shared", 30.0, {})
    unknown = caller.call("no_such_tool", {})
    assert unknown["error"]["kind"] == "bad_request"
    assert unknown["error"]["message"] == "unknown tool"
    bad = caller.call("search_past", {"query": "zebra"})
    assert bad["error"]["kind"] == "bad_request"
    shared_only = caller.call("host_as_of", {"host": "www.example.com", "date_from": "2005"})
    assert shared_only["error"]["kind"] == "forbidden_mode"
    assert caller.calls == 3 and caller.results == 0 and caller.upstream_requests == 0


def test_blocking_tool_caller_passes_tags_and_counts_results(shared_rig: Rig) -> None:
    seen: list[Mapping[str, str]] = []
    original = shared_rig.standins.retrieval()

    def spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append(dict(tools.current_tags()))
        return original.search(*args, **kwargs)

    runner = tools.ToolRunner(
        shared_rig.app, shared_rig.registry, dataclasses.replace(original, search=spy)
    )
    try:
        caller = BlockingToolCaller(
            runner, "shared", 30.0, {"demo_fault": "timeout"}, caller_key="a1"
        )
        env = caller.call("search", {"query": "zebra"})
        plain = BlockingToolCaller(runner, "shared", 30.0, {}).call("search", {"query": "zebra"})
    finally:
        runner.close()
    assert env["ok"] is True and plain["ok"] is True
    assert seen == [{"demo_fault": "timeout"}, {}]
    assert caller.results == len(env["data"]["hits"]) == 3
    assert caller.calls == 1 and caller.upstream_requests == 0


@pytest.mark.parametrize(
    ("mode", "deadline"),
    [
        ("public", 1.0),
        ("shared", 0.0),
        ("shared", -1.0),
        ("shared", float("inf")),
        ("shared", True),
    ],
)
def test_blocking_tool_caller_refuses_bad_arguments(
    shared_rig: Rig, mode: str, deadline: Any
) -> None:
    with pytest.raises(ValueError):
        BlockingToolCaller(shared_rig.runner, mode, deadline, {})


# ---------------------------------------------------- parse_chat_request


def test_parse_chat_request_reads_every_part() -> None:
    body = {
        "model": "m",
        "messages": [
            {"role": "developer", "content": "rules", "name": "x"},
            {"role": "tool", "content": "result", "tool_call_id": "c1"},
            {"role": "user", "content": "  rain barrels  "},
        ],
        "stream": True,
        "stream_options": {"include_usage": True},
        "pastsearch": {"date_from": "1999", "limit": 5},
        **{key: None for key in ACCEPTED_IGNORED},
    }
    request = parse_chat_request(body, "local")
    assert request == ChatRequest(
        model="m",
        messages=(
            ChatMessage("developer", "rules"),
            ChatMessage("tool", "result"),
            ChatMessage("user", "  rain barrels  "),
        ),
        question="rain barrels",
        window_args={"date_from": "1999", "limit": 5},
        stream=True,
        include_usage=True,
        mode="local",
    )
    plain = parse_chat_request(
        {"model": "m", "messages": [{"role": "user", "content": "x"}], "stream": None}, "shared"
    )
    assert plain.stream is False and plain.include_usage is False and plain.window_args == {}
    assert parse_chat_request({**body, "pastsearch": None}, "shared").window_args == {}


GOOD = {"model": "m", "messages": [{"role": "user", "content": "x"}]}


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("text", "the request body must be a JSON object"),
        ({**GOOD, "zebra crossings 1999": 1}, "unknown field"),
        ({**GOOD, "n": True}, "only n = 1 is supported"),
        ({**GOOD, "n": 1.0}, "only n = 1 is supported"),
        ({**GOOD, "response_format": {"type": "json_object"}}, "only text responses are supported"),
        ({"messages": GOOD["messages"]}, "model is required"),
        ({**GOOD, "model": ""}, "model is required"),
        ({**GOOD, "model": 3}, "model is required"),
        ({"model": "m", "messages": []}, "messages must be a list of 1 to 200 messages"),
        ({"model": "m", "messages": "x"}, "messages must be a list of 1 to 200 messages"),
        ({"model": "m", "messages": ["x"]}, "messages must be a list of 1 to 200 messages"),
        (
            {"model": "m", "messages": [{"role": "user", "content": "x"}] * (MAX_MESSAGES + 1)},
            "messages must be a list of 1 to 200 messages",
        ),
        (
            {"model": "m", "messages": [{"role": "robot", "content": "x"}]},
            "a message has an unknown role",
        ),
        ({"model": "m", "messages": [{"content": "x"}]}, "a message has an unknown role"),
        (
            {"model": "m", "messages": [{"role": "user", "content": 5}]},
            "only text content is supported",
        ),
        (
            {
                "model": "m",
                "messages": [{"role": "user", "content": [{"type": "text", "text": 5}]}],
            },
            "only text content is supported",
        ),
        (
            {"model": "m", "messages": [{"role": "user", "content": None}]},
            "the last user message is empty",
        ),
        ({**GOOD, "stream": "yes"}, "stream must be true or false"),
        (
            {**GOOD, "stream_options": {"include_usage": 1}},
            'stream_options must be {"include_usage": true or false}',
        ),
        (
            {**GOOD, "stream_options": {"include_usage": True, "x": 1}},
            'stream_options must be {"include_usage": true or false}',
        ),
        ({**GOOD, "stream_options": []}, 'stream_options must be {"include_usage": true or false}'),
        ({**GOOD, "pastsearch": "2005"}, "pastsearch must be an object"),
        ({**GOOD, "pastsearch": {"zebra crossings 1999": 1}}, "unknown field"),
    ],
)
def test_parse_chat_request_refuses_with_fixed_messages(body: Any, message: str) -> None:
    with pytest.raises(ValueError) as caught:
        parse_chat_request(body, "shared")
    assert str(caught.value) == message
    assert "zebra" not in str(caught.value)


def test_parse_chat_request_refuses_a_bad_mode() -> None:
    with pytest.raises(ValueError):
        parse_chat_request(GOOD, "public")


# ------------------------------------------------------------ the pieces


def test_split_content_round_trips() -> None:
    assert split_content("") == []
    long_line = "".join(str(i % 10) for i in range(1000))
    pieces = split_content(long_line)
    assert [len(p) for p in pieces] == [CHUNK_CHARS, CHUNK_CHARS, 200]
    assert "".join(pieces) == long_line
    lines = "".join(f"[{i}] a short line of text\r\n" for i in range(100))
    pieces = split_content(lines)
    assert "".join(pieces) == lines
    assert all(len(p) <= CHUNK_CHARS for p in pieces)
    assert len(pieces) < 20  # lines are packed, not one piece each
    assert all(p.endswith("\n") for p in pieces)  # a short line is never cut
    mixed = "head\n" + "x" * (CHUNK_CHARS + 5) + "\ntail"
    pieces = split_content(mixed)
    assert pieces == ["head\n", "x" * CHUNK_CHARS, "xxxxx\ntail"]
    # The boundaries: a line of exactly CHUNK_CHARS is one piece, one character more is cut.
    assert split_content("y" * CHUNK_CHARS) == ["y" * CHUNK_CHARS]
    assert split_content("y" * (CHUNK_CHARS + 1)) == ["y" * CHUNK_CHARS, "y"]
    with pytest.raises(ValueError):
        split_content(None)  # type: ignore[arg-type]


def _request(**changes: Any) -> ChatRequest:
    base = {
        "model": "m",
        "messages": (ChatMessage("user", "q"),),
        "question": "q",
        "window_args": {},
        "stream": False,
        "include_usage": False,
        "mode": "shared",
    }
    base.update(changes)
    return ChatRequest(**base)


def test_completion_and_chunks_shapes() -> None:
    env = envelope.ok({"text": "a\nb"})
    answer = ChatAnswer("a\nb", env, tokens_in=1, tokens_out=2)
    done = completion(answer, _request(), completion_id="chatcmpl-x", created=5)
    assert done == {
        "id": "chatcmpl-x",
        "object": "chat.completion",
        "created": 5,
        "model": "m",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "a\nb"},
                "logprobs": None,
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        "x_pastsearch": env,
    }
    items = list(chunks(answer, _request(include_usage=True), completion_id="c", created=5))
    assert all(i.startswith("data: ") and i.endswith("\n\n") for i in items)
    assert items[-1] == "data: [DONE]\n\n"
    assert len(items) == 5  # role, one piece, stop, usage, done
    empty = list(chunks(ChatAnswer("", env), _request(), completion_id="c", created=5))
    assert len(empty) == 3  # role, stop, done
    assert "é" in "".join(
        chunks(ChatAnswer("café", env), _request(), completion_id="c", created=5)
    )  # ensure_ascii False


def test_openai_error_shape() -> None:
    env = envelope.error("rate_limited", "wait", retry_after_s=3)
    assert openai_error(env) == {
        "error": {"message": "wait", "type": "rate_limited", "param": None, "code": "rate_limited"},
        "x_pastsearch": env,
    }
    with pytest.raises(ValueError):
        openai_error(envelope.ok({}))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"content": None},
        {"envelope": {"no": "ok"}},
        {"tokens_in": -1},
        {"tokens_out": True},
        {"tokens_in": 2**31 + 1},
    ],
)
def test_chat_answer_refuses_bad_fields(kwargs: dict[str, Any]) -> None:
    fields = {"content": "x", "envelope": envelope.ok({}), **kwargs}
    with pytest.raises(ValueError):
        ChatAnswer(**fields)


def test_model_registry_checks_and_orders() -> None:
    def answer(request: ChatRequest, tools_: ToolCaller) -> ChatAnswer:
        return ChatAnswer("", envelope.ok({}))

    models = ModelRegistry()
    for bad in (
        ChatModel("Upper", frozenset({"shared"}), answer),
        ChatModel("-dash", frozenset({"shared"}), answer),
        ChatModel("x" * 65, frozenset({"shared"}), answer),
        ChatModel("ok", frozenset(), answer),
        ChatModel("ok", frozenset({"public"}), answer),
        ChatModel("ok", frozenset({"shared"}), "not callable"),  # type: ignore[arg-type]
        ChatModel("ok", frozenset({"shared"}), answer, owned_by=""),
    ):
        with pytest.raises(ValueError):
            models.register(bad)
    with pytest.raises(ValueError):
        models.register("not a model")  # type: ignore[arg-type]
    models.register(ChatModel("b-model", frozenset({"shared", "local"}), answer))
    models.register(ChatModel(LIBRARIAN_MODEL_ID, frozenset({"local"}), answer))
    models.register(ChatModel("a.model_1", frozenset({"shared"}), answer, owned_by="someone"))
    assert models.ids("local") == ["b-model", LIBRARIAN_MODEL_ID]
    assert models.ids("shared") == ["b-model", "a.model_1"]
    assert models.get(LIBRARIAN_MODEL_ID, "shared") is None
    assert models.get("missing", "local") is None
    assert models.get("a.model_1", "shared").owned_by == "someone"  # type: ignore[union-attr]
    with pytest.raises(ValueError):
        models.ids("public")


def test_extractive_answerer_returns_the_text_or_nothing() -> None:
    class Fake:
        def __init__(self, env: dict[str, Any]) -> None:
            self.env = env
            self.seen: list[tuple[str, dict[str, Any]]] = []

        def call(self, name: str, args: Mapping[str, Any]) -> dict[str, Any]:
            self.seen.append((name, dict(args)))
            return self.env

    good = Fake(envelope.ok({"answer": {}, "text": "[1] quote", "validation": {}}))
    request = _request(question="rain", window_args={"date_to": "2004"})
    assert extractive_answerer(request, good) == ChatAnswer("[1] quote", good.env)
    assert good.seen == [("answer_past", {"question": "rain", "date_to": "2004"})]
    bad = Fake(envelope.error("offline", "down"))
    assert extractive_answerer(request, bad) == ChatAnswer("", bad.env)


# ----------------------------------------- the real Build 2 functions


def _real_rig(tmp_path: Path) -> tuple[Any, FakeServer, Any, Any]:
    """An App over a temporary store whose network fails the test, run with tools.BUILD2."""

    def no_network(request: httpx.Request) -> httpx.Response:
        raise AssertionError("the OpenAI-compatible endpoint sent a request")

    app, server = make_app(tmp_path, respond=no_network)
    keystore = make_keystore(tmp_path)
    runner = tools.ToolRunner(app, tools.ToolRegistry(), tools.BUILD2)
    return app, server, keystore, runner


FILLER = " ".join(f"filler{i}" for i in range(200))  # so that 10 percent of a page is 20 words


def _store(app: Any, url: str, text: str, *, dateline: str, capture_ts: str) -> int:
    page = Page(
        url=url,
        host="",
        title="Crossings",
        source="wayback",
        capture_ts=capture_ts,
        dateline=dateline,
        replay_url=f"https://web.archive.org/web/20050601000000/{url}",
    )
    page_id, created = app.store.add_page(page, f"{text} {FILLER}")
    assert created
    return page_id


def _real_app(app: Any, keystore: Any, runner: Any) -> Starlette:
    settings = ServerSettings()
    return Starlette(
        routes=routes(runner, Gate(app.cfg, keystore), settings, default_models(settings)),
        middleware=[Middleware(SecurityHeadersMiddleware)],
    )


def test_real_build2_chat_quotes_stored_pages_with_no_network(tmp_path: Path) -> None:
    pytest.importorskip("pastsearch.answer_extractive")
    app, server, keystore, runner = _real_rig(tmp_path)
    try:
        _store(
            app,
            "https://www.example.com/zebra-2005.html",
            "The new zebra crossings went in on Monday and the school traffic changed at once.",
            dateline="2005-05-10",
            capture_ts="2005-06-01T00:00:00Z",
        )
        _store(
            app,
            "https://news.example.org/2005/crossings.html",
            "The council painted two more zebra crossings near the market in July.",
            dateline="2005-07-20",
            capture_ts="2005-08-03T10:00:00Z",
        )
        with TestClient(_real_app(app, keystore, runner)) as client:
            plain = client.post(CHAT, json=chat_body("zebra crossings", pastsearch=WINDOW_2005))
            streamed = client.post(
                CHAT, json=chat_body("zebra crossings", pastsearch=WINDOW_2005, stream=True)
            )
        outcome = asyncio.run(
            runner.call(
                "answer_past",
                {"question": "zebra crossings", **WINDOW_2005},
                mode="shared",
                deadline_s=30.0,
            )
        )
        assert plain.status_code == 200, plain.text
        body = plain.json()
        content = body["choices"][0]["message"]["content"]
        env = body["x_pastsearch"]
        assert env["ok"] is True
        assert env["data"]["validation"]["ok"] is True
        assert content == env["data"]["text"] == outcome.envelope["data"]["text"]
        assert len(env["data"]["answer"]["period"]) == 2
        assert '[1] "' in content and '[2] "' in content
        assert "zebra crossings" in content
        assert (
            "https://web.archive.org/web/20050601000000/https://www.example.com/zebra-2005.html"
            in content
        )
        items = events(streamed.text)
        pieces = [json.loads(i)["choices"][0]["delta"].get("content", "") for i in items[1:-2]]
        assert "".join(pieces) == content
        assert server.calls == 0
    finally:
        runner.close(close_app=True)
        keystore.close()


def test_real_build2_chat_with_an_empty_store_says_no_period_evidence(tmp_path: Path) -> None:
    pytest.importorskip("pastsearch.answer_extractive")
    app, server, keystore, runner = _real_rig(tmp_path)
    try:
        with TestClient(_real_app(app, keystore, runner)) as client:
            response = client.post(CHAT, json=chat_body("rain barrels"))
            too_long = client.post(CHAT, json=chat_body("x" * 501))
        assert response.status_code == 200, response.text
        out = response.json()
        content = out["choices"][0]["message"]["content"]
        assert content.startswith("No period evidence found in what was searched.")
        assert out["x_pastsearch"]["warnings"]
        assert out["x_pastsearch"]["request"]["date_to"] == "2026"
        assert_openai_error(too_long, 400, "bad_request")
        assert server.calls == 0
    finally:
        runner.close(close_app=True)
        keystore.close()
