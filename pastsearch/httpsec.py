"""Who may call the server, and how every response leaves it.

This is the second hub of the serving layer (the first is ``pastsearch.tools``).
The HTTP routes, the MCP endpoint, the OpenAI-compatible endpoint and the demo
all use it, so that one piece of code decides each of these things:

``ServerSettings``
    The serving layer's own settings (body limit, deadline, queue, per-caller
    limits, CORS origins, which modes serve which chat model), read from the
    configuration with defaults until ``Config`` has the fields.
``Gate``
    Authenticates an ``Authorization: Bearer`` token with ``keys.KeyStore``,
    asks ``mode.request_mode`` for the request's mode (and nothing else ever
    sets a mode), refuses a cross-site browser request that would otherwise
    have run in local mode, enforces the plan's limits before any work, and
    counts usage per route name afterwards.
``SecurityHeadersMiddleware``, ``security_headers``
    The headers every response carries.
``json_response``, ``envelope_response``, ``read_json_body``, ``bounded_receive``
    One JSON encoding, the HTTP status of an envelope, and request bodies
    that are bounded in size, in depth and in time.
``cors_middleware``
    CORS, off unless the operator names origins.
``quiet_library_loggers``
    Keeps other libraries from writing request addresses to the log.

What the gate takes from the real ``mode.py``: local mode is granted only by
``mode.request_mode``, which is always given ``tokens_configured`` from the
key store. So once any access token exists, a loopback address alone is
shared and only the operator's own token gives local mode; a request that
names a proxy in a header is shared; a request marked as coming from another
web site is never local.

This module must never log, return or put into an exception a token, a header
value, a client address, a request path or any text a caller sent; it must
never decide a mode itself; and it must never import ``fastmcp``, ``uvicorn``
or ``httpx``.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import re
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import aclosing
from dataclasses import dataclass, fields
from types import MappingProxyType
from typing import Any

from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from pastsearch import envelope, keys, tools
from pastsearch import mode as mode_module
from pastsearch.config import MODES, Config
from pastsearch.keys import KeyStore, TokenInfo
from pastsearch.util import parse_date

__all__ = [
    "API_CSP",
    "BODY_READ_SECONDS",
    "CROSS_SITE_MESSAGE",
    "MAX_JSON_DEPTH",
    "RATE_MESSAGE",
    "SCOPE_CALLER_KEY",
    "SCOPE_TAGS_KEY",
    "SECURITY_HEADERS",
    "UNAUTH_FORM",
    "UNAUTH_INVALID",
    "UNAUTH_REQUIRED",
    "WWW_AUTHENTICATE",
    "Caller",
    "Gate",
    "GateRefusal",
    "SecurityHeadersMiddleware",
    "ServerSettings",
    "bounded_receive",
    "cors_middleware",
    "envelope_response",
    "json_response",
    "quiet_library_loggers",
    "read_json_body",
    "scope_tags",
    "security_headers",
]

log = logging.getLogger("pastsearch.httpsec")


# ------------------------------------------------------------------- settings

# Each Config-backed field of ServerSettings and the Config name it is read from.
_CONFIG_NAMES: Mapping[str, str] = MappingProxyType(
    {
        "max_body_bytes": "api_max_body_bytes",
        "deadline_seconds": "api_deadline_seconds",
        "queue_max": "api_queue_max",
        "caller_concurrency": "api_caller_concurrency",
        "caller_upstream_per_day": "api_caller_upstream_per_day",
        "connection_max": "api_connection_max",
        "cors_origins": "cors_origins",
        "openai_extractive_modes": "openai_extractive_modes",
        "openai_librarian_modes": "openai_librarian_modes",
        "trusted_proxies": "trusted_proxies",
    }
)

# (lowest, highest) of every whole-number field.
_INT_RANGES: Mapping[str, tuple[int, int]] = MappingProxyType(
    {
        "max_body_bytes": (1024, 16777216),
        "queue_max": (1, 1000),
        "caller_concurrency": (1, 1000),
        "caller_upstream_per_day": (0, 1000000),
        "connection_max": (8, 100000),
    }
)

MAX_DEADLINE_SECONDS = 600.0
MAX_NOTICE_CHARS = 300
MAX_EXAMPLES = 6
MAX_EXAMPLE_QUERY_CHARS = 200
_EXAMPLE_KEYS = frozenset({"query", "date_from", "date_to"})
# An origin is a scheme and an authority: no path, no wildcard.
_ORIGIN_RE = re.compile(r"^https?://([A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(:[0-9]{1,5})?$")


def _text_tuple(value: object, field_name: str) -> tuple[str, ...]:
    """``value`` as a tuple of text items; ValueError naming the field for any other shape."""
    if isinstance(value, str | bytes) or not isinstance(value, Iterable):
        raise ValueError(f"{field_name} must be a list of text items")
    items = tuple(value)
    if not all(isinstance(item, str) for item in items):
        raise ValueError(f"{field_name} must be a list of text items")
    return items


def _check_example(example: object) -> Mapping[str, str | None]:
    """One example as a read-only mapping of query, date_from, date_to; ValueError otherwise."""
    if not isinstance(example, Mapping) or set(example) != _EXAMPLE_KEYS:
        raise ValueError("examples: each example must hold exactly query, date_from and date_to")
    query = example["query"]
    if not isinstance(query, str) or not 1 <= len(query) <= MAX_EXAMPLE_QUERY_CHARS:
        raise ValueError(
            f"examples: a query must be 1 to {MAX_EXAMPLE_QUERY_CHARS} characters of text"
        )
    if not query.strip():
        raise ValueError("examples: a query must not be blank")
    for name in ("date_from", "date_to"):
        bound = example[name]
        if bound is not None and (not isinstance(bound, str) or parse_date(bound) is None):
            raise ValueError(f"examples: {name} must be a readable date or None")
    return MappingProxyType(
        {"query": query, "date_from": example["date_from"], "date_to": example["date_to"]}
    )


@dataclass(frozen=True)
class ServerSettings:
    """The serving layer's settings. Every value is checked when the object is built.

    ``max_body_bytes``: the largest request body read (1024 to 16777216).
    ``deadline_seconds``: how long one request may take from the moment it is
    queued (more than 0, at most 600). ``queue_max``: tool calls waiting or
    running at once (1 to 1000). ``caller_concurrency``: calls in flight for
    one caller other than the operator (1 to 1000). ``caller_upstream_per_day``:
    Archive requests one such caller may cause in a UTC day (0 to 1000000; 0
    turns the limit off). ``connection_max``: open connections the server
    accepts (8 to 100000). ``cors_origins``: the origins allowed to read
    responses from a browser; empty means CORS is off. Each is a scheme and an
    authority, so ``*`` and paths are refused. ``openai_extractive_modes`` and
    ``openai_librarian_modes``: the modes in which each chat model is served,
    subsets of ``config.MODES``. ``trusted_proxies``: addresses or networks
    whose forwarding headers the server trusts for the client address.
    ``notice``: one line shown by the coverage tool (1 to 300 characters, no
    line break or other control character), or None. ``examples``: at most 6
    example questions, each a mapping of exactly ``query``, ``date_from`` and
    ``date_to``.

    Lists are kept as tuples and examples as read-only mappings. A value out
    of range raises ``ValueError`` naming the field and never the value. The
    settings never hold a token or any other secret.
    """

    max_body_bytes: int = 262144
    deadline_seconds: float = 90.0
    queue_max: int = 32
    caller_concurrency: int = 4
    caller_upstream_per_day: int = 100
    connection_max: int = 200
    cors_origins: tuple[str, ...] = ()
    openai_extractive_modes: tuple[str, ...] = ("shared", "local")
    openai_librarian_modes: tuple[str, ...] = ("local",)
    trusted_proxies: tuple[str, ...] = ("127.0.0.1",)
    notice: str | None = None
    examples: tuple[Mapping[str, str | None], ...] = ()

    def __post_init__(self) -> None:
        for name, (low, high) in _INT_RANGES.items():
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise ValueError(f"{name} must be a whole number from {low} to {high}")

        deadline = self.deadline_seconds
        if (
            isinstance(deadline, bool)
            or not isinstance(deadline, int | float)
            or not math.isfinite(deadline)
            or not 0 < deadline <= MAX_DEADLINE_SECONDS
        ):
            raise ValueError(
                f"deadline_seconds must be a number above 0 and at most {MAX_DEADLINE_SECONDS:g}"
            )
        object.__setattr__(self, "deadline_seconds", float(deadline))

        origins = _text_tuple(self.cors_origins, "cors_origins")
        if any(_ORIGIN_RE.fullmatch(origin) is None for origin in origins):
            raise ValueError(
                "cors_origins: each origin must be http(s)://host with an optional port, "
                "with no path and no wildcard"
            )
        object.__setattr__(self, "cors_origins", origins)

        for name in ("openai_extractive_modes", "openai_librarian_modes"):
            modes = _text_tuple(getattr(self, name), name)
            if any(item not in MODES for item in modes):
                raise ValueError(f"{name} may hold only {' and '.join(MODES)}")
            object.__setattr__(self, name, modes)

        proxies = _text_tuple(self.trusted_proxies, "trusted_proxies")
        for proxy in proxies:
            try:
                ipaddress.ip_network(proxy, strict=False)
            except ValueError:
                raise ValueError(
                    "trusted_proxies: each item must be an IP address or network"
                ) from None
        object.__setattr__(self, "trusted_proxies", proxies)

        notice = self.notice
        if notice is not None and (
            not isinstance(notice, str)
            or not 1 <= len(notice) <= MAX_NOTICE_CHARS
            or not notice.strip()
            or notice.splitlines() != [notice]
            # The runner, which shows the notice, refuses these too (tools.ToolRunner).
            or any(ord(char) < 0x20 or ord(char) == 0x7F for char in notice)
        ):
            raise ValueError(
                f"notice must be None or one line of 1 to {MAX_NOTICE_CHARS} characters"
            )

        examples = self.examples
        if isinstance(examples, str | bytes | Mapping) or not isinstance(examples, Iterable):
            raise ValueError("examples must be a list of examples")
        checked = tuple(_check_example(example) for example in examples)
        if len(checked) > MAX_EXAMPLES:
            raise ValueError(f"examples: at most {MAX_EXAMPLES} examples")
        object.__setattr__(self, "examples", checked)

    @classmethod
    def from_config(cls, cfg: Any, **overrides: Any) -> ServerSettings:
        """The settings of a configuration, with ``overrides`` applied on top.

        Each Config-backed field is ``getattr(cfg, <its Config name>, <the
        default>)``: ``api_max_body_bytes``, ``api_deadline_seconds``,
        ``api_queue_max``, ``api_caller_concurrency``,
        ``api_caller_upstream_per_day``, ``api_connection_max``,
        ``cors_origins``, ``openai_extractive_modes``,
        ``openai_librarian_modes`` and ``trusted_proxies``. A configuration
        without those fields gives the defaults. ``notice`` and ``examples``
        are not Config fields and come only from ``overrides``.

        Raises ``ValueError`` naming the field when a value is out of range,
        and for an override that is not a field of ``ServerSettings``. It
        never reads the environment and never echoes a value.
        """
        known = {field.name for field in fields(cls)}
        unknown = sorted(name for name in overrides if name not in known)
        if unknown:
            raise ValueError("an override is not a field of ServerSettings")
        values: dict[str, Any] = {}
        for field in fields(cls):
            config_name = _CONFIG_NAMES.get(field.name)
            if config_name is not None:
                values[field.name] = getattr(cfg, config_name, field.default)
        values.update(overrides)
        return cls(**values)


# ----------------------------------------------------------- scope and caller

SCOPE_CALLER_KEY = "pastsearch.caller"  # set by the MCP endpoint
SCOPE_TAGS_KEY = "pastsearch.tags"  # set only by the demo's middleware


@dataclass(frozen=True)
class Caller:
    """One admitted request: who is calling, in which mode, and how it is counted.

    ``identity`` is what limits and metering count (the token's ``TokenInfo``,
    the operator identity for a local request without a token, or None for an
    anonymous caller). ``token_presented`` says whether a valid token came
    with the request, ``is_operator`` whether it was the operator's own.
    ``mode`` is ``"shared"`` or ``"local"``, from ``mode.request_mode``.
    ``client_ip`` is the peer address, or None. ``key`` is what the runner's
    per-caller limits count by: None for the operator identity, ``"t<id>"``
    for an issued token, else ``"a"`` plus the day's pseudonym of the
    address prefix (never the address).

    ``identity``, ``client_ip`` and ``key`` must never be logged or returned.
    """

    identity: TokenInfo | None
    token_presented: bool
    is_operator: bool
    mode: str
    client_ip: str | None
    key: str | None = None


def scope_tags(scope: Mapping[str, Any]) -> dict[str, str]:
    """A copy of ``scope[SCOPE_TAGS_KEY]`` when it is a mapping of text to text, else ``{}``.

    Never raises: a scope without the key, or with anything else under it,
    gives an empty dict.
    """
    tags = scope.get(SCOPE_TAGS_KEY) if isinstance(scope, Mapping) else None
    if not isinstance(tags, Mapping):
        return {}
    if not all(isinstance(key, str) and isinstance(value, str) for key, value in tags.items()):
        return {}
    return dict(tags)


# ----------------------------------------------------------------------- gate

UNAUTH_FORM = "send the token as Authorization: Bearer <token>"
UNAUTH_INVALID = "the token is not valid or was revoked"
UNAUTH_REQUIRED = "this server needs a token: send Authorization: Bearer <token>"
RATE_MESSAGE = "too many requests for this caller's plan; wait retry_after_s seconds"
CROSS_SITE_MESSAGE = "local mode does not answer requests made by other web sites"
WWW_AUTHENTICATE = 'Bearer realm="pastsearch"'

_BEARER_RE = re.compile(r"(?i)bearer +([\x21-\x7e]{1,512})")
# Sec-Fetch-Site values that do not mark a request as made by another site.
_OWN_SITE = frozenset({"same-origin", "none"})
# The headers by which mode.request_mode recognises a cross-site browser request that has no Origin.
_CROSS_SITE_MARKERS = frozenset({"sec-fetch-site", "referer"})


class GateRefusal(Exception):
    """A request the gate did not admit: the envelope to answer with and its headers.

    ``envelope`` is an error envelope (``unauthorized``, ``forbidden_mode`` or
    ``rate_limited``); ``headers`` are the response headers that go with it
    (``WWW-Authenticate`` or ``Retry-After``). The exception text is the
    error kind only: it never holds a token or anything else the caller sent.
    """

    def __init__(self, envelope: dict[str, Any], headers: Mapping[str, str] | None = None) -> None:
        error = envelope.get("error") if isinstance(envelope, Mapping) else None
        kind = error.get("kind") if isinstance(error, Mapping) else None
        if not isinstance(kind, str):
            raise ValueError("a GateRefusal needs an error envelope")
        super().__init__(kind)
        self.envelope: dict[str, Any] = envelope
        self.headers: dict[str, str] = dict(headers or {})

    def response(self) -> Response:
        """``envelope_response(self.envelope, headers=self.headers)``."""
        return envelope_response(self.envelope, headers=self.headers)


def _scope_headers(scope: Mapping[str, Any]) -> list[tuple[str, str]]:
    """The scope's headers as (lower-case name, value) text pairs; bytes are read as latin-1."""
    pairs: list[tuple[str, str]] = []
    for item in scope.get("headers") or ():
        if not isinstance(item, tuple | list) or len(item) != 2:
            continue
        name, value = item
        if isinstance(name, bytes | bytearray):
            name = bytes(name).decode("latin-1")
        if isinstance(value, bytes | bytearray):
            value = bytes(value).decode("latin-1")
        if isinstance(name, str) and isinstance(value, str):
            pairs.append((name.strip().lower(), value))
    return pairs


