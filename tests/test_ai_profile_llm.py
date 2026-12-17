"""Tests for pastsearch.ai.llm: the model endpoint client (contract 11.4), over httpx.MockTransport only."""

from __future__ import annotations

import ast
import json
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

import pastsearch
from pastsearch import envelope
from pastsearch.ai import llm as llm_module
from pastsearch.ai.llm import (
    LLM,
    EmptyToolCalls,
    LLMError,
    LLMRateLimited,
    LLMTimeout,
    LLMUnavailable,
    ProfileRefused,
    Reply,
    ToolCall,
)
from pastsearch.ai.profile import Profile, load_all
from tests.ai_profile_helpers import make, remote_data

KEY_VAR = "PASTSEARCH_TEST_KEY"
KEY = "test-key-7f3a9c"
PROMPT = "What did example.com say about trains in 2006?"

Respond = Callable[[httpx.Request], httpx.Response]


class Server:
    """A MockTransport handler that records each request and answers with ``respond``."""

    def __init__(self, respond: Respond | list[Respond]) -> None:
        self.responders = respond if isinstance(respond, list) else [respond]
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        responder = self.responders[min(len(self.requests), len(self.responders)) - 1]
        return responder(request)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


def chat_answer(
    content: str | None = "fine",
    *,
    tool_calls: list[dict[str, Any]] | None = None,
    usage: dict[str, Any] | None = None,
    **message: Any,
) -> Respond:
    """A responder giving one Chat Completions answer."""

    def respond(request: httpx.Request) -> httpx.Response:
        msg: dict[str, Any] = {"role": "assistant", "content": content, **message}
        if tool_calls is not None:
            msg["tool_calls"] = tool_calls
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "model": "example/model-small",
                "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
                "usage": usage
                if usage is not None
                else {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
            },
        )

    return respond


def connect(
    respond: Respond | list[Respond],
    changes: dict[str, Any] | None = None,
    *,
    base: dict[str, Any] | None = None,
    mode: str = "local",
    environ: dict[str, str] | None = None,
) -> tuple[LLM, Server]:
    server = Server(respond)
    profile = make(changes, base)
    client = LLM(profile, mode=mode, transport=httpx.MockTransport(server), environ=environ or {})
    return client, server


USER = [{"role": "user", "content": PROMPT}]
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search",
            "description": "Search the past.",
            "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
        },
    }
]
SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}


# ------------------------------------------------------------------ construction


class _Recorder:
    """Stands in for httpx.Client: records its keyword arguments, then builds the real client."""

    real = httpx.Client
    calls: list[dict[str, Any]] = []

    def __new__(cls, **kwargs: Any) -> httpx.Client:  # type: ignore[misc]
        cls.calls.append(kwargs)
        return cls.real(**kwargs)


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> type[_Recorder]:
    _Recorder.calls = []
    monkeypatch.setattr("pastsearch.ai.llm.httpx.Client", _Recorder)
    return _Recorder


def test_the_client_ignores_the_environment_and_redirects_and_uses_the_profile_timeouts(
    recorder: type[_Recorder],
) -> None:
    server = Server(chat_answer())
    profile = make(
        {
            "endpoint.base_url": "http://localhost:8000/v1/",
            "endpoint.connect_timeout_s": 2.5,
            "endpoint.read_timeout_s": 33.0,
        }
    )
    client = LLM(profile, mode="local", transport=httpx.MockTransport(server))
    assert len(recorder.calls) == 1
    kwargs = recorder.calls[0]
    assert kwargs["trust_env"] is False
    assert kwargs["follow_redirects"] is False
    assert kwargs["base_url"] == "http://localhost:8000/v1"
    timeout = kwargs["timeout"]
    assert isinstance(timeout, httpx.Timeout)
    assert timeout.connect == 2.5
    assert timeout.read == 33.0
    assert kwargs["headers"] == {"User-Agent": f"pastsearch/{pastsearch.__version__}"}
    client.chat(USER)
    request = server.requests[0]
    assert request.url == httpx.URL("http://localhost:8000/v1/chat/completions")
    assert request.headers["User-Agent"] == f"pastsearch/{pastsearch.__version__}"
    assert "Authorization" not in request.headers
    client.close()


