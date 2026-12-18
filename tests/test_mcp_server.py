"""The MCP server (Track C contract section 10). Offline: no socket is opened, nothing sleeps.

Three kinds of test:

- in memory, with fastmcp's own client on the server of one mode and the stand-ins of
  ``tests/trackc_standins.py``;
- over HTTP, with Starlette's ``TestClient`` on an app made of the endpoint's route, its lifespan
  and the security-headers middleware, so the gate, the limits and the choice of server by mode
  are the real ones;
- on the real retrieval functions (``tools.BUILD2``) over a store under ``tmp_path``, where every
  request the functions send is answered by an ``httpx.MockTransport`` that fails the test for any
  address it does not expect.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import logging
import types
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool, ToolResult
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.routing import Route
from starlette.testclient import TestClient

from pastsearch import __version__, envelope, mcp_server, tools
from pastsearch.config import Config
from pastsearch.httpsec import (
    API_CSP,
    SCOPE_CALLER_KEY,
    SCOPE_TAGS_KEY,
    SECURITY_HEADERS,
    Caller,
    Gate,
    SecurityHeadersMiddleware,
    ServerSettings,
)
from pastsearch.mcp_server import (
    INSTRUCTIONS,
    MCP_PATH,
    SERVER_NAME,
    McpEndpoint,
    build_mcp,
    make_tool,
    tool_result,
)
from pastsearch.surt import urlkey_guess
from pastsearch.wayback import CDX_FIELDS
from tests import trackc_standins as si

FIXTURES = Path(__file__).parent / "fixtures"
ENVELOPE_KEYS = ["ok", "data", "error", "coverage", "warnings", "request", "api", "version"]
ZEBRA = "https://www.example.com/zebra-2005.html"
RPC_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
PROXIED = {"x-forwarded-for": "203.0.113.9"}
LOOPBACK: dict[str, Any] = {"base_url": "http://127.0.0.1:8000", "client": ("127.0.0.1", 50000)}

SEARCH_PAST_ARGS = {"query": "zebra crossings", "date_from": "2005", "date_to": "2005"}
ANSWER_ARGS = {"question": "zebra crossings", "date_from": "2005", "date_to": "2005"}


def limited_plans(per_minute: int) -> dict[str, dict[str, int]]:
    """Plans whose anonymous callers get ``per_minute`` requests a minute; the rest unlimited."""
    plans = {name: dict(limits) for name, limits in si.UNLIMITED_PLANS.items()}
    plans["anonymous"] = {"per_minute": per_minute, "per_day": 0}
    return plans


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[si.Rig]:
    """A shared-mode rig: an App under tmp_path, the stand-ins, the registry, a runner, a keystore."""
    made = si.make_rig(tmp_path)
    try:
        yield made
    finally:
        made.close()


@pytest.fixture
def local_rig(tmp_path: Path) -> Iterator[si.Rig]:
    """``mode: local`` with the operator's token configured: local mode needs that token."""
    made = si.make_rig(tmp_path, mode="local")
    try:
        yield made
    finally:
        made.close()


@pytest.fixture
def own_machine_rig(tmp_path: Path) -> Iterator[si.Rig]:
    """``mode: local`` and no token configured at all.

    Only then does ``mode.request_mode`` take a loopback caller without a token for the
    operator: once any token exists, a proxy that adds no header could not be told from one.
    The mock transport answers every host, because a local search looks at the live page.
    """
    made = si.make_rig(tmp_path, mode="local", operator_token=None, respond=si.open_responder())
    try:
        yield made
    finally:
        made.close()


# What the stand-ins record besides the tool functions themselves.
PLUMBING = frozenset({"ensure_budget", "window_of", "wayback_of", "answers_of", "lanes_of"})


def tool_calls(rig: si.Rig) -> list[str]:
    """The retrieval functions the stand-ins were asked for, in order, without the plumbing."""
    return [name for name in rig.standins.names() if name not in PLUMBING]


def make_endpoint(rig: si.Rig, **settings: Any) -> McpEndpoint:
    """The endpoint over a rig, with the rig's real gate (its config and its keystore)."""
    gate = Gate(rig.app.cfg, rig.keystore)
    return McpEndpoint(rig.registry, rig.runner, gate, ServerSettings(**settings))


def make_asgi(endpoint: McpEndpoint, *wrappers: type) -> Starlette:
    """The parent app of contract 10.5: the route, the lifespan, the security headers."""
    middleware = [Middleware(SecurityHeadersMiddleware), *(Middleware(w) for w in wrappers)]
    return Starlette(routes=[endpoint.route()], lifespan=endpoint.lifespan, middleware=middleware)


def post(
    client: TestClient,
    method: str,
    params: Mapping[str, Any] | None = None,
    *,
    headers: Mapping[str, str] | None = None,
) -> httpx.Response:
    """One JSON-RPC message in one POST to /mcp."""
    message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": dict(params or {})}
    return client.post(MCP_PATH, headers={**RPC_HEADERS, **(headers or {})}, json=message)


def listed(client: TestClient, headers: Mapping[str, str] | None = None) -> list[str]:
    """The tool names ``tools/list`` gives this caller."""
    response = post(client, "tools/list", headers=headers)
    assert response.status_code == 200, response.text
    return [tool["name"] for tool in response.json()["result"]["tools"]]