def _is_operator_identity(identity: TokenInfo | None) -> bool:
    return (
        identity is not None
        and identity.id == keys.OPERATOR_TOKEN_ID
        and identity.plan == keys.OPERATOR_PLAN
    )


def _unauthorized(message: str) -> GateRefusal:
    return GateRefusal(
        envelope.error("unauthorized", message), {"WWW-Authenticate": WWW_AUTHENTICATE}
    )


class Gate:
    """Decides, for every gated route, whether a request is served and as whom.

    ``cfg`` is the server's ``Config`` (``mode`` and ``require_token`` are
    read). ``keystore`` is its ``keys.KeyStore``, built with
    ``routes=tools.route_names()``. One gate serves the HTTP routes, the MCP
    endpoint and the chat endpoint, so a caller has one allowance across all
    of them.

    The gate never sets a mode itself (``mode.request_mode`` does), never
    treats a wrong token as an anonymous caller, and never logs or returns a
    token, an address or a header value.
    """

    def __init__(self, cfg: Config, keystore: KeyStore) -> None:
        mode_module.capabilities(getattr(cfg, "mode", None))  # ValueError for an unknown mode
        self.cfg = cfg
        self.keystore = keystore
        self._routes = tools.route_names()

    async def admit(self, scope: Mapping[str, Any], route: str) -> Caller:
        """Authenticate, decide the mode and check the limits of one request.

        ``scope`` is the ASGI scope of the request and ``route`` its route
        name (one of ``tools.route_names()``, never the request path).

        In order: at most one ``Authorization`` header, which must read
        ``Bearer <token>`` and name a live token; no token at all is refused
        when ``cfg.require_token`` is on. The mode is
        ``mode.request_mode(cfg, headers, client_host, is_operator,
        tokens_configured=keystore.tokens_configured())``. A request that a
        browser marks as made by another site (a ``Sec-Fetch-Site`` other
        than ``same-origin`` or ``none``, and no ``Origin``), that did not
        present the operator's token and that would have been served in local
        mode without that mark, is refused. Then the plan's limits are
        counted, and the caller's key for the runner's limits is worked out.

        Returns the ``Caller``. Raises ``GateRefusal``: ``unauthorized`` (401,
        with ``WWW-Authenticate``), ``forbidden_mode`` (403, the cross-site
        case; nothing is counted against a limit) or ``rate_limited`` (429,
        with ``Retry-After``). Raises ``ValueError`` for a route that is not
        one of ``tools.route_names()``, which is a programming error. Nothing
        has been queued, validated or looked up in the store when it returns.
        """
        if not isinstance(route, str) or route not in self._routes:
            raise ValueError("route is not one of tools.route_names(); pass the route's name")
        pairs = _scope_headers(scope)

        # 1 to 4: the token.
        presented = [value for name, value in pairs if name == "authorization"]
        info: TokenInfo | None = None
        if len(presented) > 1:
            raise _unauthorized(UNAUTH_FORM)
        if presented:
            found = _BEARER_RE.fullmatch(presented[0].strip())
            if found is None:
                raise _unauthorized(UNAUTH_FORM)
            info = await asyncio.to_thread(self.keystore.authenticate, found.group(1))
            if info is None:
                raise _unauthorized(UNAUTH_INVALID)
        elif getattr(self.cfg, "require_token", False) is True:
            raise _unauthorized(UNAUTH_REQUIRED)
        token_presented = info is not None

        # 5: operator, client address, mode, identity.
        is_operator = _is_operator_identity(info)
        client = scope.get("client")
        client_ip = client[0] if client and isinstance(client[0], str) else None
        raw_headers = list(scope.get("headers") or ())
        configured_local = getattr(self.cfg, "mode", None) == mode_module.LOCAL
        tokens_configured = False
        if configured_local and not is_operator:
            # Only this case reads it: with any token configured, loopback alone is shared.
            tokens_configured = await asyncio.to_thread(self.keystore.tokens_configured)
        mode = mode_module.request_mode(
            self.cfg, raw_headers, client_ip, is_operator, tokens_configured=tokens_configured
        )

        # 6: a cross-site browser request never runs, where it would have been local.
        if not is_operator and configured_local and self._cross_site(pairs):
            unmarked = [(name, value) for name, value in pairs if name not in _CROSS_SITE_MARKERS]
            would_be = mode_module.request_mode(
                self.cfg, unmarked, client_ip, False, tokens_configured=tokens_configured
            )
            if mode == mode_module.LOCAL or would_be == mode_module.LOCAL:
                raise GateRefusal(envelope.error("forbidden_mode", CROSS_SITE_MESSAGE))

        identity = info
        if identity is None and mode == mode_module.LOCAL:
            # request_mode has decided this is the operator on their own machine.
            identity = TokenInfo(
                keys.OPERATOR_TOKEN_ID, keys.OPERATOR_PLAN, keys.OPERATOR_PLAN, None, False
            )

        # 7: the plan's limits, before any work.
        allowed, retry = self.keystore.check_limits(identity, client_ip, route)
        if not allowed:
            raise GateRefusal(
                envelope.error("rate_limited", RATE_MESSAGE, retry_after_s=retry),
                {"Retry-After": str(retry)},
            )

        # 8: the key of the runner's per-caller limits.
        if identity is None:
            key: str | None = "a" + self.keystore.anonymous_id(client_ip)
        elif _is_operator_identity(identity):
            key = None
        else:
            key = f"t{identity.id}"
        return Caller(identity, token_presented, is_operator, mode, client_ip, key)

    @staticmethod
    def _cross_site(pairs: list[tuple[str, str]]) -> bool:
        """True when a browser marked the request as another site's and it carries no Origin."""
        sites = [value.strip().lower() for name, value in pairs if name == "sec-fetch-site"]
        has_origin = any(name == "origin" for name, _ in pairs)
        return bool(sites) and any(site not in _OWN_SITE for site in sites) and not has_origin

    async def meter(
        self,
        caller: Caller,
        route: str,
        *,
        results: int = 0,
        upstream_requests: int = 0,
        tokens_in: int = 0,
        tokens_out: int = 0,
    ) -> None:
        """Count one served call of ``caller`` on ``route`` in the key store.

        ``KeyStore.meter(caller.identity, route, ...)`` runs on another thread
        so a busy database never blocks the event loop. Only the route name
        and the four counts are passed: no query text, address or token.

        Never raises: a failure (a bad route name included) is logged at
        warning level with the exception's type only, and the response the
        caller gets is not changed by it.
        """
        try:
            await asyncio.to_thread(
                self.keystore.meter,
                caller.identity,
                route,
                results,
                tokens_in,
                tokens_out,
                upstream_requests,
            )
        except Exception as exc:
            log.warning("pastsearch: metering failed with %s", type(exc).__name__)