def test_a_public_host_in_a_local_profile_is_refused_before_any_client_is_built(
    recorder: type[_Recorder],
) -> None:
    profile = make({"endpoint.base_url": "http://example.com/v1"})
    with pytest.raises(ProfileRefused) as caught:
        LLM(profile, mode="local", transport=httpx.MockTransport(Server(chat_answer())))
    assert [p.code for p in caught.value.problems] == ["local_endpoint_not_local"]
    assert isinstance(caught.value, ValueError)
    assert recorder.calls == []


def test_a_remote_profile_is_refused_in_shared_mode(recorder: type[_Recorder]) -> None:
    profile = make(base=remote_data())
    with pytest.raises(ProfileRefused, match="remote_in_shared_mode") as caught:
        LLM(profile, mode="shared", environ={"PASTSEARCH_TEST_REMOTE_KEY": KEY})
    assert caught.value.error_kind == "forbidden_mode"
    assert envelope.from_exception(caught.value)["error"]["kind"] == "forbidden_mode"
    assert recorder.calls == []


def test_a_retired_endpoint_is_refused_when_today_is_given() -> None:
    profile = make({"endpoint.retirement_date": "2026-12-01"})
    with pytest.raises(ProfileRefused, match="endpoint_retired"):
        LLM(profile, mode="local", today="2026-12-15")
    LLM(profile, mode="local", transport=httpx.MockTransport(Server(chat_answer()))).close()


def test_construction_refuses_a_missing_base_url_and_other_dialects() -> None:
    minicheck = load_all()["verifier-minicheck"]
    with pytest.raises(ValueError, match="base_url is not set"):
        LLM(minicheck, mode="local")
    profile = make({"endpoint.api_dialect": "responses"})
    with pytest.raises(ValueError, match="^api_dialect responses is not supported in this build$"):
        LLM(profile, mode="local")
    with pytest.raises(ValueError):
        LLM(make(), mode="everywhere")
    with pytest.raises(ValueError):
        LLM(remote_data(), mode="local")  # type: ignore[arg-type]


def test_the_key_comes_from_the_named_variable() -> None:
    client, server = connect(
        chat_answer(), {"endpoint.api_key_env": KEY_VAR}, environ={KEY_VAR: f"  {KEY}\n"}
    )
    client.chat(USER)
    assert server.requests[0].headers["Authorization"] == f"Bearer {KEY}"


def test_the_key_is_read_from_os_environ_when_no_environ_is_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(KEY_VAR, KEY)
    server = Server(chat_answer())
    profile = make({"endpoint.api_key_env": KEY_VAR})
    with LLM(profile, mode="local", transport=httpx.MockTransport(server)) as client:
        client.chat(USER)
    assert server.requests[0].headers["Authorization"] == f"Bearer {KEY}"


@pytest.mark.parametrize(
    "environ", [{}, {KEY_VAR: ""}, {KEY_VAR: "   "}, {KEY_VAR: "ab\x00cd-7f3a9c"}]
)
def test_a_missing_or_unusable_key_names_the_variable_never_a_value(
    environ: dict[str, str],
) -> None:
    profile = make({"endpoint.api_key_env": KEY_VAR})
    with pytest.raises(ValueError) as caught:
        LLM(profile, mode="local", environ=environ)
    assert KEY_VAR in str(caught.value)
    assert "7f3a9c" not in str(caught.value)


def test_a_fully_opted_in_remote_profile_sends_its_key_over_https() -> None:
    client, server = connect(
        chat_answer(), base=remote_data(), environ={"PASTSEARCH_TEST_REMOTE_KEY": KEY}
    )
    client.chat(USER)
    request = server.requests[0]
    assert request.url == httpx.URL("https://api.example.com/v1/chat/completions")
    assert request.headers["Authorization"] == f"Bearer {KEY}"


# ------------------------------------------------------------------ the request body


