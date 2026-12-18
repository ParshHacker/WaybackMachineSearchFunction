"""The MCP server: the tool registry served to AI systems over Streamable HTTP at ``/mcp``.

One binding, three surfaces: the tools here are generated from ``tools.ToolRegistry``, the same
registry the HTTP API and the OpenAI-compatible endpoint use, so the three cannot drift. Nothing
in this file knows a tool's name, parameters or data shape.

How it is put together:

- ``build_mcp`` makes one FastMCP server for one mode, holding only the tools that mode may call.
  ``McpEndpoint`` builds two of them, one for shared mode and one for local mode.
- ``McpEndpoint`` is the ASGI endpoint of ``/mcp``. For every HTTP request it asks the gate who is
  calling (token, mode, plan limits), puts the answer in the ASGI scope and hands the request to
  the server of the request's mode. The mode comes from the gate (``mode.request_mode``) and from
  nothing else, and because the transport is stateless every request is decided again on its own.
  A shared request therefore never sees, and can never call, a tool that is local only.
- A tool call goes to ``ToolRunner.call``, which validates the arguments and runs the tool on the
  server's one worker thread. The answer is the standard envelope, as text and as structured
  content.

What this file must never do: decide a mode itself, admit one request twice (a tool call would
then count twice against the caller's plan), let a tool's ``run`` raise (fastmcp prints the text
of whatever a tool raises to standard error), or put a question, an address, a token or a client
address in a log line.

Checked against the installed fastmcp 4.2.9: a ``Tool`` subclass with an explicit JSON Schema in
``parameters`` receives its arguments unvalidated; ``http_app(stateless_http=True,
json_response=True)`` serves POST only, one JSON-RPC message per POST (a batch is refused with
400), answers 413 over ``max_request_body_size``, and needs its own lifespan entered;
``get_http_request()`` returns the request built from the scope this endpoint forwarded.
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_request
from fastmcp.tools import Tool, ToolResult
from starlette.routing import Route

from pastsearch import __version__, envelope
from pastsearch.httpsec import (
    SCOPE_CALLER_KEY,
    Caller,
    Gate,
    GateRefusal,
    ServerSettings,
    bounded_receive,
    scope_tags,
)
from pastsearch.tools import ToolRegistry, ToolRunner, ToolSpec

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

log = logging.getLogger("pastsearch.mcp_server")

SERVER_NAME = "pastsearch"
MCP_PATH = "/mcp"
INSTRUCTIONS = (
    "pastsearch answers questions about the web's past with pointers to archived pages. Start with "
    "search_past and always give a period: date_from, date_to or both, as YYYY, YYYY-MM or YYYY-MM-DD. "
    "Every result carries a period label. P1, P2 and E are evidence from the period; P3 is a later copy "
    "of a page dated in the period, whose text may have changed; B, L and U are not evidence from the "
    "period. Quote only text a tool returned, word for word, and give each quote's replay_url (the "
    "Wayback Machine link) and capture date. Report what the coverage block says: which sources were "
    "searched and which were skipped, and why. When nothing is found, say it was not found in the "
    "sources searched, never that it did not exist. Use answer_past for a short answer with numbered "
    "quotes, trails to follow on from a result, history for the versions of one page and coverage to "
    "see what this install can search. Requests to the Internet Archive are limited to 6 per call; "
    "when a call is refused with retry_after_s, wait that long before trying again."
)

# The two modes, shared first: the order the servers are built and their lifespans entered in.
_MODES: tuple[str, ...] = ("shared", "local")

_UNSERVED_MESSAGE = "the request could not be served"
_WRONG_MODE_MESSAGE = "this tool is not served in this connection's mode"

ToolCall = Callable[[str, dict[str, Any], str], Awaitable[ToolResult]]


def tool_result(env: Mapping[str, Any]) -> ToolResult:
    """The MCP form of one envelope.

    Returns a ``ToolResult`` whose one text block is the envelope as compact JSON, whose structured
    content is the envelope as a dict (same keys, same order) and whose ``is_error`` is True exactly
    when ``env["ok"]`` is false. Raises ``ValueError`` when ``env`` is not a mapping with an ``ok``
    key, or holds something JSON cannot carry (a value of a type JSON does not have, or a number
    that is not finite, which the HTTP API refuses to send as well). The message of that error
    never holds a value from the envelope. It never changes the envelope and never adds to it.
    """
    if not isinstance(env, Mapping) or "ok" not in env:
        raise ValueError("not an envelope: 'ok' is missing")
    payload = dict(env)  # any mapping comes in; a plain dict goes to JSON and to fastmcp
    try:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        raise ValueError("the envelope holds a value JSON cannot carry") from None
    return ToolResult(content=text, structured_content=payload, is_error=not payload["ok"])


def make_tool(spec: ToolSpec, mode: str, call_tool: ToolCall) -> Tool:
    """A fastmcp ``Tool`` that serves ``spec`` in ``mode``.

    The tool has the name ``spec.name``, the title ``spec.title``, the description
    ``spec.description_for(mode)``, a deep copy of ``spec.parameters`` as its input schema and the
    annotations ``readOnlyHint`` (``spec.read_only``), ``idempotentHint`` False and
    ``openWorldHint`` True. Its ``run`` awaits ``call_tool(spec.name, arguments, mode)`` and returns
    what that returns. Raises ``ValueError`` for a mode that is not "shared" or "local".

    fastmcp does not check the arguments against the schema: ``run`` passes on the raw dict, and
    ``ToolRunner.call`` validates it. ``run`` itself must never raise, so ``call_tool`` must not
    either (``McpEndpoint.call_tool`` does not). The tool never decides a mode: ``mode`` here is
    only which server it sits in.
    """
    name = spec.name
    description = spec.description_for(mode)  # ValueError for a bad mode

    # Defined here so that it closes over name, mode and call_tool: a fastmcp Tool is a pydantic
    # model, and state kept on the instance would need a pydantic field or PrivateAttr.
    class RegistryTool(Tool):
        async def run(self, arguments: dict[str, Any]) -> ToolResult:
            return await call_tool(name, arguments, mode)

    return RegistryTool(
        name=name,
        title=spec.title,
        description=description,
        parameters=copy.deepcopy(dict(spec.parameters)),
        annotations={
            "readOnlyHint": bool(spec.read_only),
            "idempotentHint": False,
            "openWorldHint": True,
        },
    )


def build_mcp(registry: ToolRegistry, mode: str, call_tool: ToolCall) -> FastMCP:
    """The FastMCP server of one mode.

    Returns ``FastMCP(SERVER_NAME, instructions=INSTRUCTIONS, version=pastsearch.__version__,
    mask_error_details=True)`` holding ``make_tool(...)`` for each name in ``registry.names(mode)``,
    in that order, and nothing else: no resource, no prompt, and no tool the mode may not call.
    Raises ``ValueError`` for a mode that is not "shared" or "local". Building it sends nothing and
    opens nothing.
    """
    names = registry.names(mode)  # ValueError for a bad mode, before anything is built
    server: FastMCP = FastMCP(
        SERVER_NAME,
        instructions=INSTRUCTIONS,
        version=__version__,
        mask_error_details=True,
    )
    for name in names:
        server.add_tool(make_tool(registry.spec(name), mode, call_tool))
    return server


class McpEndpoint:
    """The ``/mcp`` endpoint: the gate, then the FastMCP server of the request's mode.

    Build one per assembled server, add ``route()`` to the routes and ``lifespan`` to the
    lifespans of the parent app. The endpoint only works while its lifespan is entered, and one
    endpoint's lifespan must be entered once at a time (fastmcp builds its session manager anew at
    each start).
    """

    def __init__(
        self, registry: ToolRegistry, runner: ToolRunner, gate: Gate, settings: ServerSettings
    ) -> None:
        """Build one FastMCP server per mode, and the Streamable HTTP app of each.

        Each app is stateless (no session: every POST is judged on its own), answers in JSON, takes
        at most ``settings.max_body_bytes`` of request body and leaves the Host and Origin rules to
        ``mode.request_mode``, which the gate applies. Nothing is sent and no thread is started.
        Raises ``ValueError`` when ``settings.max_body_bytes`` is not a whole number above 0.
        """
        limit = settings.max_body_bytes
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("max_body_bytes must be a whole number above 0")
        self._registry = registry
        self._runner = runner
        self._gate = gate
        self._settings = settings
        self._servers: dict[str, FastMCP] = {
            mode: build_mcp(registry, mode, self.call_tool) for mode in _MODES
        }
        self._apps: dict[str, ASGIApp] = {
            mode: server.http_app(
                path=MCP_PATH,
                stateless_http=True,
                json_response=True,
                host_origin_protection=False,
                max_request_body_size=limit,
            )
            for mode, server in self._servers.items()
        }

    def server(self, mode: str) -> FastMCP:
        """The FastMCP server that holds the tools of ``mode``.

        Raises ``ValueError`` for a mode that is not "shared" or "local". A caller that reaches a
        server this way (the in-memory client of the tests) has passed no gate, so nothing but the
        endpoint may ever expose one to a network.
        """
        if not isinstance(mode, str) or mode not in self._servers:
            raise ValueError("mode must be 'shared' or 'local'")
        return self._servers[mode]

    def route(self) -> Route:
        """``Route(MCP_PATH, endpoint=self)``: the one route of the endpoint, for the parent app.

        The endpoint is an object with ``__call__(scope, receive, send)``, which Starlette takes
        for an ASGI app, so every method reaches it and the gate runs before any of them.
        """
        return Route(MCP_PATH, endpoint=self)

    @contextlib.asynccontextmanager
    async def lifespan(self, app: Any) -> AsyncIterator[None]:
        """Enter the shared server's app lifespan, then the local one's; leave in reverse order.

        ``app`` is the parent application and is not used. Until this is entered a request fails
        inside fastmcp. An exception from either lifespan propagates.
        """
        async with contextlib.AsyncExitStack() as stack:
            for mode in _MODES:
                sub: Any = self._apps[mode]
                await stack.enter_async_context(sub.lifespan(sub))
            yield

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve one request to ``/mcp``.

        The gate admits the request once (token, mode, plan limits), under the route name "/mcp";
        a refusal is answered here (401, 403 or 429 as an envelope) and nothing is forwarded.
        Otherwise the caller is written into ``scope[SCOPE_CALLER_KEY]``, replacing whatever was
        there, and the request goes to the server of ``caller.mode`` with a receive that gives the
        body a bounded time to arrive. A scope that is not HTTP goes to the shared server's app
        unchanged. This method never picks a mode itself and never admits a request twice.
        """
        if scope["type"] != "http":
            await self._apps["shared"](scope, receive, send)
            return
        try:
            caller = await self._gate.admit(scope, MCP_PATH)
        except GateRefusal as refusal:
            await refusal.response()(scope, receive, send)
            return
        scope[SCOPE_CALLER_KEY] = caller
        await self._apps[caller.mode](scope, bounded_receive(receive), send)

    async def call_tool(self, name: str, arguments: dict[str, Any], server_mode: str) -> ToolResult:
        """Run one tool call that reached the server of ``server_mode``; never raises.

        Over HTTP the caller is read from the scope the endpoint filled. A call with no caller
        there did not pass the gate and gets the ``internal`` envelope; a caller whose mode is not
        the server's gets ``forbidden_mode``; in both cases no tool runs. Otherwise the call goes
        to ``ToolRunner.call`` with the caller's mode, the server's deadline, the request's tags
        and the caller's key, is metered as ``mcp:<name>`` and comes back as ``tool_result`` of its
        envelope. With no HTTP request at all (the in-memory client of the tests) the call runs in
        ``server_mode`` with no caller and no per-caller limit.

        Any exception on the way is answered with the ``internal`` envelope and logged by its type
        only, because fastmcp prints the text of whatever a tool raises. Cancellation is not an
        ``Exception`` and passes through. The request is not admitted here: the endpoint already
        did, and a second admit would count the call twice against the caller's plan.
        """
        try:
            try:
                request = get_http_request()
            except RuntimeError:  # no HTTP request: the in-memory client (tests)
                caller, tags = None, {}
            else:
                caller = request.scope.get(SCOPE_CALLER_KEY)
                tags = scope_tags(request.scope)
                if not isinstance(caller, Caller):  # an HTTP call that did not pass the gate
                    log.error("pastsearch: an MCP call reached a tool without a caller")
                    return tool_result(
                        envelope.error(
                            "internal",
                            _UNSERVED_MESSAGE,
                            request={"tool": name, "mode": server_mode},
                        )
                    )
            if caller is not None and caller.mode != server_mode:
                return tool_result(
                    envelope.error(
                        "forbidden_mode",
                        _WRONG_MODE_MESSAGE,
                        request={"tool": name, "mode": caller.mode},
                    )
                )
            mode = server_mode if caller is None else caller.mode
            outcome = await self._runner.call(
                name,
                arguments,
                mode=mode,
                deadline_s=self._settings.deadline_seconds,
                tags=tags,
                caller_key=None if caller is None else caller.key,
            )
            who = caller if caller is not None else Caller(None, False, False, mode, None)
            await self._gate.meter(
                who,
                f"mcp:{name}",
                results=outcome.results,
                upstream_requests=outcome.upstream_requests,
            )
            return tool_result(outcome.envelope)
        except Exception as exc:  # run must never raise: fastmcp would print the text
            log.warning("pastsearch: MCP tool %s failed with %s", name, type(exc).__name__)
            return tool_result(
                envelope.error(
                    "internal", _UNSERVED_MESSAGE, request={"tool": name, "mode": server_mode}
                )
            )