# ----------------------------------------------------------- security headers

API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("x-content-type-options", "nosniff"),
    ("referrer-policy", "no-referrer"),
    ("x-frame-options", "DENY"),
    ("cross-origin-opener-policy", "same-origin"),
    ("cross-origin-resource-policy", "same-origin"),
    ("permissions-policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()"),
)
_DEFAULT_HEADERS: tuple[tuple[str, str], ...] = (
    *SECURITY_HEADERS,
    ("content-security-policy", API_CSP),
    ("cache-control", "no-store"),
)
_DEFAULT_HEADER_BYTES: tuple[tuple[bytes, bytes], ...] = tuple(
    (name.encode("latin-1"), value.encode("latin-1")) for name, value in _DEFAULT_HEADERS
)


class SecurityHeadersMiddleware:
    """Adds the security headers to every HTTP response. Pure ASGI.

    For an ``http`` scope it wraps ``send``: on ``http.response.start`` it
    adds each ``SECURITY_HEADERS`` pair whose name the response lacks, then
    ``content-security-policy`` (``API_CSP``) and ``cache-control: no-store``
    when the response lacks them. It never replaces a header the response
    set itself (the companion page sets its own policy and cache-control).
    Every other scope type (lifespan, websocket) passes through untouched.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (bytes(name), bytes(value)) for name, value in message.get("headers", ())
                ]
                present = {name.lower() for name, _ in headers}
                headers.extend(pair for pair in _DEFAULT_HEADER_BYTES if pair[0] not in present)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


def security_headers() -> dict[str, str]:
    """The headers ``SecurityHeadersMiddleware`` adds, as a new dict.

    ``SECURITY_HEADERS`` plus ``content-security-policy`` (``API_CSP``) and
    ``cache-control: no-store``. For a response sent outside the middleware:
    Starlette sends the response of its ``Exception`` handler from
    ``ServerErrorMiddleware``, which wraps the user middleware, so that
    handler adds these itself.
    """
    return dict(_DEFAULT_HEADERS)


# -------------------------------------------------------- responses and bodies


def json_response(
    payload: Any, status: int = 200, headers: Mapping[str, str] | None = None
) -> Response:
    """A JSON response in the one encoding every route uses.

    The body is ``json.dumps(payload, ensure_ascii=False, separators=(",",
    ":"), allow_nan=False)`` as UTF-8, with ``content-type:
    application/json``. Raises ``ValueError`` when the payload holds NaN or an
    infinity, and ``TypeError`` when it holds something JSON cannot write.
    """
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return Response(
        body.encode("utf-8"),
        status_code=status,
        headers=dict(headers) if headers is not None else None,
        media_type="application/json",
    )


def envelope_response(env: Mapping[str, Any], headers: Mapping[str, str] | None = None) -> Response:
    """The response for an envelope: status ``envelope.http_status(env)``, JSON body.

    ``Retry-After`` is set to ``env["error"]["retry_after_s"]`` when that is
    not None (replacing one given in ``headers``, whatever its case), and is
    not sent otherwise unless ``headers`` holds it. Raises ``ValueError`` for
    anything that is not an envelope.
    """
    status = envelope.http_status(env)
    merged = dict(headers or {})
    error = env.get("error")
    retry = error.get("retry_after_s") if isinstance(error, Mapping) else None
    if retry is not None:
        for name in [name for name in merged if name.lower() == "retry-after"]:
            del merged[name]
        merged["Retry-After"] = str(int(retry))
    return json_response(env, status, merged)


BODY_READ_SECONDS = 20.0  # the longest a request may take to send its body
MAX_JSON_DEPTH = 64  # deeper nesting is refused before the parser sees it

_TOO_SLOW = "the request body took too long to arrive"
_NOT_JSON = "the request body is not valid JSON"
_NOT_JSON_TYPE = "send a JSON body with Content-Type: application/json"
_CUT_SHORT = "the request body did not arrive in full"
_REPEATED_KEY = "the request body gives a key more than once"
_WHOLE_NUMBER_RE = re.compile(r"[0-9]+")
_MAX_LENGTH_DIGITS = 18  # a longer Content-Length is over any limit; it is never converted
# One JSON string literal (also one the text ends inside), or one bracket. A string is taken
# whole and possessively, so the scan is linear and a bracket inside a string is never counted.
_JSON_TOKEN_RE = re.compile(r'"(?:\\.|[^"\\])*+(?:"|\\?\Z)|[\[\]{}]', re.DOTALL)


def _too_large(limit: int) -> ValueError:
    return ValueError(f"the request body is larger than {limit} bytes")


def _too_deep(text: str) -> bool:
    """True when ``text`` nests arrays and objects deeper than ``MAX_JSON_DEPTH`` at any point.

    Counted over the text without parsing it: the count rises on ``[`` and
    ``{`` and falls on ``]`` and ``}`` outside string literals.
    """
    if text.count("[") + text.count("{") <= MAX_JSON_DEPTH:
        return False  # the usual case, decided without a scan
    depth = 0
    for token in _JSON_TOKEN_RE.finditer(text):
        first = token.group()[0]
        if first in "[{":
            depth += 1
            if depth > MAX_JSON_DEPTH:
                return True
        elif first in "]}":
            depth -= 1
    return False


def _refuse_constant(_name: str) -> Any:
    raise ValueError("not a JSON number")


def _finite_float(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("not a finite JSON number")
    return number


class _RepeatedKey(Exception):
    """One JSON object of the body names a key twice. Carries nothing the caller sent."""


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """One JSON object as a dict; ``_RepeatedKey`` when it names a key more than once.

    The parser alone would keep the last value and say nothing, so two
    readers of one body (a filter in front of the server, and the server)
    could each see a different request.
    """
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise _RepeatedKey()
        found[key] = value
    return found


async def read_json_body(
    request: Request, limit: int, *, read_seconds: float = BODY_READ_SECONDS
) -> Any:
    """The parsed JSON body of ``request``; ``{}`` for an empty body.

    ``limit`` is the most bytes read and ``read_seconds`` the longest the
    whole body may take to arrive. Raises ``ValueError``, and never
    ``JSONDecodeError``, ``RecursionError`` or ``TimeoutError`` (which the
    envelope would report as an internal error), with these messages:

    - a ``Content-Length`` over ``limit``, or more than ``limit`` bytes read:
      "the request body is larger than <limit> bytes";
    - a body not complete within ``read_seconds``: "the request body took
      too long to arrive";
    - a caller that went away before the body was complete: "the request
      body did not arrive in full";
    - a non-empty body whose ``Content-Type`` does not start with
      ``application/json``: "send a JSON body with Content-Type:
      application/json";
    - a ``Content-Length`` that is not a whole number, bytes that are not
      UTF-8 JSON, JSON nested deeper than ``MAX_JSON_DEPTH``, or JSON holding
      NaN or an infinity: "the request body is not valid JSON";
    - a JSON object, at any depth, that names one key twice (the query
      string's rule for a repeated parameter): "the request body gives a key
      more than once".

    No message repeats anything the caller sent. A bad ``limit`` or
    ``read_seconds`` is a ``ValueError`` too. The parser is never given text
    that could exhaust the interpreter's stack, and reading stops as soon as
    more than ``limit`` bytes have arrived.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a whole number of at least 1")
    _check_seconds(read_seconds, "read_seconds")

    for declared in request.headers.getlist("content-length"):
        digits = declared.strip()
        if _WHOLE_NUMBER_RE.fullmatch(digits) is None:
            raise ValueError(_NOT_JSON)
        if len(digits) > _MAX_LENGTH_DIGITS or int(digits) > limit:
            raise _too_large(limit)

    chunks: list[bytes] = []
    size = 0
    try:
        async with asyncio.timeout(read_seconds):
            async with aclosing(request.stream()) as stream:
                async for chunk in stream:
                    size += len(chunk)
                    if size > limit:
                        raise _too_large(limit)
                    chunks.append(chunk)
    except TimeoutError:
        raise ValueError(_TOO_SLOW) from None
    except ClientDisconnect:
        raise ValueError(_CUT_SHORT) from None
    body = b"".join(chunks)
    if not body:
        return {}

    content_type = request.headers.get("content-type", "")
    if not content_type.strip().lower().startswith("application/json"):
        raise ValueError(_NOT_JSON_TYPE)
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(_NOT_JSON) from None
    if _too_deep(text):
        raise ValueError(_NOT_JSON)
    try:
        return json.loads(
            text,
            parse_constant=_refuse_constant,
            parse_float=_finite_float,
            object_pairs_hook=_unique_keys,
        )
    except _RepeatedKey:
        raise ValueError(_REPEATED_KEY) from None
    except (ValueError, RecursionError):
        raise ValueError(_NOT_JSON) from None


def _check_seconds(seconds: object, name: str) -> None:
    if (
        isinstance(seconds, bool)
        or not isinstance(seconds, int | float)
        or not math.isfinite(seconds)
        or seconds <= 0
    ):
        raise ValueError(f"{name} must be a finite number of seconds above 0")


def bounded_receive(
    receive: Receive,
    *,
    seconds: float = BODY_READ_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> Receive:
    """A ``receive`` callable that gives a request body ``seconds`` to arrive.

    For an app that reads the body itself (the MCP endpoint). Until the last
    ``http.request`` message (``more_body`` false) has been passed on, each
    wait for a message is cut at the moment ``seconds`` after this function
    was called. When that moment passes, the wrapper returns
    ``{"type": "http.disconnect"}`` and keeps returning it, so the app sees a
    client that went away. After the body is complete (or the client really
    disconnected) it passes ``receive`` through untouched, so a long-lived
    response can still wait for the disconnect.

    Raises ``ValueError`` for ``seconds`` that is not a finite number above 0.
    It never reads or keeps a message's content.
    """
    _check_seconds(seconds, "seconds")
    deadline = clock() + seconds
    done = False
    cut = False

    async def bounded() -> Message:
        nonlocal done, cut
        if done:
            return await receive()
        if cut:
            return {"type": "http.disconnect"}
        remaining = deadline - clock()
        if remaining <= 0:
            cut = True
            return {"type": "http.disconnect"}
        try:
            message = await asyncio.wait_for(receive(), timeout=remaining)
        except TimeoutError:
            cut = True
            return {"type": "http.disconnect"}
        kind = message.get("type")
        if kind == "http.disconnect" or (
            kind == "http.request" and not message.get("more_body", False)
        ):
            done = True
        return message

    return bounded


_QUIET_LOGGERS: tuple[str, ...] = ("httpx", "httpcore", "fastmcp", "FastMCP", "mcp")


def quiet_library_loggers() -> None:
    """Hold the loggers of the HTTP and MCP libraries at WARNING or above.

    ``httpx`` logs the full address of every request at INFO, and the search
    lanes put the question into such addresses, so an INFO handler on the
    root logger would write questions down. This sets the loggers ``httpx``,
    ``httpcore``, ``fastmcp``, ``FastMCP`` and ``mcp`` to WARNING when their
    effective level is lower. Idempotent. It never lowers a level and never
    touches the root logger or a handler.
    """
    for name in _QUIET_LOGGERS:
        logger = logging.getLogger(name)
        if logger.getEffectiveLevel() < logging.WARNING:
            logger.setLevel(logging.WARNING)


# ----------------------------------------------------------------------- CORS


def cors_middleware(settings: ServerSettings) -> list[Middleware]:
    """The CORS middleware of the app, as a list for ``Starlette(middleware=...)``.

    ``[]`` when ``settings.cors_origins`` is empty: CORS is off and no
    ``Access-Control-*`` header is ever sent. Otherwise one
    ``CORSMiddleware`` that allows exactly those origins, the methods GET and
    POST, the request headers ``authorization``, ``content-type``,
    ``mcp-protocol-version`` and ``mcp-session-id``, exposes ``retry-after``
    and ``mcp-session-id``, and never allows credentials. Raises
    ``ValueError`` for anything that is not a ``ServerSettings``.
    """
    if not isinstance(settings, ServerSettings):
        raise ValueError("settings must be a ServerSettings")
    if not settings.cors_origins:
        return []
    return [
        Middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_origins),
            allow_methods=["GET", "POST"],
            allow_headers=[
                "authorization",
                "content-type",
                "mcp-protocol-version",
                "mcp-session-id",
            ],
            expose_headers=["retry-after", "mcp-session-id"],
            allow_credentials=False,
            max_age=600,
        )
    ]