def test_the_body_holds_the_fixed_keys_then_sampling_control_values_and_extra() -> None:
    client, server = connect(
        chat_answer(),
        {
            "sampling": {"temperature": 0.2, "top_p": 0.9, "seed": 7},
            "reasoning.control_values": {
                "top_p": 0.5,
                "chat_template_kwargs": {"enable_thinking": False},
            },
        },
    )
    client.chat(USER, extra={"seed": 8, "logprobs": True})
    body = server.bodies()[0]
    assert list(body)[:4] == ["model", "messages", "max_tokens", "stream"]
    assert body["model"] == "example/model-small"
    assert body["messages"] == USER
    assert body["max_tokens"] == 2048
    assert body["stream"] is False
    assert body["temperature"] == 0.2
    assert body["top_p"] == 0.5  # control_values come after sampling
    assert body["seed"] == 8  # extra comes last
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["logprobs"] is True
    assert server.requests[0].method == "POST"


def test_max_tokens_argument_wins_and_is_left_out_when_nothing_sets_it() -> None:
    client, server = connect([chat_answer()])
    client.chat(USER, max_tokens=64)
    assert server.bodies()[0]["max_tokens"] == 64
    embedder_like = {
        "profile_version": 1,
        "profile_id": "plain",
        "role": "embedder",
        "family": "example",
        "served_model_name": "example/model-small",
        "location": "local",
        "endpoint": {"base_url": "http://localhost:8000/v1"},
    }
    client, server = connect(chat_answer(), base=embedder_like)
    client.chat(USER)
    assert "max_tokens" not in server.bodies()[0]


@pytest.mark.parametrize("max_tokens", [0, -1, True, 1.5, "10"])
def test_a_bad_max_tokens_is_refused(max_tokens: Any) -> None:
    client, server = connect(chat_answer())
    with pytest.raises(ValueError, match="max_tokens"):
        client.chat(USER, max_tokens=max_tokens)
    assert server.requests == []


@pytest.mark.parametrize("key", ["model", "messages", "stream"])
def test_extra_may_not_set_the_request_s_own_keys(key: str) -> None:
    client, server = connect(chat_answer())
    with pytest.raises(ValueError, match=f"extra may not set {key}"):
        client.chat(USER, extra={key: "x"})
    assert server.requests == []


@pytest.mark.parametrize(
    "messages",
    [
        [],
        "hello",
        [{"role": "robot", "content": "x"}],
        [{"content": "no role"}],
        [{}],
        ["not a mapping"],
    ],
)
def test_bad_messages_are_refused(messages: Any) -> None:
    client, server = connect(chat_answer())
    with pytest.raises(ValueError, match="messages"):
        client.chat(messages)
    assert server.requests == []


def test_system_messages_are_folded_when_the_template_has_no_system_role() -> None:
    client, server = connect(chat_answer(), {"template.system_role_support": False})
    client.chat(
        [
            {"role": "system", "content": "Answer from the evidence."},
            {"role": "user", "content": "First question"},
            {"role": "assistant", "content": "First answer"},
            {"role": "user", "content": "Second question"},
        ]
    )
    assert server.bodies()[0]["messages"] == [
        {"role": "user", "content": "Answer from the evidence.\n\nFirst question"},
        {"role": "assistant", "content": "First answer"},
        {"role": "user", "content": "Second question"},
    ]


def test_system_messages_are_kept_when_the_template_has_a_system_role() -> None:
    client, server = connect(chat_answer())
    messages = [{"role": "system", "content": "Rules."}, *USER]
    client.chat(messages)
    assert server.bodies()[0]["messages"] == messages


# ------------------------------------------------------------------ structured output


def test_a_json_schema_reply_is_parsed() -> None:
    client, server = connect(
        chat_answer('{"answer": "trains"}'), {"structured_output": "json_schema"}
    )
    reply = client.chat(USER, schema=SCHEMA)
    assert reply.parsed == {"answer": "trains"}
    assert reply.content == '{"answer": "trains"}'
    assert server.bodies()[0]["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "reply", "schema": SCHEMA, "strict": True},
    }
    assert "guided_json" not in server.bodies()[0]


def test_a_grammar_profile_sends_guided_json() -> None:
    client, server = connect(chat_answer('{"answer": "x"}'), {"structured_output": "grammar"})
    assert client.chat(USER, schema=SCHEMA).parsed == {"answer": "x"}
    body = server.bodies()[0]
    assert body["guided_json"] == SCHEMA
    assert "response_format" not in body