def call(
    client: TestClient,
    name: str,
    arguments: Mapping[str, Any],
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The JSON-RPC result of one ``tools/call``."""
    response = post(
        client, "tools/call", {"name": name, "arguments": dict(arguments)}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


async def call_each(client: Client, names: tuple[str, ...]) -> dict[str, Any]:
    """Call every tool in ``names`` once with valid arguments; the results by tool name.

    ``search_past`` runs first for the answer id and hit id that ``trails`` takes, and
    ``answer_past`` before ``verify_answer``, which checks the answer it gave.
    """
    found = await client.call_tool("search_past", SEARCH_PAST_ARGS, raise_on_error=False)
    data = found.structured_content["data"]
    ids = {"answer_id": data["answer_id"], "hit_id": data["hits"][0]["hit_id"]}
    answered = await client.call_tool("answer_past", ANSWER_ARGS, raise_on_error=False)
    arguments: dict[str, dict[str, Any]] = {
        "search_past": SEARCH_PAST_ARGS,
        "search": {"query": "zebra crossings"},
        "fetch": {"url": ZEBRA, "when": "2005-06-01"},
        "history": {"url": ZEBRA},
        "host_as_of": {"host": "www.example.com", "date_from": "2005"},
        "timeline": {"query": "zebra crossings", "date_from": "2005", "date_to": "2005"},
        "trails": ids,
        "answer_past": ANSWER_ARGS,
        "verify_answer": {"answer": answered.structured_content["data"]["answer"]},
        "coverage": {},
    }
    assert set(names) <= set(arguments)
    results = {"search_past": found, "answer_past": answered}
    for name in names:
        if name not in results:
            results[name] = await client.call_tool(name, arguments[name], raise_on_error=False)
    return {name: results[name] for name in names}


def kind_of(result: Mapping[str, Any]) -> str | None:
    """The error kind in the envelope of a JSON-RPC tool result, or None for a success."""
    error = result["structuredContent"]["error"]
    return None if error is None else error["kind"]


# ------------------------------------------------------------- the pieces


def test_tool_result_carries_the_envelope_as_text_and_as_structured_content() -> None:
    good = envelope.ok({"hits": [], "note": "café"}, request={"tool": "search", "mode": "shared"})
    result = tool_result(good)
    assert result.is_error is False
    assert result.structured_content == good
    assert list(result.structured_content) == ENVELOPE_KEYS
    text = result.content[0].text
    assert json.loads(text) == good
    assert "café" in text and ": " not in text and ", " not in text  # compact, not ASCII-escaped
    bad = tool_result(envelope.error("not_found", "no copy of that address was found"))
    assert bad.is_error is True
    assert bad.structured_content["error"]["kind"] == "not_found"


def test_tool_result_does_not_share_or_change_the_envelope() -> None:
    env = envelope.ok({"n": 1})
    before = copy.deepcopy(env)
    result = tool_result(env)
    assert result.structured_content is not env
    assert env == before


@pytest.mark.parametrize("bad", [None, "text", [], {"data": 1}, {"ok": True, "data": {1, 2}}])
def test_tool_result_refuses_what_is_not_an_envelope(bad: Any) -> None:
    with pytest.raises(ValueError):
        tool_result(bad)


def test_tool_result_takes_any_mapping_and_gives_a_plain_dict() -> None:
    env = envelope.ok({"n": 1}, request={"tool": "coverage", "mode": "shared"})
    result = tool_result(types.MappingProxyType(env))  # a read-only view, not a dict
    assert type(result.structured_content) is dict
    assert result.structured_content == env and list(result.structured_content) == ENVELOPE_KEYS
    assert json.loads(result.content[0].text) == env


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_tool_result_refuses_a_number_json_does_not_have(number: float) -> None:
    # envelope.ok refuses such a number itself, so only an envelope built by hand can hold one.
    # The HTTP API would not send it either (allow_nan=False): the two surfaces answer alike.
    by_hand = {**envelope.ok({}), "data": {"score": number, "note": "quartz"}}
    with pytest.raises(ValueError, match="JSON cannot carry") as raised:
        tool_result(by_hand)
    assert "quartz" not in str(raised.value) and raised.value.__cause__ is None
    assert tool_result(envelope.ok({"score": 0.5})).is_error is False  # the control


def test_make_tool_copies_the_spec_and_forwards_the_call() -> None:
    registry = tools.ToolRegistry()
    spec = registry.spec("fetch")
    seen: list[tuple[str, dict[str, Any], str]] = []

    async def call_tool(name: str, arguments: dict[str, Any], mode: str) -> ToolResult:
        seen.append((name, arguments, mode))
        return tool_result(envelope.ok({"called": True}))

    made = make_tool(spec, "shared", call_tool)
    assert isinstance(made, Tool)
    assert (made.name, made.title) == ("fetch", spec.title)
    assert made.description == spec.description_for("shared")
    assert made.description != spec.description_for("local")  # the mode's own note is in it
    assert made.parameters == spec.parameters
    assert made.annotations.read_only_hint is True
    assert made.annotations.idempotent_hint is False
    assert made.annotations.open_world_hint is True
    # A deep copy: changing the tool's schema leaves the registry's alone.
    made.parameters["properties"]["url"]["description"] = "changed"
    assert spec.parameters["properties"]["url"]["description"] != "changed"
    # run hands the raw arguments on, unvalidated, with the tool's name and the server's mode.
    result = asyncio.run(made.run({"url": ZEBRA, "not_a_parameter": 1}))
    assert seen == [("fetch", {"url": ZEBRA, "not_a_parameter": 1}, "shared")]
    assert result.structured_content["data"] == {"called": True}


def test_bad_modes_are_refused(rig: si.Rig) -> None:
    async def call_tool(name: str, arguments: dict[str, Any], mode: str) -> ToolResult:
        raise AssertionError("not called")

    for mode in ("everywhere", "", "SHARED", None):
        with pytest.raises(ValueError):
            make_tool(rig.registry.spec("search"), mode, call_tool)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            build_mcp(rig.registry, mode, call_tool)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            make_endpoint(rig).server(mode)  # type: ignore[arg-type]


def test_the_endpoint_refuses_a_body_limit_that_is_not_a_positive_whole_number(rig: si.Rig) -> None:
    gate = Gate(rig.app.cfg, rig.keystore)
    for bad in (0, -1, True, 1.5, None):
        settings = types.SimpleNamespace(max_body_bytes=bad, deadline_seconds=90.0)
        with pytest.raises(ValueError, match="max_body_bytes"):
            McpEndpoint(rig.registry, rig.runner, gate, settings)  # type: ignore[arg-type]


def test_the_route_is_the_endpoint_itself_at_the_mcp_path(rig: si.Rig) -> None:
    endpoint = make_endpoint(rig)
    route = endpoint.route()
    assert isinstance(route, Route)
    assert route.path == MCP_PATH == "/mcp"
    assert route.app is endpoint  # taken for an ASGI app, not wrapped as a request handler
    assert route.methods is None  # every method reaches the gate


def test_the_instructions_teach_the_rules_and_match_the_configuration() -> None:
    assert SERVER_NAME == "pastsearch"
    for word in ("search_past", "date_from", "date_to", "replay_url", "coverage", "retry_after_s"):
        assert word in INSTRUCTIONS
    assert "never that it did not exist" in INSTRUCTIONS
    # The number of Archive requests a call may make is the configuration's default cap.
    assert f"limited to {Config().per_answer_cap} per call" in INSTRUCTIONS
    assert "—" not in INSTRUCTIONS and "http" not in INSTRUCTIONS


# -------------------------------------------------------------- in memory


@pytest.mark.parametrize("mode", ["shared", "local"])
def test_each_server_lists_the_tools_of_its_mode_as_the_registry_has_them(
    rig: si.Rig, mode: str
) -> None:
    endpoint = make_endpoint(rig)
    server = endpoint.server(mode)
    assert isinstance(server, FastMCP) and server.name == SERVER_NAME

    async def scenario() -> tuple[list[Any], Any, str | None]:
        async with Client(server) as client:
            return await client.list_tools(), client.server_info, client.instructions

    listed_tools, server_info, instructions = asyncio.run(scenario())
    assert tuple(tool.name for tool in listed_tools) == rig.registry.names(mode)
    assert len(listed_tools) == (9 if mode == "shared" else 10)
    assert ("host_as_of" in {tool.name for tool in listed_tools}) is (mode == "local")
    for tool in listed_tools:
        spec = rig.registry.spec(tool.name)
        assert tool.input_schema == spec.parameters
        assert tool.description == spec.description_for(mode)
        assert tool.title == spec.title
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.idempotent_hint is False
        assert tool.annotations.open_world_hint is True
    assert (server_info.name, server_info.version) == (SERVER_NAME, __version__)
    assert instructions == INSTRUCTIONS


def test_a_server_never_shows_the_text_of_what_a_tool_raised(
    rig: si.Rig, capfd: pytest.CaptureFixture[str]
) -> None:
    # McpEndpoint.call_tool never raises. Should a call_tool ever do so, the server built by
    # build_mcp still keeps the text from the caller (mask_error_details).
    async def call_tool(name: str, arguments: dict[str, Any], mode: str) -> ToolResult:
        raise RuntimeError("secret quartz")

    server = build_mcp(rig.registry, "shared", call_tool)

    async def scenario() -> Any:
        async with Client(server) as client:
            return await client.call_tool("search", {"query": "zebra"}, raise_on_error=False)

    result = asyncio.run(scenario())
    capfd.readouterr()  # fastmcp prints what a tool raised; that is why call_tool must not raise
    assert result.is_error is True
    assert result.content[0].text == "Error calling tool 'search'"
    assert "quartz" not in result.content[0].text and result.structured_content is None


def test_the_two_servers_are_built_once_and_differ_only_by_host_as_of(rig: si.Rig) -> None:
    endpoint = make_endpoint(rig)
    assert endpoint.server("shared") is endpoint.server("shared")
    assert endpoint.server("shared") is not endpoint.server("local")
    assert set(rig.registry.names("local")) - set(rig.registry.names("shared")) == {"host_as_of"}


@pytest.mark.parametrize("mode", ["shared", "local"])
def test_every_tool_called_in_memory_returns_the_envelope(tmp_path: Path, mode: str) -> None:
    rig = si.make_rig(tmp_path, mode=mode, respond=si.open_responder())
    try:
        endpoint = make_endpoint(rig)
        names = rig.registry.names(mode)

        async def scenario() -> dict[str, Any]:
            async with Client(endpoint.server(mode)) as client:
                return await call_each(client, names)

        results = asyncio.run(scenario())
        assert tuple(results) == names
        for name, result in results.items():
            env = result.structured_content
            assert list(env) == ENVELOPE_KEYS, name
            assert env["ok"] is True, (name, env["error"])
            assert result.is_error is False
            assert json.loads(result.content[0].text) == env
            assert len(result.content) == 1
        assert results["coverage"].structured_content["data"]["tools"] == list(names)
        assert results["coverage"].structured_content["data"]["mode"] == mode
        # Every tool body ran on the server's one worker thread, in the server's mode.
        assert rig.standins.calls
        assert {c.thread for c in rig.standins.calls} == {rig.standins.calls[0].thread}
        assert rig.standins.calls[0].thread.startswith("pastsearch-tool")
        fetches = [c for c in rig.standins.calls if c.name == "fetch"]
        searches = [c for c in rig.standins.calls if c.name == "search_past"]
        assert fetches and all(c.kwargs["mode"] == mode for c in fetches)
        assert searches and all(c.args[6] == mode for c in searches)
        text_shown = results["fetch"].structured_content["data"]["text"]
        assert (text_shown == "") is (mode == "shared")  # no full text on a shared server
    finally:
        rig.close()


def test_an_error_envelope_is_an_error_result(tmp_path: Path) -> None:
    plan = si.Plan(fail={"fetch": si.StandinNotArchived()})
    rig = si.make_rig(tmp_path, plan=plan)
    try:
        endpoint = make_endpoint(rig)

        async def scenario() -> tuple[Any, str]:
            async with Client(endpoint.server("shared")) as client:
                quiet = await client.call_tool("fetch", {"url": ZEBRA}, raise_on_error=False)
                with pytest.raises(ToolError) as raised:  # the default: an error result raises
                    await client.call_tool("fetch", {"url": ZEBRA})
                return quiet, str(raised.value)

        result, raised_text = asyncio.run(scenario())
        env = result.structured_content
        assert result.is_error is True
        assert list(env) == ENVELOPE_KEYS
        assert env["ok"] is False and env["error"]["kind"] == "not_found"
        assert json.loads(result.content[0].text) == env
        assert json.loads(raised_text) == env  # the raised text is the same envelope
    finally:
        rig.close()


def test_bad_arguments_are_refused_by_the_registry_not_by_fastmcp(rig: si.Rig) -> None:
    endpoint = make_endpoint(rig)

    async def scenario() -> list[Any]:
        async with Client(endpoint.server("shared")) as client:
            return [
                await client.call_tool("search", args, raise_on_error=False)
                for args in ({}, {"query": "zebra", "colour": "striped"}, {"query": 7})
            ]

    missing, unknown, wrong = asyncio.run(scenario())
    for result in (missing, unknown, wrong):
        assert result.is_error is True
        assert result.structured_content["error"]["kind"] == "bad_request"
    assert missing.structured_content["error"]["message"] == "query is required"
    assert unknown.structured_content["error"]["message"] == "unknown parameter colour"
    assert rig.standins.calls == []


def test_host_as_of_does_not_exist_on_the_shared_server(rig: si.Rig) -> None:
    endpoint = make_endpoint(rig)
    arguments = {"host": "www.example.com", "date_from": "2005"}

    async def on(mode: str) -> Any:
        async with Client(endpoint.server(mode)) as client:
            return await client.call_tool("host_as_of", arguments)

    with pytest.raises(ToolError, match="Unknown tool"):
        asyncio.run(on("shared"))
    assert rig.standins.calls == []
    # The control: the local server holds it, and the stand-in is reached.
    result = asyncio.run(on("local"))
    assert result.structured_content["ok"] is True
    assert "wayback.host_captures" in rig.standins.names()


def test_a_call_in_memory_is_metered_as_an_anonymous_mcp_call(rig: si.Rig) -> None:
    endpoint = make_endpoint(rig)

    async def scenario() -> None:
        async with Client(endpoint.server("shared")) as client:
            await client.call_tool("search", {"query": "zebra crossings"})

    asyncio.run(scenario())
    rows = rig.keystore.usage_report("2026-03")
    assert [(r["route"], r["plan"], r["calls"], r["results"]) for r in rows] == [
        ("mcp:search", "anonymous", 1, 3)
    ]


# ---------------------------------------------------------------- over HTTP


def test_initialize_then_list_then_call_over_http(rig: si.Rig) -> None:
    with TestClient(make_asgi(make_endpoint(rig))) as client:
        hello = post(
            client,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        )
        assert hello.status_code == 200
        assert hello.headers["content-type"].startswith("application/json")
        assert "mcp-session-id" not in hello.headers  # stateless: every POST stands alone
        info = hello.json()["result"]
        assert info["serverInfo"] == {"name": SERVER_NAME, "version": __version__}
        assert info["instructions"] == INSTRUCTIONS
        versioned = {"mcp-protocol-version": info["protocolVersion"]}
        response = post(client, "tools/list", headers=versioned)
        described = {tool["name"]: tool for tool in response.json()["result"]["tools"]}
        assert tuple(described) == rig.registry.names("shared")
        for name, tool in described.items():
            spec = rig.registry.spec(name)
            assert tool["inputSchema"] == spec.parameters
            assert tool["description"] == spec.description_for("shared")
            assert tool["title"] == spec.title
            assert tool["annotations"]["readOnlyHint"] is True
        result = call(client, "search", {"query": "zebra crossings"}, versioned)
        assert result["isError"] is False
        assert list(result["structuredContent"]) == ENVELOPE_KEYS
        assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
        assert result["structuredContent"]["request"]["mode"] == "shared"
        # Nothing else is offered by the server.
        assert post(client, "resources/list").json()["result"] == {"resources": []}
        assert post(client, "prompts/list").json()["result"] == {"prompts": []}
    assert tool_calls(rig) == ["search"]
    assert rig.standins.calls[0].thread.startswith("pastsearch-tool")


def test_the_tool_list_follows_the_token_of_each_request(local_rig: si.Rig) -> None:
    rig = local_rig
    shared_names, local_names = rig.registry.names("shared"), rig.registry.names("local")
    assert len(shared_names) == 9 and len(local_names) == 10
    asgi = make_asgi(make_endpoint(rig))
    operator = {"authorization": f"Bearer {si.OPERATOR_TOKEN}"}
    issued = {"authorization": f"Bearer {si.issue_token(rig.keystore)}"}
    # From elsewhere (not loopback): shared without a token, local with the operator's token.
    with TestClient(asgi) as client:
        assert tuple(listed(client)) == shared_names
        assert tuple(listed(client, operator)) == local_names
        assert tuple(listed(client)) == shared_names  # the token did not stick to the connection
        assert (
            tuple(listed(client, issued)) == shared_names
        )  # an issued token is not the operator's
        # A valid token through a proxy is accepted, and the proxy still makes the request shared.
        assert tuple(listed(client, {**operator, **PROXIED})) == shared_names
    # With a token configured, being on loopback is not enough: only the token gives local mode.
    with TestClient(asgi, **LOOPBACK) as client:
        assert tuple(listed(client)) == shared_names
        assert tuple(listed(client, operator)) == local_names


def test_the_tool_list_follows_the_address_when_no_token_is_configured(
    own_machine_rig: si.Rig,
) -> None:
    rig = own_machine_rig
    shared_names, local_names = rig.registry.names("shared"), rig.registry.names("local")
    asgi = make_asgi(make_endpoint(rig))
    # On the operator's own machine: local without a token, shared once a proxy is in the way.
    with TestClient(asgi, **LOOPBACK) as client:
        assert tuple(listed(client)) == local_names
        assert tuple(listed(client, PROXIED)) == shared_names
        assert tuple(listed(client)) == local_names  # each request is decided on its own
        other_site = {"sec-fetch-site": "cross-site"}
        assert post(client, "tools/list", headers=other_site).status_code == 403
    with TestClient(asgi) as client:  # the same server reached from another machine
        assert tuple(listed(client)) == shared_names


def test_a_shared_configuration_never_serves_the_local_list(rig: si.Rig) -> None:
    operator = {"authorization": f"Bearer {si.OPERATOR_TOKEN}"}
    with TestClient(make_asgi(make_endpoint(rig)), **LOOPBACK) as client:
        assert tuple(listed(client)) == rig.registry.names("shared")
        assert tuple(listed(client, operator)) == rig.registry.names("shared")
        result = call(
            client, "host_as_of", {"host": "www.example.com", "date_from": "2005"}, operator
        )
        assert result["isError"] is True
    assert rig.standins.calls == []


def test_host_as_of_from_a_shared_caller_is_an_unknown_tool(own_machine_rig: si.Rig) -> None:
    rig = own_machine_rig
    arguments = {"host": "www.example.com", "date_from": "2005"}
    with TestClient(make_asgi(make_endpoint(rig)), **LOOPBACK) as client:
        refused = call(client, "host_as_of", arguments, PROXIED)
        assert refused["isError"] is True
        assert refused["content"][0]["text"] == "Unknown tool: 'host_as_of'"
        assert "structuredContent" not in refused
        assert rig.standins.calls == [] and rig.server.calls == 0
        # The control: the same call without the proxy header is local and is served.
        served = call(client, "host_as_of", arguments)
        assert served["isError"] is False and served["structuredContent"]["ok"] is True
        assert served["structuredContent"]["request"]["mode"] == "local"
    assert tool_calls(rig) == ["wayback.host_captures"]


def test_the_mode_passed_to_the_tools_is_the_mode_of_the_request(
    own_machine_rig: si.Rig,
) -> None:
    rig = own_machine_rig
    with TestClient(make_asgi(make_endpoint(rig)), **LOOPBACK) as client:
        shared = call(client, "search_past", SEARCH_PAST_ARGS, PROXIED)
        local = call(client, "search_past", SEARCH_PAST_ARGS)
    assert shared["structuredContent"]["request"]["mode"] == "shared"
    assert local["structuredContent"]["request"]["mode"] == "local"
    assert [c.args[6] for c in rig.standins.calls if c.name == "search_past"] == ["shared", "local"]
    # Only the local answer holds the lane that may not be served on a shared server.
    assert "delicious" not in json.dumps(shared["structuredContent"]["data"])
    assert "delicious" in json.dumps(local["structuredContent"]["data"])


def test_an_invalid_token_is_401_and_nothing_is_forwarded(rig: si.Rig) -> None:
    with TestClient(make_asgi(make_endpoint(rig))) as client:
        for headers in (
            {"authorization": "Bearer not-a-token-of-this-server"},
            {"authorization": "Basic abc"},
        ):
            response = post(
                client,
                "tools/call",
                {"name": "search", "arguments": {"query": "zebra"}},
                headers=headers,
            )
            assert response.status_code == 401
            assert response.headers["www-authenticate"] == 'Bearer realm="pastsearch"'
            body = response.json()
            assert list(body) == ENVELOPE_KEYS and body["error"]["kind"] == "unauthorized"
        assert client.get(MCP_PATH, headers={"authorization": "Bearer nope"}).status_code == 401
    assert rig.standins.calls == []


def test_a_server_that_needs_a_token_refuses_a_call_without_one(tmp_path: Path) -> None:
    rig = si.make_rig(tmp_path, require_token=True)
    try:
        operator = {"authorization": f"Bearer {si.OPERATOR_TOKEN}"}
        issued = {"authorization": f"Bearer {si.issue_token(rig.keystore)}"}
        with TestClient(make_asgi(make_endpoint(rig))) as client:
            assert post(client, "tools/list").status_code == 401
            assert tuple(listed(client, operator)) == rig.registry.names("shared")
            assert tuple(listed(client, issued)) == rig.registry.names("shared")
    finally:
        rig.close()


def test_past_the_plans_limit_the_answer_is_429_with_retry_after(tmp_path: Path) -> None:
    rig = si.make_rig(tmp_path, plans=limited_plans(1))
    try:
        with TestClient(make_asgi(make_endpoint(rig))) as client:
            assert post(client, "tools/list").status_code == 200
            refused = post(client, "tools/list")
            assert refused.status_code == 429
            assert int(refused.headers["retry-after"]) >= 1
            body = refused.json()
            assert body["error"]["kind"] == "rate_limited"
            assert body["error"]["retry_after_s"] == int(refused.headers["retry-after"])
    finally:
        rig.close()


def test_get_and_delete_are_405_and_every_answer_carries_the_security_headers(
    tmp_path: Path,
) -> None:
    rig = si.make_rig(tmp_path, plans=limited_plans(4))
    try:
        with TestClient(make_asgi(make_endpoint(rig))) as client:
            got = client.get(MCP_PATH, headers=RPC_HEADERS)
            assert got.status_code == 405 and "POST" in got.headers["allow"]
            deleted = client.delete(MCP_PATH, headers=RPC_HEADERS)
            assert deleted.status_code == 405
            answers = [
                got,
                deleted,
                post(client, "tools/list"),
                post(client, "tools/call", {"name": "search", "arguments": {"query": "zebra"}}),
                post(client, "tools/list"),  # the fifth request of the minute: 429
                post(client, "tools/list", headers={"authorization": "Bearer nope"}),
            ]
            assert [r.status_code for r in answers] == [405, 405, 200, 200, 429, 401]
            for response in answers:
                for name, value in SECURITY_HEADERS:
                    assert response.headers[name] == value, (response.status_code, name)
                assert response.headers["content-security-policy"] == API_CSP
                assert response.headers["cache-control"] == "no-store"
    finally:
        rig.close()


def test_one_post_counts_once_against_the_plan(tmp_path: Path) -> None:
    rig = si.make_rig(tmp_path, plans=limited_plans(3))
    try:
        with TestClient(make_asgi(make_endpoint(rig))) as client:
            message = {"name": "search", "arguments": {"query": "zebra crossings"}}
            statuses = [post(client, "tools/call", message).status_code for _ in range(4)]
        # Were a call admitted twice (by the endpoint and again by the tool), the second POST
        # would already be the last one answered.
        assert statuses == [200, 200, 200, 429]
        assert tool_calls(rig) == ["search", "search", "search"]
    finally:
        rig.close()


class _RecordingGate:
    """The rig's real gate, noting the route name of every admit and meter."""

    def __init__(self, gate: Gate) -> None:
        self.gate = gate
        self.admitted: list[str] = []
        self.metered: list[str] = []

    async def admit(self, scope: Any, route: str) -> Caller:
        self.admitted.append(route)
        return await self.gate.admit(scope, route)

    async def meter(self, caller: Caller, route: str, **counts: int) -> None:
        self.metered.append(route)
        await self.gate.meter(caller, route, **counts)


def test_every_request_is_admitted_once_as_mcp_and_a_call_metered_as_its_tool(rig: si.Rig) -> None:
    gate = _RecordingGate(Gate(rig.app.cfg, rig.keystore))
    endpoint = McpEndpoint(rig.registry, rig.runner, gate, ServerSettings())  # type: ignore[arg-type]
    with TestClient(make_asgi(endpoint)) as client:
        assert listed(client)
        assert call(client, "search", {"query": "zebra crossings"})["isError"] is False
        assert client.get(MCP_PATH).status_code == 405
        assert call(client, "no_such_tool", {})["isError"] is True
    # One admit for each HTTP request, whatever it carried, always under the endpoint's own route
    # name; only the tool call that ran is metered, under the tool's.
    assert gate.admitted == ["/mcp"] * 4
    assert gate.metered == ["mcp:search"]
    assert "/mcp" in tools.route_names() and "mcp:search" in tools.route_names()


def test_host_and_origin_are_judged_by_the_gate_not_by_fastmcp(rig: si.Rig) -> None:
    # A reverse proxy in front of a loopback bind passes on the public Host, and a browser page
    # sends its Origin. fastmcp's own Host and Origin guard would answer 421 or 403 here; it is
    # off, because mode.request_mode owns those rules, and what they decide is the mode.
    through_proxy = {"host": "pastsearch.example.org", **PROXIED}
    from_a_page = {"origin": "https://app.example.net"}
    with TestClient(make_asgi(make_endpoint(rig)), **LOOPBACK) as client:
        assert tuple(listed(client, through_proxy)) == rig.registry.names("shared")
        assert tuple(listed(client, from_a_page)) == rig.registry.names("shared")
        assert tuple(listed(client, {**through_proxy, **from_a_page})) == rig.registry.names(
            "shared"
        )


def test_a_page_of_another_site_never_gets_the_local_list(own_machine_rig: si.Rig) -> None:
    rig = own_machine_rig
    with TestClient(make_asgi(make_endpoint(rig)), **LOOPBACK) as client:
        assert tuple(listed(client)) == rig.registry.names("local")  # the control
        from_a_page = {"origin": "https://app.example.net"}
        assert tuple(listed(client, from_a_page)) == rig.registry.names("shared")
        rebound = {"host": "pastsearch.example.org"}  # a name that only resolves to loopback
        assert tuple(listed(client, rebound)) == rig.registry.names("shared")


def test_a_batch_of_calls_in_one_post_is_refused(rig: si.Rig) -> None:
    one = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "search", "arguments": {"query": "zebra crossings"}},
    }
    with TestClient(make_asgi(make_endpoint(rig))) as client:
        for version in (None, "2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "2026-07-28"):
            headers = dict(RPC_HEADERS)
            if version is not None:
                headers["mcp-protocol-version"] = version
            response = client.post(MCP_PATH, headers=headers, json=[one, {**one, "id": 2}])
            assert response.status_code == 400
        # The control: the same message alone is served.
        assert client.post(MCP_PATH, headers=RPC_HEADERS, json=one).status_code == 200
    assert tool_calls(rig) == ["search"]


def test_a_call_without_initialize_is_gated_and_metered_like_any_other(tmp_path: Path) -> None:
    rig = si.make_rig(tmp_path, plans=limited_plans(2))
    try:
        with TestClient(make_asgi(make_endpoint(rig))) as client:
            first = call(client, "search", {"query": "zebra crossings"})  # no initialize before
            assert first["isError"] is False
            unauthorized = post(
                client,
                "tools/call",
                {"name": "search", "arguments": {"query": "zebra crossings"}},
                headers={"authorization": "Bearer nope"},
            )
            assert unauthorized.status_code == 401  # refused before the limit is touched
            assert post(client, "tools/list").status_code == 200
            assert post(client, "tools/list").status_code == 429
        rows = rig.keystore.usage_report("2026-03")
        assert [(r["route"], r["calls"], r["results"]) for r in rows] == [("mcp:search", 1, 3)]
    finally:
        rig.close()


def test_the_callers_daily_share_of_archive_requests_holds_over_mcp(tmp_path: Path) -> None:
    rig = si.make_rig(tmp_path, plan=si.Plan(archive_requests=3), caller_upstream_per_day=5)
    try:
        operator = {"authorization": f"Bearer {si.OPERATOR_TOKEN}"}
        with TestClient(make_asgi(make_endpoint(rig))) as client:
            first = call(client, "fetch", {"url": ZEBRA})
            second = call(client, "fetch", {"url": ZEBRA})
            sent = rig.server.calls
            third = call(client, "fetch", {"url": ZEBRA})
            assert rig.server.calls == sent  # the refused call sent nothing
            assert first["isError"] is False and second["isError"] is False
            assert third["isError"] is True and kind_of(third) == "rate_limited"
            error = third["structuredContent"]["error"]
            assert error["message"] == tools.CALLER_UPSTREAM_MESSAGE
            assert error["retry_after_s"] >= 1
            # A tool that sends nothing still answers that caller; the operator has no share.
            assert call(client, "search", {"query": "zebra crossings"})["isError"] is False
            assert call(client, "fetch", {"url": ZEBRA}, operator)["isError"] is False
        assert tool_calls(rig).count("fetch") == 3
        assert sent == 8  # two calls, each the availability request and three more
    finally:
        rig.close()


def test_a_body_over_the_limit_is_413_and_no_tool_runs(rig: si.Rig) -> None:
    endpoint = make_endpoint(rig, max_body_bytes=1024)
    with TestClient(make_asgi(endpoint)) as client:
        big = {"name": "search", "arguments": {"query": "z" * 2000}}
        assert post(client, "tools/call", big).status_code == 413

        def chunks() -> Iterator[bytes]:  # no Content-Length: the limit is counted as it arrives
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": big})
            for start in range(0, len(body), 100):
                yield body[start : start + 100].encode()

        assert client.post(MCP_PATH, headers=RPC_HEADERS, content=chunks()).status_code == 413
        # The control: a body under the limit is served by the same endpoint.
        assert call(client, "search", {"query": "zebra crossings"})["isError"] is False
    assert tool_calls(rig) == ["search"]


def test_the_body_is_read_through_bounded_receive(
    rig: si.Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrapped: list[Any] = []
    real = mcp_server.bounded_receive

    def recording(receive: Any, **kwargs: Any) -> Any:
        wrapped.append(kwargs)
        return real(receive, **kwargs)

    monkeypatch.setattr(mcp_server, "bounded_receive", recording)
    with TestClient(make_asgi(make_endpoint(rig))) as client:
        assert listed(client)
        refused = post(client, "tools/list", headers={"authorization": "Bearer nope"})
        assert refused.status_code == 401
    assert wrapped == [{}]  # once for the forwarded request, with the default time; not for the 401


def test_call_tool_never_raises_and_never_shows_what_went_wrong(
    rig: si.Rig,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("secret quartz")

    monkeypatch.setattr(rig.runner, "call", boom)
    caplog.set_level(logging.DEBUG)
    with TestClient(make_asgi(make_endpoint(rig))) as client:
        response = post(client, "tools/call", {"name": "search", "arguments": {"query": "zebra"}})
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True and kind_of(result) == "internal"
    assert result["structuredContent"]["request"] == {"tool": "search", "mode": "shared"}
    assert list(result["structuredContent"]) == ENVELOPE_KEYS
    captured = capfd.readouterr()
    assert "quartz" not in response.text
    assert "quartz" not in captured.out and "quartz" not in captured.err
    assert "quartz" not in caplog.text
    assert "Traceback" not in captured.err
    # What is logged: the tool's name and the exception's type, nothing of its text.
    ours = [r for r in caplog.records if r.name == "pastsearch.mcp_server"]
    assert [r.getMessage() for r in ours] == [
        "pastsearch: MCP tool search failed with RuntimeError"
    ]
    assert ours[0].levelno == logging.WARNING


def test_a_failing_meter_does_not_reach_the_caller_either(
    rig: si.Rig, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    endpoint = make_endpoint(rig)

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("secret quartz")

    monkeypatch.setattr(endpoint._gate, "meter", boom)

    async def scenario() -> Any:
        async with Client(endpoint.server("shared")) as client:
            return await client.call_tool("search", {"query": "zebra"}, raise_on_error=False)

    result = asyncio.run(scenario())
    assert result.is_error is True
    assert result.structured_content["error"]["kind"] == "internal"
    assert "quartz" not in result.content[0].text
    assert "quartz" not in capfd.readouterr().err


def test_a_call_that_did_not_pass_the_gate_is_never_served(
    rig: si.Rig, caplog: pytest.LogCaptureFixture
) -> None:
    endpoint = make_endpoint(rig)
    # The shared server's own HTTP app, reached directly: no gate ran, the scope has no caller.
    bare = endpoint.server("shared").http_app(
        path=MCP_PATH, stateless_http=True, json_response=True
    )
    with TestClient(bare) as client:
        result = call(client, "search", {"query": "zebra crossings"})
    assert result["isError"] is True and kind_of(result) == "internal"
    assert result["structuredContent"]["error"]["message"] == "the request could not be served"
    assert rig.standins.calls == [] and rig.server.calls == 0
    assert "pastsearch: an MCP call reached a tool without a caller" in caplog.text
    assert rig.keystore.usage_report("2026-03") == []


class _ForgedLocalCaller:
    """A layer in front of the endpoint that claims the request is the operator's, in local mode."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            scope[SCOPE_CALLER_KEY] = Caller(None, False, True, "local", None)
        await self.app(scope, receive, send)


def test_the_endpoint_replaces_a_caller_an_earlier_layer_put_in_the_scope(
    local_rig: si.Rig,
) -> None:
    rig = local_rig
    with TestClient(make_asgi(make_endpoint(rig), _ForgedLocalCaller)) as client:
        assert tuple(listed(client)) == rig.registry.names("shared")  # not loopback: shared
        result = call(client, "search_past", SEARCH_PAST_ARGS)
    # With the forged caller left in place the call would be refused (local caller, shared server).
    assert result["isError"] is False
    assert result["structuredContent"]["request"]["mode"] == "shared"
    assert [c.args[6] for c in rig.standins.calls if c.name == "search_past"] == ["shared"]


class _SharedCallerOnly:
    """Stands where the endpoint stands, but always says the caller is in shared mode."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            scope[SCOPE_CALLER_KEY] = Caller(None, False, False, "shared", "a" + "0" * 64)
        await self.app(scope, receive, send)


def test_a_shared_caller_that_reaches_the_local_server_is_refused(rig: si.Rig) -> None:
    endpoint = make_endpoint(rig)
    # Cannot happen through the endpoint, which picks the server by the caller's mode. Built by
    # hand here: the local server's own app behind a layer that names a shared caller.
    local_app = endpoint.server("local").http_app(
        path=MCP_PATH, stateless_http=True, json_response=True
    )
    local_app.add_middleware(_SharedCallerOnly)
    with TestClient(local_app) as client:
        result = call(client, "host_as_of", {"host": "www.example.com", "date_from": "2005"})
        # A tool both servers hold is refused as well: the runner would have run this one.
        both = call(client, "search", {"query": "zebra crossings"})
    assert result["isError"] is True and kind_of(result) == "forbidden_mode"
    assert result["structuredContent"]["request"] == {"tool": "host_as_of", "mode": "shared"}
    assert both["isError"] is True and kind_of(both) == "forbidden_mode"
    assert both["structuredContent"]["error"]["message"] == (
        "this tool is not served in this connection's mode"
    )
    assert both["structuredContent"]["request"] == {"tool": "search", "mode": "shared"}
    assert rig.standins.calls == [] and rig.server.calls == 0
    assert rig.keystore.usage_report("2026-03") == []  # a refused crossing is not metered


def test_a_local_caller_that_reaches_the_shared_server_is_refused(rig: si.Rig) -> None:
    endpoint = make_endpoint(rig)
    # The other way round, built by hand like the test above: the shared server's own app behind
    # a layer that names a local caller.
    shared_app = endpoint.server("shared").http_app(
        path=MCP_PATH, stateless_http=True, json_response=True
    )
    shared_app.add_middleware(_ForgedLocalCaller)
    with TestClient(shared_app) as client:
        result = call(client, "search_past", SEARCH_PAST_ARGS)
    assert result["isError"] is True and kind_of(result) == "forbidden_mode"
    assert result["structuredContent"]["request"] == {"tool": "search_past", "mode": "local"}
    assert rig.standins.calls == [] and rig.server.calls == 0


def test_usage_is_metered_per_tool_with_no_question_text(rig: si.Rig) -> None:
    with TestClient(make_asgi(make_endpoint(rig))) as client:
        searched = call(
            client, "search_past", {**SEARCH_PAST_ARGS, "query": "zebra crossings quartz"}
        )
        fetched = call(client, "fetch", {"url": ZEBRA + "?quartz=1"})
        refused = call(client, "search", {})  # a refused call is metered too, with no results
        assert searched["isError"] is False and fetched["isError"] is False
        assert kind_of(refused) == "bad_request"
    rows = {r["route"]: r for r in rig.keystore.usage_report("2026-03")}
    assert set(rows) == {"mcp:search_past", "mcp:fetch", "mcp:search"}
    assert all(r["plan"] == "anonymous" and r["calls"] == 1 for r in rows.values())
    assert rows["mcp:search_past"]["results"] == len(searched["structuredContent"]["data"]["hits"])
    assert rows["mcp:search_past"]["results"] == 3
    assert (rows["mcp:fetch"]["results"], rows["mcp:fetch"]["upstream_requests"]) == (1, 1)
    assert (rows["mcp:search"]["results"], rows["mcp:search"]["upstream_requests"]) == (0, 0)
    held = b"".join(
        path.read_bytes() for path in sorted(rig.keystore.path.parent.glob("keys-test.db*"))
    )
    assert held and b"mcp:search_past" in held  # the control: the route names are in there
    assert b"quartz" not in held


def test_the_runner_gets_the_deadline_and_the_callers_key(
    local_rig: si.Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = local_rig
    seen: list[dict[str, Any]] = []
    real_call = rig.runner.call

    async def recording(name: str, args: Any, **kwargs: Any) -> Any:
        seen.append({"name": name, **kwargs})
        return await real_call(name, args, **kwargs)

    monkeypatch.setattr(rig.runner, "call", recording)
    issued = si.issue_token(rig.keystore)
    issued_id = rig.keystore.authenticate(issued).id
    with TestClient(make_asgi(make_endpoint(rig, deadline_seconds=12.5))) as client:
        for headers in (
            None,
            {"authorization": f"Bearer {issued}"},
            {"authorization": f"Bearer {si.OPERATOR_TOKEN}"},
        ):
            assert call(client, "search", {"query": "zebra crossings"}, headers)["isError"] is False
    assert [c["name"] for c in seen] == ["search"] * 3
    assert all(c["deadline_s"] == 12.5 and c["tags"] == {} for c in seen)
    assert [c["mode"] for c in seen] == ["shared", "shared", "local"]
    anonymous, token, operator = (c["caller_key"] for c in seen)
    # An anonymous caller is counted by the day's pseudonym of its address prefix, an issued
    # token by its id, and the operator not at all.
    assert anonymous == "a" + rig.keystore.anonymous_id("testclient")
    assert token == f"t{issued_id}"
    assert operator is None


def test_no_log_line_holds_a_question_an_address_or_a_callers_tool_name(
    rig: si.Rig, caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str]
) -> None:
    # The HTTP client logs the address of each request it sends at INFO, and a server holds it
    # at WARNING for that reason (httpsec.quiet_library_loggers, tested there). So do these two.
    caplog.set_level(logging.WARNING, logger="httpx")
    caplog.set_level(logging.WARNING, logger="httpcore")
    # Every other logger at DEBUG, fastmcp's and the MCP library's included. This call comes
    # last because each set_level also sets the level of the capturing handler.
    caplog.set_level(logging.DEBUG)
    with TestClient(make_asgi(make_endpoint(rig))) as client:
        searched = call(client, "search_past", {**SEARCH_PAST_ARGS, "query": "zebra quartz"})
        answered = call(client, "answer_past", {**ANSWER_ARGS, "question": "why quartz"})
        fetched = call(client, "fetch", {"url": "https://www.example.com/quartz.html"})
        refused = call(client, "search", {"query": "quartz", "quartz_parameter": 1})
        unknown = call(client, "quartz_tool", {"query": "quartz"})
        post(client, "logging/setLevel", {"level": "debug"})  # asks only for the client's own log
        again = call(client, "search", {"query": "more quartz"})
    assert searched["isError"] is False and answered["isError"] is False
    assert fetched["isError"] is False and again["isError"] is False
    assert kind_of(refused) == "bad_request"
    assert unknown["content"][0]["text"] == "Unknown tool: 'quartz_tool'"  # told to the caller only
    captured = capfd.readouterr()
    by_logger = {record.name.split(".")[0] for record in caplog.records}
    assert "mcp" in by_logger  # the control: the MCP library did log at this level
    assert "quartz" not in caplog.text
    assert "quartz" not in captured.out and "quartz" not in captured.err


class _DemoFaultTag:
    """What the demo's middleware does: put tags for the tool call in the scope."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            scope[SCOPE_TAGS_KEY] = {"demo_fault": "timeout"}
        await self.app(scope, receive, send)


def test_tags_in_the_scope_reach_the_tool_on_the_worker_thread(rig: si.Rig) -> None:
    seen: list[dict[str, str]] = []

    def search(app: Any, query: str, limit: int = 20, mode: str = "shared") -> dict[str, Any]:
        seen.append(dict(tools.current_tags()))
        return rig.standins.search(app, query, limit, mode)

    retrieval = dataclasses.replace(rig.standins.retrieval(), search=search)
    runner = tools.ToolRunner(rig.app, rig.registry, retrieval)
    try:
        gate = Gate(rig.app.cfg, rig.keystore)
        endpoint = McpEndpoint(rig.registry, runner, gate, ServerSettings())
        with TestClient(make_asgi(endpoint, _DemoFaultTag)) as client:
            assert call(client, "search", {"query": "zebra crossings"})["isError"] is False
        with TestClient(make_asgi(endpoint)) as client:  # the control: no tag without the layer
            assert call(client, "search", {"query": "zebra crossings"})["isError"] is False
    finally:
        runner.close()
    assert seen == [{"demo_fault": "timeout"}, {}]


def test_a_scope_that_is_not_http_goes_to_the_shared_app_without_the_gate(rig: si.Rig) -> None:
    class NoGate:
        async def admit(self, scope: Any, route: str) -> Any:
            raise AssertionError("the gate was asked about a scope that is not HTTP")

    endpoint = McpEndpoint(rig.registry, rig.runner, NoGate(), ServerSettings())  # type: ignore[arg-type]
    incoming = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]
    sent: list[str] = []

    async def receive() -> dict[str, Any]:
        return incoming.pop(0)

    async def send(message: Mapping[str, Any]) -> None:
        sent.append(message["type"])

    asyncio.run(endpoint({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send))
    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]


def test_the_lifespan_can_be_entered_again_after_it_ended(rig: si.Rig) -> None:
    asgi = make_asgi(make_endpoint(rig))
    for _ in range(2):
        with TestClient(asgi) as client:
            assert call(client, "search", {"query": "zebra crossings"})["isError"] is False
    assert tool_calls(rig) == ["search", "search"]


def test_a_real_mcp_client_over_streamable_http_is_served_through_the_gate(
    own_machine_rig: si.Rig,
) -> None:
    rig = own_machine_rig
    endpoint = make_endpoint(rig)
    asgi = make_asgi(endpoint)
    host_arguments = {"host": "www.example.com", "date_from": "2005"}

    def transport(peer: str) -> StreamableHttpTransport:
        """fastmcp's own HTTP transport, sent into the app in memory as a caller at ``peer``."""

        def factory(headers: Any = None, **options: Any) -> Any:
            wire = httpx.ASGITransport(app=asgi, client=(peer, 50000))
            return httpx.AsyncClient(transport=wire, headers=headers)

        return StreamableHttpTransport("http://127.0.0.1:8000/mcp", httpx_client_factory=factory)

    async def scenario() -> dict[str, Any]:
        out: dict[str, Any] = {}
        async with endpoint.lifespan(asgi):
            async with Client(transport("127.0.0.1")) as own:  # the operator's own machine
                out["info"] = (own.server_info.name, own.server_info.version, own.instructions)
                out["local"] = tuple(tool.name for tool in await own.list_tools())
                out["hosted"] = await own.call_tool("host_as_of", host_arguments)
            async with Client(transport("203.0.113.9")) as other:  # anyone else
                out["shared"] = tuple(tool.name for tool in await other.list_tools())
                out["searched"] = await other.call_tool("search_past", SEARCH_PAST_ARGS)
                with pytest.raises(ToolError, match="Unknown tool"):
                    await other.call_tool("host_as_of", host_arguments)
        return out

    out = asyncio.run(scenario())
    assert out["info"] == (SERVER_NAME, __version__, INSTRUCTIONS)
    assert out["local"] == rig.registry.names("local")
    assert out["shared"] == rig.registry.names("shared")
    assert out["hosted"].structured_content["request"]["mode"] == "local"
    searched = out["searched"].structured_content
    assert list(searched) == ENVELOPE_KEYS and searched["ok"] is True
    assert searched["request"]["mode"] == "shared"
    assert tool_calls(rig) == ["wayback.host_captures", "search_past"]
    rows = {r["route"]: r["plan"] for r in rig.keystore.usage_report("2026-03")}
    assert rows == {"mcp:host_as_of": "operator", "mcp:search_past": "anonymous"}


# ------------------------------------------ the real retrieval functions

CAPTURE = "20050601000000"
ZEBRA_HTML = (FIXTURES / "mcp_zebra_2005.html").read_bytes()


def cdx_row(ts: str, original: str, digest: str) -> list[str]:
    return [urlkey_guess(original), ts, original, "text/html", "200", digest, "2048"]


class MockArchive:
    """The documented Archive endpoints for one page; any other request fails the test."""

    def __init__(self) -> None:
        self.unexpected: list[str] = []
        self.live_gone = False  # True: the page's own host answers 404 instead of failing the test

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "archive.org" and path == "/wayback/available":
            closest = {
                "status": "200",
                "available": True,
                "url": f"http://web.archive.org/web/{CAPTURE}/{ZEBRA}",
                "timestamp": CAPTURE,
            }
            return httpx.Response(
                200, json={"url": ZEBRA, "archived_snapshots": {"closest": closest}}
            )
        if host == "web.archive.org" and path == f"/web/{CAPTURE}id_/{ZEBRA}":
            return httpx.Response(
                200, content=ZEBRA_HTML, headers={"Content-Type": "text/html; charset=utf-8"}
            )
        if host == "www.example.com" and self.live_gone:  # the dead-page check of a local search
            return httpx.Response(404, text="not here")
        if host == "web.archive.org" and path == "/cdx/search/cdx":
            rows = [
                list(CDX_FIELDS),
                cdx_row(CAPTURE, ZEBRA, "A" * 32),
                cdx_row("20050901000000", ZEBRA, "A" * 32),
                cdx_row("20060101000000", ZEBRA, "B" * 32),
            ]
            return httpx.Response(200, json=rows)
        self.unexpected.append(f"{host}{path}")
        raise AssertionError(f"unexpected request to {host}{path}")


@dataclasses.dataclass
class RealRig:
    app: Any
    server: Any
    archive: MockArchive
    keystore: Any
    runner: tools.ToolRunner
    endpoint: McpEndpoint


@pytest.fixture
def real(tmp_path: Path) -> Iterator[RealRig]:
    """The endpoint over the real retrieval functions: a real App and store under tmp_path.

    The configuration is local (so that both servers have work to do), with the lanes that would
    call other services turned off. ``tools.BUILD2`` is the binding: nothing here is a stand-in.
    """
    archive = MockArchive()
    app, server = si.make_app(
        tmp_path, mode="local", respond=archive, enable_arquivo=False, enable_hn=False
    )
    keystore = si.make_keystore(tmp_path, operator_token=None)  # loopback alone is local
    registry = tools.ToolRegistry()
    runner = tools.ToolRunner(app, registry, caller_upstream_per_day=0)
    assert runner.retrieval is tools.BUILD2
    endpoint = McpEndpoint(registry, runner, Gate(app.cfg, keystore), ServerSettings())
    try:
        yield RealRig(app, server, archive, keystore, runner, endpoint)
    finally:
        runner.close(close_app=True)
        keystore.close()
    assert archive.unexpected == []


def test_every_tool_on_the_real_functions_in_local_mode(real: RealRig) -> None:
    async def scenario() -> dict[str, Any]:
        out: dict[str, Any] = {}
        async with Client(real.endpoint.server("local")) as client:

            async def run(key: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
                result = await client.call_tool(name, arguments, raise_on_error=False)
                env = result.structured_content
                assert list(env) == ENVELOPE_KEYS, key
                assert json.loads(result.content[0].text) == env, key
                assert result.is_error is (not env["ok"]), key
                out[key] = env
                return env

            # A past capture is asked for, so the live web is not tried: availability, then replay.
            fetched = await run("fetch", "fetch", {"url": ZEBRA, "when": "2005-06-01"})
            assert fetched["ok"] is True, fetched["error"]
            sent_by_fetch = real.server.calls
            found = await run("search", "search", {"query": "zebra crossings"})
            hit = next(h for h in found["data"]["hits"] if h["url"] == ZEBRA)
            ids = {"answer_id": found["data"]["answer_id"], "hit_id": hit["hit_id"]}
            await run("timeline", "timeline", {**SEARCH_PAST_ARGS, "grain": "month"})
            await run("trails", "trails", ids)
            answered = await run("answer_past", "answer_past", ANSWER_ARGS)
            await run("verify_answer", "verify_answer", {"answer": answered["data"]["answer"]})
            await run("coverage", "coverage", {})
            out["sent_by_local_tools"] = real.server.calls - sent_by_fetch
            # The three below may ask the Archive (the mock answers) or, for search_past in local
            # mode, look at the live page; the page is in the store, so nothing is dead-checked
            # beyond what the mock allows.
            await run("history", "history", ids)
            await run("history_by_url", "history", {"url": ZEBRA, "date_from": "2005"})
            await run("host_as_of", "host_as_of", {"host": "www.example.com", "date_from": "2005"})
        return out

    out = asyncio.run(scenario())
    for key, env in out.items():
        if key != "sent_by_local_tools":
            assert env["ok"] is True, (key, env["error"])
            assert env["request"]["mode"] == "local", key
    fetched = out["fetch"]["data"]
    assert fetched["fetched_via"] == "wayback" and fetched["page_id"] is not None
    assert fetched["page"]["capture_ts"] == "2005-06-01T00:00:00Z"
    assert fetched["page"]["dateline"] == "2005-05-10"
    assert "zebra crossings" in fetched["text"]  # local mode: the stored text is shown
    # search, timeline, trails, answer_past, verify_answer and coverage sent nothing at all
    assert out["sent_by_local_tools"] == 0
    hits = out["search"]["data"]["hits"]
    assert [h["url"] for h in hits] == [ZEBRA] and hits[0]["lane"] == "local"
    assert sum(b["total"] for b in out["timeline"]["data"]["buckets"]) == 1
    counted = [b["start"] for b in out["timeline"]["data"]["buckets"] if b["total"]]
    assert counted == ["2005-05"]  # the month of the page's dateline
    assert out["trails"]["data"]["hit_id"] == hits[0]["hit_id"]
    answer = out["answer_past"]["data"]
    assert answer["validation"]["ok"] is True
    quotes = answer["answer"]["period"]
    assert quotes and all(q["text"] in fetched["text"] for q in quotes)
    assert quotes[0]["n"] == 1 and "[1] " in answer["text"]
    assert quotes[0]["replay_url"] == f"https://web.archive.org/web/{CAPTURE}/{ZEBRA}"
    assert quotes[0]["replay_url"] in answer["text"]
    assert out["verify_answer"]["data"]["report"] == {"ok": True, "errors": [], "dropped": []}
    covered = out["coverage"]["data"]
    assert covered["tools"] == list(real.runner.registry.names("local"))
    assert covered["mode"] == "local"
    for key in ("history", "history_by_url"):
        versions = out[key]["data"]["versions"]
        assert out[key]["data"]["url"] == ZEBRA
        assert [(v["digest"], v["captures"]) for v in versions] == [("A" * 32, 2), ("B" * 32, 1)]
        assert versions[0]["replay_url"] == f"https://web.archive.org/web/{CAPTURE}/{ZEBRA}"
    captures = out["host_as_of"]["data"]["captures"]
    assert out["host_as_of"]["data"]["host"] == "www.example.com"
    assert [c["original"] for c in captures] == [ZEBRA] * 3
    assert all(tools.egress_allowed(host) for host in real.server.hosts())


def test_search_past_on_the_real_function_in_local_mode(real: RealRig) -> None:
    real.archive.live_gone = True  # a local search looks at the live page; here it is gone

    async def scenario() -> tuple[Any, list[str]]:
        async with Client(real.endpoint.server("local")) as client:
            await client.call_tool("fetch", {"url": ZEBRA, "when": "2005-06-01"})
            before = real.server.calls
            result = await client.call_tool("search_past", SEARCH_PAST_ARGS, raise_on_error=False)
            return result, real.server.hosts()[before:]

    result, hosts = asyncio.run(scenario())
    env = result.structured_content
    assert list(env) == ENVELOPE_KEYS
    assert env["ok"] is True, env["error"]
    data = env["data"]
    assert list(data)[:4] == ["answer_id", "query", "window", "hits"]
    assert data["window"] == {"from": "2005-01-01", "to": "2005-12-31"}
    top = data["hits"][0]
    assert (top["url"], top["lane"], top["label"]) == (ZEBRA, "local", "P1")
    assert top["replay_url"] == f"https://web.archive.org/web/{CAPTURE}/{ZEBRA}"
    assert env["coverage"]["lanes"]["local"]["status"] == "searched"
    assert env["coverage"]["lanes"]["arquivo"]["status"] == "not_enabled"
    assert env["coverage"]["exclusions"] is not None
    # The live page is gone, so it is listed with the archived copy the Archive names for it.
    assert [page["url"] for page in data["dead_pages"]] == [ZEBRA]
    assert [copy["url"] for copy in data["archived_of_dead"]] == [ZEBRA]
    assert "www.example.com" in hosts  # local mode only: the page's own host was asked
    to_archive = sum(1 for host in hosts if tools.egress_allowed(host))
    assert 1 <= to_archive <= real.app.cfg.per_answer_cap
    rows = {r["route"]: r for r in real.keystore.usage_report("2026-03")}
    assert rows["mcp:search_past"]["results"] == len(data["hits"])
    assert rows["mcp:search_past"]["upstream_requests"] == to_archive


def test_the_shared_server_on_the_real_functions_shows_no_text_and_stays_on_archive_hosts(
    real: RealRig,
) -> None:
    asgi = make_asgi(real.endpoint)
    with TestClient(asgi, **LOOPBACK) as client:
        # The operator, on loopback, stores the page through the local server.
        stored = call(client, "fetch", {"url": ZEBRA, "when": "2005-06-01"})
        assert stored["structuredContent"]["request"]["mode"] == "local"
        assert "zebra crossings" in stored["structuredContent"]["data"]["text"]
        mark = real.server.calls
        # Everything below comes through a proxy, so it is served by the shared server.
        assert tuple(listed(client, PROXIED)) == real.runner.registry.names("shared")
        fetched = call(client, "fetch", {"url": ZEBRA, "when": "2005-06-01"}, PROXIED)
        searched = call(client, "search_past", SEARCH_PAST_ARGS, PROXIED)
        answered = call(client, "answer_past", ANSWER_ARGS, PROXIED)
        versions = call(client, "history", {"url": ZEBRA}, PROXIED)
        private = call(client, "fetch", {"url": "http://192.168.1.2/admin"}, PROXIED)
        steered = call(
            client,
            "fetch",
            {"url": "http://www.example.com/../../../save/http://www.example.net/"},
            PROXIED,
        )
        refused = call(
            client, "host_as_of", {"host": "www.example.com", "date_from": "2005"}, PROXIED
        )
    for result in (fetched, searched, answered, versions):
        assert result["isError"] is False, result["structuredContent"]["error"]
        assert result["structuredContent"]["request"]["mode"] == "shared"
    assert fetched["structuredContent"]["data"]["text"] == ""  # pointers only on a shared server
    assert fetched["structuredContent"]["data"]["page"]["url"] == ZEBRA
    hits = searched["structuredContent"]["data"]["hits"]
    assert [h["url"] for h in hits] == [ZEBRA]
    assert searched["structuredContent"]["data"]["dead_pages"] == []
    quotes = answered["structuredContent"]["data"]["answer"]["period"]
    assert quotes and all(len(q["text"].split()) <= 25 for q in quotes)
    assert kind_of(private) == "forbidden_mode"
    assert private["structuredContent"]["error"]["message"] == tools.PRIVATE_MESSAGE
    assert kind_of(steered) == "bad_request"
    assert steered["structuredContent"]["error"]["message"] == tools.UNSAFE_MESSAGE
    assert refused["content"][0]["text"] == "Unknown tool: 'host_as_of'"
    shared_hosts = real.server.hosts()[mark:]
    assert shared_hosts  # the control: the shared calls did reach the mock Archive
    assert all(tools.egress_allowed(host) for host in shared_hosts)
    for request in real.server.requests:
        assert "/save" not in request.url.path
