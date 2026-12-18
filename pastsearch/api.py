"""The HTTP JSON API under ``/v1``: one route per tool of the registry, generated from it.

``build_app`` assembles the root ASGI application:

- ``/v1/<tool>`` for every tool of ``runner.registry``, with the HTTP methods
  the tool's ``ToolSpec`` names (GET with query parameters for reads, POST
  with a JSON body for all);
- ``GET /healthz`` and ``GET /v1/openapi.json``, which hold no data and are
  neither gated nor metered;
- ``GET /v1/tombstones/version``, the exclusion ledger's version;
- whatever routes the caller adds (the MCP endpoint, the chat endpoint, the
  companion page).

Every tool route does the same four things in the same order: the gate admits
the request (token, mode, limits), the arguments are read (unknown or repeated
parameters are refused, a body is bounded in size, depth and time), the
runner executes the tool on its one worker thread within the request's
deadline, and the call is metered by route name. The answer is the standard
envelope and its HTTP status is ``envelope.http_status``.

This module must never touch the ``App`` itself (every read goes through the
runner's worker thread), never decide a mode (the gate does, from
``mode.request_mode``), never close the runner, the gate or the App (whoever
built them passes the closing functions in ``on_shutdown``), and never log or
return the text of an exception, a query, an address, a header or a token.
"""

from __future__ import annotations

import contextlib
import inspect
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import BaseRoute, Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from pastsearch import envelope
from pastsearch.httpsec import (
    Gate,
    GateRefusal,
    SecurityHeadersMiddleware,
    ServerSettings,
    cors_middleware,
    envelope_response,
    json_response,
    read_json_body,
    scope_tags,
    security_headers,
)
from pastsearch.tools import ToolRunner

__all__ = [
    "HEALTH_PATH",
    "NO_PARAMETERS_MESSAGE",
    "NO_ROUTE_MESSAGE",
    "OPENAPI_PATH",
    "POST_QUERY_MESSAGE",
    "TOMBSTONES_PATH",
    "WRONG_METHOD_MESSAGE",
    "build_app",
    "tool_routes",
]

log = logging.getLogger("pastsearch.api")

HEALTH_PATH = "/healthz"
OPENAPI_PATH = "/v1/openapi.json"
TOMBSTONES_PATH = "/v1/tombstones/version"

NO_ROUTE_MESSAGE = "there is no such route"
WRONG_METHOD_MESSAGE = "this route does not accept that method"
POST_QUERY_MESSAGE = "send POST parameters in the JSON body, not in the query string"
NO_PARAMETERS_MESSAGE = "this route takes no parameters"

Endpoint = Callable[[Request], Awaitable[Response]]


def _internal_envelope() -> dict[str, Any]:
    """The ``internal`` envelope, with the envelope module's own fixed message and no detail."""
    return envelope.from_exception(RuntimeError())


def _tool_endpoint(name: str, runner: ToolRunner, gate: Gate, settings: ServerSettings) -> Endpoint:
    """The handler of ``/v1/<name>``: admit, read the arguments, run, meter, answer."""
    route = f"/v1/{name}"

    async def handler(request: Request) -> Response:
        try:
            caller = await gate.admit(request.scope, route)
        except GateRefusal as refusal:
            return refusal.response()
        try:
            if request.method in ("GET", "HEAD"):
                args: Any = runner.registry.from_query(name, request.query_params.multi_items())
            else:
                if request.query_params:
                    raise ValueError(POST_QUERY_MESSAGE)
                args = await read_json_body(request, settings.max_body_bytes)
        except ValueError as exc:
            env = envelope.from_exception(exc, request={"tool": name, "mode": caller.mode})
            await gate.meter(caller, route)
            return envelope_response(env)
        outcome = await runner.call(
            name,
            args,
            mode=caller.mode,
            deadline_s=settings.deadline_seconds,
            tags=scope_tags(request.scope),
            caller_key=caller.key,
        )
        await gate.meter(
            caller, route, results=outcome.results, upstream_requests=outcome.upstream_requests
        )
        return envelope_response(outcome.envelope)

    return handler


def tool_routes(runner: ToolRunner, gate: Gate, settings: ServerSettings) -> list[Route]:
    """One ``Route`` per tool of ``runner.registry``, in registry order.

    Each has the path ``/v1/<name>``, the name ``<name>`` and the methods of
    the tool's ``ToolSpec.http_methods`` (Starlette adds HEAD where GET is
    allowed). The handler admits the request through ``gate``, refuses
    unknown or repeated parameters and a POST that carries a query string,
    bounds the body by ``settings.max_body_bytes``, runs the tool in the
    request's mode within ``settings.deadline_seconds`` and meters the call
    under the route name ``/v1/<name>``. It never raises for the tool's
    outcome: every answer is an envelope.
    """
    registry = runner.registry
    routes: list[Route] = []
    for name in registry.names():
        spec = registry.spec(name)
        routes.append(
            Route(
                f"/v1/{name}",
                _tool_endpoint(name, runner, gate, settings),
                methods=list(spec.http_methods),
                name=name,
            )
        )
    return routes