def test_a_profile_without_structured_output_still_parses_the_reply() -> None:
    client, server = connect(chat_answer('  {"answer": "y"}  '))
    assert client.chat(USER, schema=SCHEMA).parsed == {"answer": "y"}
    body = server.bodies()[0]
    assert "response_format" not in body and "guided_json" not in body


def test_without_a_schema_nothing_is_parsed() -> None:
    client, _ = connect(chat_answer('{"answer": "y"}'), {"structured_output": "json_schema"})
    assert client.chat(USER).parsed is None


@pytest.mark.parametrize("content", ["not json {", None, ""])
def test_a_reply_that_is_not_json_raises(content: str | None) -> None:
    client, _ = connect(chat_answer(content), {"structured_output": "json_schema"})
    with pytest.raises(LLMError, match="the reply was not valid JSON"):
        client.chat(USER, schema=SCHEMA)


def test_a_schema_must_be_a_mapping() -> None:
    client, _ = connect(chat_answer())
    with pytest.raises(ValueError, match="schema"):
        client.chat(USER, schema="{}")  # type: ignore[arg-type]


# ------------------------------------------------------------------ reasoning


def test_reasoning_content_is_kept_apart() -> None:
    client, _ = connect(chat_answer("The answer.", reasoning_content="I looked at E-1."))
    reply = client.chat(USER)
    assert (reply.content, reply.reasoning) == ("The answer.", "I looked at E-1.")


def test_the_reasoning_field_is_read_when_reasoning_content_is_absent() -> None:
    client, _ = connect(chat_answer("The answer.", reasoning="Thinking in the new field."))
    assert client.chat(USER).reasoning == "Thinking in the new field."


def test_the_profile_s_own_reasoning_field_wins() -> None:
    client, _ = connect(
        chat_answer("A.", reasoning_content="ignored", thoughts="the profile's field"),
        {"reasoning.output_field_name": "thoughts"},
    )
    assert client.chat(USER).reasoning == "the profile's field"


def test_a_leading_think_block_is_moved_to_reasoning() -> None:
    client, _ = connect(chat_answer("\n  <think>\nweighing E-1 and E-2\n</think>\n\n  The answer."))
    reply = client.chat(USER)
    assert reply.content == "The answer."
    assert reply.reasoning == "weighing E-1 and E-2"


def test_a_think_block_is_appended_to_reasoning_content() -> None:
    client, _ = connect(
        chat_answer("<think>second thought</think>Answer.", reasoning_content="first thought")
    )
    reply = client.chat(USER)
    assert (reply.content, reply.reasoning) == ("Answer.", "first thought\nsecond thought")


def test_an_unclosed_think_block_leaves_empty_content() -> None:
    client, _ = connect(chat_answer("<think>cut off mid-thought"))
    reply = client.chat(USER)
    assert (reply.content, reply.reasoning) == ("", "cut off mid-thought")


def test_think_later_in_the_content_is_left_alone() -> None:
    client, _ = connect(chat_answer("Answer about <think> tags."))
    reply = client.chat(USER)
    assert (reply.content, reply.reasoning) == ("Answer about <think> tags.", None)


def test_finish_reason_usage_and_model_are_copied() -> None:
    client, _ = connect(
        chat_answer(
            "x",
            usage={
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "total_tokens": 12,
                "prompt_tokens_details": {"cached_tokens": 4},
                "flag": True,
                "ratio": 0.5,
            },
        )
    )
    reply = client.chat(USER)
    assert reply.finish_reason == "stop"
    assert reply.usage == {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
    assert reply.model == "example/model-small"
    assert reply.tool_calls == ()


# ------------------------------------------------------------------ tools


def _call(arguments: Any, call_id: str = "call_a", name: str = "search") -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


def test_tool_calls_are_parsed_from_text_and_from_objects() -> None:
    client, server = connect(
        chat_answer(None, tool_calls=[_call('{"q": "trains"}'), _call({"q": "boats"}, "call_b")]),
        {"tools.mode": "native", "tools.parallel_calls": True},
    )
    reply = client.chat(USER, tools=TOOLS)
    assert reply.tool_calls == (
        ToolCall(id="call_a", name="search", arguments={"q": "trains"}),
        ToolCall(id="call_b", name="search", arguments={"q": "boats"}),
    )
    body = server.bodies()[0]
    assert body["tools"] == TOOLS
    assert body["parallel_tool_calls"] is True
    assert "tool_choice" not in body


@pytest.mark.parametrize("arguments", ['{"q": ', '["a list"]', "42", 7])
def test_unusable_tool_arguments_raise(arguments: Any) -> None:
    client, _ = connect(chat_answer(None, tool_calls=[_call(arguments)]), {"tools.mode": "native"})
    with pytest.raises(LLMError, match="arguments of tool call 0"):
        client.chat(USER, tools=TOOLS)


def test_tools_are_refused_when_the_profile_calls_none() -> None:
    client, server = connect(chat_answer())
    with pytest.raises(ValueError, match="tools.mode none"):
        client.chat(USER, tools=TOOLS)
    assert server.requests == []


def test_tool_choice_is_sent_only_when_the_profile_supports_it() -> None:
    choice = {"type": "function", "function": {"name": "search"}}
    client, server = connect(chat_answer(None, tool_calls=[_call("{}")]), {"tools.mode": "native"})
    client.chat(USER, tools=TOOLS, tool_choice=choice)
    assert "tool_choice" not in server.bodies()[0]
    client, server = connect(
        chat_answer(None, tool_calls=[_call("{}")]),
        {"tools.mode": "native", "tools.tool_choice_supported": True},
    )
    client.chat(USER, tools=TOOLS, tool_choice=choice)
    assert server.bodies()[0]["tool_choice"] == choice
    with pytest.raises(ValueError, match="tool_choice needs tools"):
        client.chat(USER, tool_choice="auto")


def test_retry_once_sends_exactly_two_requests_then_raises() -> None:
    client, server = connect(
        chat_answer("   "), {"tools.mode": "native", "tools.empty_tool_call_policy": "retry_once"}
    )
    with pytest.raises(EmptyToolCalls):
        client.chat(USER, tools=TOOLS)
    assert len(server.requests) == 2
    assert server.bodies()[0] == server.bodies()[1]


def test_retry_once_returns_the_second_reply_when_it_holds_a_call() -> None:
    client, server = connect(
        [chat_answer(None, tool_calls=[]), chat_answer(None, tool_calls=[_call('{"q": "x"}')])],
        {"tools.mode": "native"},
    )
    reply = client.chat(USER, tools=TOOLS)
    assert [c.arguments for c in reply.tool_calls] == [{"q": "x"}]
    assert len(server.requests) == 2


def test_the_error_policy_raises_after_one_request() -> None:
    client, server = connect(
        chat_answer(""), {"tools.mode": "native", "tools.empty_tool_call_policy": "error"}
    )
    with pytest.raises(EmptyToolCalls):
        client.chat(USER, tools=TOOLS)
    assert len(server.requests) == 1


def test_the_accept_policy_returns_the_empty_reply() -> None:
    client, server = connect(
        chat_answer(None),
        {
            "tools.mode": "native",
            "tools.empty_tool_call_policy": "accept",
            "structured_output": "json_schema",
        },
    )
    reply = client.chat(USER, tools=TOOLS, schema=SCHEMA)
    assert (reply.content, reply.tool_calls, reply.parsed) == (None, (), None)
    assert len(server.requests) == 1


def test_a_text_answer_to_a_tool_offer_is_not_empty() -> None:
    client, server = connect(
        chat_answer("No search needed."),
        {"tools.mode": "native", "tools.empty_tool_call_policy": "error"},
    )
    assert client.chat(USER, tools=TOOLS).content == "No search needed."
    assert len(server.requests) == 1


def test_an_empty_reply_without_tools_is_just_empty() -> None:
    client, server = connect(chat_answer(""), {"tools.mode": "native"})
    assert client.chat(USER).content == ""
    assert len(server.requests) == 1


# ------------------------------------------------------------------ assistant messages


def _reply_with_calls() -> Reply:
    return Reply(
        content=None,
        parsed=None,
        tool_calls=(ToolCall(id="call_a", name="search", arguments={"q": "trains"}),),
        reasoning="I should search.",
        finish_reason="tool_calls",
        usage={},
        model=None,
    )


def test_assistant_message_with_arguments_as_objects() -> None:
    client, _ = connect(
        chat_answer(),
        {"tools.mode": "native", "tools.arguments_as": "object", "reasoning.must_echo": False},
    )
    message = client.assistant_message(_reply_with_calls())
    assert message == {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_a",
                "type": "function",
                "function": {"name": "search", "arguments": {"q": "trains"}},
            }
        ],
    }