class _ErrorBoundary:
    """The innermost middleware: an exception from a route never reaches the server's own log.

    Starlette's ``Exception`` handler answers and then raises the exception
    again, and the web server prints such an exception with its text, which
    can hold an address or a question. So an exception from the routes is
    stopped here: it is logged with its type only, and when no response has
    started the ``internal`` envelope is sent (through the outer middleware,
    which adds the security headers). Pure ASGI; other scope types pass
    through untouched.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def watched_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, watched_send)
        except Exception as exc:
            log.error("pastsearch: unhandled %s", type(exc).__name__)
            if not started:
                await envelope_response(_internal_envelope())(scope, receive, send)


async def _not_found(request: Request, exc: Exception) -> Response:
    return envelope_response(envelope.error("not_found", NO_ROUTE_MESSAGE))


async def _wrong_method(request: Request, exc: Exception) -> Response:
    headers: dict[str, str] = {}
    allow = (getattr(exc, "headers", None) or {}).get("Allow")
    if allow:
        methods = sorted({method.strip() for method in allow.split(",") if method.strip()})
        headers["Allow"] = ", ".join(methods)
    return json_response(
        envelope.error("bad_request", WRONG_METHOD_MESSAGE), status=405, headers=headers
    )


async def _unhandled(request: Request, exc: Exception) -> Response:
    # Sent from Starlette's ServerErrorMiddleware, outside the user middleware: add the headers here.
    log.error("pastsearch: unhandled %s", type(exc).__name__)
    return envelope_response(_internal_envelope(), headers=security_headers())


def build_app(
    runner: ToolRunner,
    gate: Gate,
    *,
    settings: ServerSettings,
    extra_routes: Sequence[BaseRoute] = (),
    lifespans: Sequence[Callable[[Any], AbstractAsyncContextManager[None]]] = (),
    on_shutdown: Sequence[Callable[[], object]] = (),
) -> Starlette:
    """The root ASGI app of a pastsearch server.

    Routes, in this order: the tool routes (``tool_routes``), ``GET
    /healthz`` (``{"status": "ok"}`` in an envelope; not gated, any query
    parameter ignored), ``GET /v1/openapi.json`` (the OpenAPI document of
    ``runner.registry``, built once here; plain JSON, not gated), ``GET
    /v1/tombstones/version`` (the exclusion ledger's version and freshness,
    read on the runner's worker thread; gated and metered; a query parameter
    is ``bad_request``), then ``extra_routes`` in their order.

    Middleware, outermost first: ``SecurityHeadersMiddleware``, then
    ``cors_middleware(settings)`` (nothing unless the operator named
    origins), then a boundary that turns an exception from a route into the
    ``internal`` envelope and logs its type only.

    Lifespan: each factory of ``lifespans`` is called with the app and
    entered in order; on exit, after they have all exited (in reverse order),
    each ``on_shutdown`` function is called in order. An exception from one
    of them is logged with its type and the rest still run. A function that
    returns an awaitable has it awaited.

    Exception handlers: an unknown route answers 404 with the ``not_found``
    envelope (a known path with a slash added or removed is an unknown
    route: the app never answers with a redirect of its own); a method the
    route does not accept answers 405 with an ``Allow`` header and a
    ``bad_request`` envelope; anything unexpected answers 500 with the
    ``internal`` envelope, never the exception's text.

    Raises ``ValueError`` when ``settings`` is not a ``ServerSettings`` or
    an item of ``lifespans`` or ``on_shutdown`` is not callable. It never
    closes the runner, the gate or the App itself, and never starts a server.
    """
    if not isinstance(settings, ServerSettings):
        raise ValueError("settings must be a ServerSettings")
    factories = list(lifespans)
    closers = list(on_shutdown)
    if not all(callable(item) for item in (*factories, *closers)):
        raise ValueError("lifespans and on_shutdown must hold callables")

    from pastsearch import openapi  # imported here: only the assembled app needs the document

    document = openapi.build_openapi(runner.registry)

    async def healthz(request: Request) -> Response:
        return envelope_response(envelope.ok({"status": "ok"}))

    async def openapi_json(request: Request) -> Response:
        return json_response(document)

    async def tombstones_version(request: Request) -> Response:
        try:
            caller = await gate.admit(request.scope, TOMBSTONES_PATH)
        except GateRefusal as refusal:
            return refusal.response()
        echo = {"tool": "tombstones_version"}
        if request.query_params:
            await gate.meter(caller, TOMBSTONES_PATH)
            return envelope_response(
                envelope.error("bad_request", NO_PARAMETERS_MESSAGE, request=echo)
            )
        env = await runner.call_app(
            lambda app: envelope.ok(
                {"version": app.exclusions.version(), "freshness": app.exclusions.freshness()},
                request=echo,
            ),
            deadline_s=settings.deadline_seconds,
        )
        await gate.meter(caller, TOMBSTONES_PATH)
        return envelope_response(env)

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        try:
            async with contextlib.AsyncExitStack() as stack:
                for factory in factories:
                    await stack.enter_async_context(factory(app))
                yield
        finally:
            for close in closers:
                try:
                    result = close()
                    if inspect.isawaitable(result):
                        await result
                except Exception as exc:
                    log.warning("pastsearch: a shutdown step failed with %s", type(exc).__name__)

    routes: list[BaseRoute] = [
        *tool_routes(runner, gate, settings),
        Route(HEALTH_PATH, healthz, methods=["GET"], name="healthz"),
        Route(OPENAPI_PATH, openapi_json, methods=["GET"], name="openapi"),
        Route(TOMBSTONES_PATH, tombstones_version, methods=["GET"], name="tombstones_version"),
        *extra_routes,
    ]
    middleware = [
        Middleware(SecurityHeadersMiddleware),
        *cors_middleware(settings),
        Middleware(_ErrorBoundary),
    ]
    handlers: dict[Any, Callable[[Request, Exception], Awaitable[Response]]] = {
        404: _not_found,
        405: _wrong_method,
        Exception: _unhandled,
    }
    app = Starlette(
        routes=routes, middleware=middleware, exception_handlers=handlers, lifespan=lifespan
    )
    # A path is a route or it is not: "/v1/search/" answers the not_found envelope. Starlette
    # would otherwise answer 307 with a Location built from the request's own Host header.
    app.router.redirect_slashes = False
    return app