def test_assistant_message_with_arguments_as_text_and_echoed_reasoning() -> None:
    client, _ = connect(
        chat_answer(),
        {
            "tools.mode": "native",
            "tools.arguments_as": "string",
            "reasoning.must_echo": True,
            "reasoning.output_field_name": "reasoning",
        },
    )
    message = client.assistant_message(_reply_with_calls())
    assert message["tool_calls"][0]["function"]["arguments"] == json.dumps({"q": "trains"})
    assert message["reasoning"] == "I should search."
    assert "reasoning_content" not in message


def test_as_message_defaults_and_refusals() -> None:
    reply = _reply_with_calls()
    message = reply.as_message()
    assert message["tool_calls"][0]["function"]["arguments"] == '{"q": "trains"}'
    assert "reasoning_content" not in message
    assert reply.as_message(echo_reasoning=True)["reasoning_content"] == "I should search."
    plain = Reply("Hi.", None, (), None, "stop", {}, None)
    assert plain.as_message(echo_reasoning=True) == {"role": "assistant", "content": "Hi."}
    with pytest.raises(ValueError):
        reply.as_message(arguments_as="json")
    as_objects = reply.as_message(arguments_as="object")
    as_objects["tool_calls"][0]["function"]["arguments"]["q"] = "changed"
    assert reply.tool_calls[0].arguments == {"q": "trains"}


def test_the_assistant_message_of_a_real_reply_round_trips_into_the_next_request() -> None:
    client, server = connect(
        [chat_answer(None, tool_calls=[_call('{"q": "x"}')]), chat_answer("Done.")],
        {"tools.mode": "native", "tools.arguments_as": "object"},
    )
    first = client.chat(USER, tools=TOOLS)
    follow_up = [
        *USER,
        client.assistant_message(first),
        {"role": "tool", "tool_call_id": "call_a", "content": "no results"},
    ]
    assert client.chat(follow_up, tools=TOOLS).content == "Done."
    sent = server.bodies()[1]["messages"]
    assert sent[1]["tool_calls"][0]["function"]["arguments"] == {"q": "x"}


# ------------------------------------------------------------------ errors


def _raise(exc: Exception) -> Respond:
    def respond(request: httpx.Request) -> httpx.Response:
        raise exc

    return respond


def test_a_timeout_gives_llm_timeout() -> None:
    client, _ = connect(_raise(httpx.ReadTimeout("timed out")))
    with pytest.raises(LLMTimeout, match="model endpoint test-librarian: the request timed out"):
        client.chat(USER)


@pytest.mark.parametrize(
    "exc", [httpx.ConnectError("refused"), httpx.RemoteProtocolError("bad"), httpx.ReadError("x")]
)
def test_a_transport_error_gives_llm_unavailable(exc: Exception) -> None:
    client, _ = connect(_raise(exc))
    with pytest.raises(LLMUnavailable):
        client.chat(USER)


@pytest.mark.parametrize("status", [500, 502, 503, 599])
def test_a_5xx_gives_llm_unavailable(status: int) -> None:
    client, _ = connect(lambda request: httpx.Response(status, text="busy"))
    with pytest.raises(LLMUnavailable, match=f"HTTP {status}"):
        client.chat(USER)


def test_429_gives_llm_rate_limited_with_retry_after() -> None:
    client, _ = connect(lambda request: httpx.Response(429, headers={"Retry-After": "7"}))
    with pytest.raises(LLMRateLimited) as caught:
        client.chat(USER)
    assert caught.value.retry_after_s == 7.0
    shown = envelope.from_exception(caught.value)["error"]
    assert shown["kind"] == "upstream_rate_limited"
    assert shown["retry_after_s"] == 7


@pytest.mark.parametrize("header", [None, "Wed, 21 Oct 2026 07:28:00 GMT", "-3", "nan"])
def test_429_without_usable_seconds_gives_none(header: str | None) -> None:
    headers = {"Retry-After": header} if header is not None else {}
    client, _ = connect(lambda request: httpx.Response(429, headers=headers))
    with pytest.raises(LLMRateLimited) as caught:
        client.chat(USER)
    assert caught.value.retry_after_s is None


@pytest.mark.parametrize(
    "respond",
    [
        lambda request: httpx.Response(400, json={"error": "bad"}),
        lambda request: httpx.Response(302, headers={"Location": "http://example.com/"}),
        lambda request: httpx.Response(200, text="<html>not json</html>"),
        lambda request: httpx.Response(200, json=["a", "list"]),
        lambda request: httpx.Response(200, json={"choices": []}),
        lambda request: httpx.Response(200, json={"choices": [{"message": "text"}]}),
        lambda request: httpx.Response(
            200, json={"choices": [{"message": {"content": ["parts"]}}]}
        ),
    ],
)
def test_other_failures_give_llm_error(respond: Respond) -> None:
    client, server = connect(respond)
    with pytest.raises(LLMError) as caught:
        client.chat(USER)
    assert type(caught.value) is LLMError
    assert len(server.requests) == 1  # a redirect is not followed


def test_the_error_kinds_are_envelope_kinds() -> None:
    for cls in (
        LLMError,
        LLMTimeout,
        LLMRateLimited,
        LLMUnavailable,
        EmptyToolCalls,
        ProfileRefused,
    ):
        assert cls.error_kind in envelope.ERROR_KINDS
    assert (LLMTimeout.error_kind, LLMUnavailable.error_kind) == ("timeout", "offline")
    assert ProfileRefused.error_kind == "forbidden_mode"


class _Missing(LookupError):
    """Stands in for an eval cassette miss: not an httpx exception."""


def test_exceptions_that_are_not_httpx_pass_through_unchanged() -> None:
    miss = _Missing("no recording for this request")
    client, _ = connect(_raise(miss), {"context.token_count_method": "server"})
    with pytest.raises(_Missing) as caught:
        client.chat(USER)
    assert caught.value is miss
    with pytest.raises(_Missing):
        client.embed(["a"])
    with pytest.raises(_Missing):
        client.count_tokens("a")


@pytest.mark.parametrize(
    "respond",
    [
        _raise(httpx.ReadTimeout("timed out")),
        _raise(httpx.ConnectError("refused")),
        lambda request: httpx.Response(
            500, text=f"echo {request.headers['Authorization']} {PROMPT}"
        ),
        lambda request: httpx.Response(400, text=f"echo {request.headers['Authorization']}"),
        lambda request: httpx.Response(429, text=f"echo {request.headers['Authorization']}"),
        lambda request: httpx.Response(200, text=f"not json {request.headers['Authorization']}"),
        lambda request: httpx.Response(200, json={"choices": [{"message": {"content": KEY}}]}),
    ],
)
def test_the_key_and_the_prompt_are_never_in_an_exception(respond: Respond) -> None:
    client, server = connect(
        respond,
        {"endpoint.api_key_env": KEY_VAR, "structured_output": "json_schema"},
        environ={KEY_VAR: KEY},
    )
    with pytest.raises(LLMError) as caught:
        client.chat(USER, schema=SCHEMA)
    exc = caught.value
    assert server.requests[0].headers["Authorization"] == f"Bearer {KEY}"
    for text in (str(exc), repr(exc), *map(str, exc.args)):
        assert KEY not in text
        assert PROMPT not in text
        assert "trains" not in text
    assert exc.__cause__ is None
    assert exc.__context__ is None or KEY not in repr(exc.__context__)
    shown = envelope.from_exception(exc)["error"]["message"]
    assert KEY not in shown and shown.startswith("model endpoint test-librarian:")


# ------------------------------------------------------------------ embeddings and tokens


def test_embed_orders_vectors_by_index() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 2, "embedding": [0.3, 3]},
                    {"index": 0, "embedding": [0.1, 1]},
                    {"index": 1, "embedding": [0.2, 2]},
                ]
            },
        )

    client, server = connect(respond)
    assert client.embed(["a", "b", "c"]) == [[0.1, 1.0], [0.2, 2.0], [0.3, 3.0]]
    request = server.requests[0]
    assert request.url == httpx.URL("http://localhost:8000/v1/embeddings")
    assert json.loads(request.content) == {"model": "example/model-small", "input": ["a", "b", "c"]}


@pytest.mark.parametrize("texts", [[], "abc", [1], ("a", None)])
def test_embed_refuses_bad_input(texts: Any) -> None:
    client, server = connect(lambda request: httpx.Response(200, json={"data": []}))
    with pytest.raises(ValueError):
        client.embed(texts)
    assert server.requests == []


@pytest.mark.parametrize(
    "data",
    [
        {"data": [{"index": 0, "embedding": [1.0]}]},
        {"data": [{"index": 0, "embedding": [1.0]}, {"index": 0, "embedding": [2.0]}]},
        {"data": [{"index": 0, "embedding": [1.0]}, {"index": 5, "embedding": [2.0]}]},
        {"data": [{"index": 0, "embedding": [1.0]}, {"index": 1, "embedding": ["x"]}]},
        {"vectors": []},
    ],
)
def test_embed_refuses_an_answer_it_cannot_use(data: dict[str, Any]) -> None:
    client, _ = connect(lambda request: httpx.Response(200, json=data))
    with pytest.raises(LLMError):
        client.embed(["a", "b"])


def test_count_tokens_by_ratio() -> None:
    client, server = connect(chat_answer(), {"context.chars_per_token": 4})
    assert client.count_tokens("") == 0
    assert client.count_tokens("abcd") == 1
    assert client.count_tokens("abcde") == 2
    assert server.requests == []
    with pytest.raises(ValueError):
        client.count_tokens(None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("http://localhost:8000/v1", "http://localhost:8000/tokenize"),
        ("http://localhost:8000/v1/", "http://localhost:8000/tokenize"),
        ("http://localhost:8000/serving/v1", "http://localhost:8000/serving/tokenize"),
        ("http://localhost:8000", "http://localhost:8000/tokenize"),
    ],
)
def test_count_tokens_by_server_posts_to_tokenize_beside_v1(base_url: str, expected: str) -> None:
    client, server = connect(
        lambda request: httpx.Response(200, json={"count": 5, "tokens": [1, 2, 3]}),
        {"context.token_count_method": "server", "endpoint.base_url": base_url},
    )
    assert client.count_tokens("hello there") == 3
    request = server.requests[0]
    assert request.url == httpx.URL(expected)
    assert json.loads(request.content) == {"model": "example/model-small", "prompt": "hello there"}


def test_count_tokens_by_server_reads_count_when_there_is_no_token_list() -> None:
    client, _ = connect(
        lambda request: httpx.Response(200, json={"count": 9}),
        {"context.token_count_method": "server"},
    )
    assert client.count_tokens("x") == 9
    client, _ = connect(
        lambda request: httpx.Response(200, json={"length": 9}),
        {"context.token_count_method": "server"},
    )
    with pytest.raises(LLMError, match="no token count"):
        client.count_tokens("x")


# ------------------------------------------------------------------ lifecycle and network


def test_the_context_manager_closes_the_client() -> None:
    server = Server(chat_answer())
    with LLM(make(), mode="local", transport=httpx.MockTransport(server)) as client:
        client.chat(USER)
    with pytest.raises(RuntimeError):
        client.chat(USER)
    client.close()  # a second close is harmless


def test_llm_never_imports_the_archive_client() -> None:
    tree = ast.parse(Path(llm_module.__file__ or "").read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
            imported.update(f"{node.module}.{alias.name}" for alias in node.names)
    assert "httpx" in imported  # the scan sees the module's imports
    assert not {"pastsearch.net", "pastsearch.app", "pastsearch.cli"} & imported


class _NoSocket:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("a socket was opened")


def test_no_socket_is_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", _NoSocket)
    profile: Profile = load_all()["local-16gb-qwen3.5-9b"]
    server = Server(chat_answer('{"answer": "trains"}'))
    with LLM(profile, mode="shared", transport=httpx.MockTransport(server)) as client:
        reply = client.chat(USER, schema=SCHEMA)
        assert reply.parsed == {"answer": "trains"}
        assert client.count_tokens("abcdefg") == 2
    assert len(server.requests) == 1
