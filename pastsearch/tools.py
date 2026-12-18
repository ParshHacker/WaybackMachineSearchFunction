"""The tools of the serving layer: one binding, one registry, one worker thread.

Everything that lets a person, a program or an AI system call pastsearch (the
HTTP API, the MCP server, the OpenAI-compatible endpoint, the OpenAPI document)
is generated from this module, so the surfaces cannot drift apart.

``Retrieval``
    The one binding to the retrieval functions (search, fetch, timeline,
    trails, the extractive answer, the citation check, the Wayback client, the
    answer log, the lane plans and the window). ``BUILD2`` binds the real
    ones; each of its fields imports its module only when it is called, so
    importing this module loads none of them. Tests bind stand-ins and the
    demo binds packaged data.
``ToolRegistry``
    Ten ``ToolSpec`` objects: name, title, a description written for a model,
    the JSON Schema of the parameters, the modes that may call the tool and
    the function that runs it. ``validate`` is the only place arguments are
    checked, with fixed messages that never repeat what the caller sent.
``ToolRunner``
    Runs every call on one dedicated worker thread, in a new empty context,
    inside one per-answer budget, so the event loop never waits on the store
    or the network and one call never sends more than ``cfg.per_answer_cap``
    requests to the Archive. It keeps each caller other than the operator to
    a few calls in flight and to a daily share of the install's Archive
    requests.

A shared server must not be a proxy. This module therefore never binds the
live-page check, passes the request's mode to every retrieval function,
never sets ``worker`` or ``question``, refuses private and loopback addresses
in shared mode (``is_private_address``), refuses in both modes an address that
could steer a request on an archive's own host (``unsafe_address``), keeps
``verify_answer`` from being used to read stored text out, and checks every
shared answer for rows of local-only sources before it leaves
(``shared_leak``).

This module must never import a web framework, build a ``Net``, send a
request itself, log or echo a question, an address or a token, or name a
retrieval module outside a function body.
"""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import contextvars
import copy
import dataclasses
import ipaddress
import logging
import math
import re
import threading
import time
import types
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pastsearch import envelope, licences, util
from pastsearch import mode as mode_module
from pastsearch.config import MODES
from pastsearch.coverage import Coverage
from pastsearch.net import PastsearchError

if TYPE_CHECKING:
    from pastsearch.app import App

__all__ = [
    "ANSWERER_THREADS",
    "BUILD2",
    "BUSY_MESSAGE",
    "CALLER_BUSY_MESSAGE",
    "CALLER_UPSTREAM_MESSAGE",
    "CALL_TAGS",
    "FETCH_STEPS",
    "LANE_NAMES",
    "LEAK_MESSAGE",
    "MAX_DEADLINE_S",
    "MAX_QUEUE",
    "MAX_TRACKED_CALLERS",
    "MAX_VERIFY_QUOTES",
    "PRIVATE_MESSAGE",
    "PRIVATE_SUFFIXES",
    "REMOTE_TOOLS",
    "SHARED_EGRESS_HOSTS",
    "SHUTDOWN_MESSAGE",
    "TAG_KEYS",
    "TOOL_NAMES",
    "UNSAFE_MESSAGE",
    "VERIFY_PAGE_MESSAGE",
    "VERIFY_SIZE_MESSAGE",
    "WITHHELD_MESSAGE",
    "CallOutcome",
    "Retrieval",
    "RunnerBusy",
    "ToolContext",
    "ToolRegistry",
    "ToolRunner",
    "ToolSpec",
    "build2_retrieval",
    "current_tags",
    "default_specs",
    "echo",
    "egress_allowed",
    "finish",
    "is_private_address",
    "recorded",
    "route_names",
    "shared_leak",
    "tool_coverage",
    "unsafe_address",
]

log = logging.getLogger("pastsearch.tools")

# ------------------------------------------------------------------ constants

TOOL_NAMES: tuple[str, ...] = (
    "search_past",
    "search",
    "fetch",
    "history",
    "host_as_of",
    "timeline",
    "trails",
    "answer_past",
    "verify_answer",
    "coverage",
)
# The search lanes, in the order the lane registry builds them.
LANE_NAMES: tuple[str, ...] = ("local", "delicious", "arquivo", "hn")
# The steps of the fetch chain, in order.
FETCH_STEPS: tuple[str, ...] = ("live", "wayback", "commoncrawl", "local")
# A host is allowed when it equals one of these or is a subdomain of one (web.archive.org is).
SHARED_EGRESS_HOSTS: tuple[str, ...] = (
    "archive.org",
    "index.commoncrawl.org",
    "data.commoncrawl.org",
    "arquivo.pt",
)
PRIVATE_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".intranet",
    ".private",
    ".corp",
    ".home",
    ".lan",
    ".home.arpa",
)
# The tools that can send a request to an archive (ToolSpec.remote is True for exactly these).
REMOTE_TOOLS: tuple[str, ...] = ("search_past", "fetch", "history", "host_as_of")
TAG_KEYS: tuple[str, ...] = ("demo_fault",)
CALL_TAGS: contextvars.ContextVar[Mapping[str, str]] = contextvars.ContextVar(
    "pastsearch_call_tags", default=types.MappingProxyType({})
)
MAX_QUEUE = 1000
MAX_DEADLINE_S = 3600.0
# Answerers (the functions behind OpenAI-compatible models) running at once; the next is refused.
ANSWERER_THREADS = 8
# Caller keys the daily Archive count keeps; later ones share "*".
MAX_TRACKED_CALLERS = 100_000
# Quotes one verify_answer call may carry, in both modes.
MAX_VERIFY_QUOTES = 100
BUSY_MESSAGE = "the server is busy; try again in a moment"
CALLER_BUSY_MESSAGE = "too many of your requests are running at once; wait for one to finish"
CALLER_UPSTREAM_MESSAGE = (
    "your share of today's requests to the archives is used up; it resets at 00:00 UTC"
)
SHUTDOWN_MESSAGE = "the server is shutting down"
PRIVATE_MESSAGE = "addresses on private networks are looked up in local mode only"
UNSAFE_MESSAGE = "that address cannot be looked up"
VERIFY_SIZE_MESSAGE = "the answer has too many quotes to check in one call"
VERIFY_PAGE_MESSAGE = (
    "on a shared server an answer may cite each page only as often as answer_past does"
)
LEAK_MESSAGE = "the answer was withheld by the shared-mode licence check"
WITHHELD_MESSAGE = "the answer failed its own citation check and was withheld"

_HTTP_METHODS: tuple[tuple[str, ...], ...] = (("GET", "POST"), ("POST",))
_SAFE_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,39}")
_INTEGER_TEXT_RE = re.compile(r"-?[0-9]{1,9}")
_TAG_VALUE_RE = re.compile(r"[a-z_]{1,40}")
_TYPE_WORDS: Mapping[str, str] = types.MappingProxyType(
    {
        "string": "text",
        "integer": "a whole number",
        "array": "a list",
        "object": "an object",
        "null": "null",
    }
)
# A string schema with a pattern and no maxLength is cut off here before the pattern runs.
_PATTERN_ONLY_MAX = 64
_LEAK_DEPTH = 100
_MAX_NAME_CHARS = 40
_MAX_CALLER_KEY_CHARS = 80
_MAX_NOTICE_CHARS = 300
_MAX_EXAMPLES = 6
_EXAMPLE_KEYS = ("query", "date_from", "date_to")
_MAX_UPSTREAM_PER_DAY = 1_000_000
_DAY_SECONDS = 86400.0
_OTHER_CALLERS = "*"


class RunnerBusy(Exception):
    """Raised by ToolRunner.run_answerer when every answerer thread is taken. Carries no text."""


def current_tags() -> Mapping[str, str]:
    """The tags of the tool call running in this context (``CALL_TAGS.get()``); read-only.

    A ``Retrieval`` implementation may read it (the demo reads ``"demo_fault"``); the binding
    to the real functions ignores it. Outside a call it is empty. Never raises.
    """
    return CALL_TAGS.get()


# ---------------------------------------------------------------------- specs


@dataclass(frozen=True)
class ToolSpec:
    """One tool, defined once for every surface.

    ``name`` is one of ``TOOL_NAMES``; ``title`` is short, for people and MCP clients;
    ``description`` is written for a model to read; ``mode_notes`` maps a mode to a sentence
    added for that mode; ``parameters`` is the JSON Schema of the arguments (type object,
    ``additionalProperties`` false); ``data_schema`` is a reference to the tool's data shape
    in the OpenAPI document; ``modes`` are the modes that may call it; ``http_methods`` is
    ``("GET", "POST")`` or ``("POST",)``; ``run`` is called on the worker thread with a
    ``ToolContext`` and the checked arguments and returns an envelope; ``results`` counts the
    results of a success envelope. ``at_least_one`` names parameters of which one must be
    given; ``one_group_of`` names groups of which exactly one must be given in full;
    ``date_params`` are read as dates after the schema check; ``url_params`` are checked by
    ``unsafe_address`` in both modes and by ``is_private_address`` in shared mode;
    ``read_only`` is the MCP hint; ``remote`` says the tool can send a request to an archive.

    Raises ``ValueError`` for a name outside ``TOOL_NAMES``, a schema that is not an object
    schema with ``additionalProperties`` false, modes that are empty or not a subset of
    ``config.MODES``, other HTTP methods, a rule naming a parameter the schema does not have,
    or a ``remote`` that is not a bool.
    """

    name: str
    title: str
    description: str
    mode_notes: Mapping[str, str]
    parameters: Mapping[str, Any]
    data_schema: Mapping[str, Any]
    modes: frozenset[str]
    http_methods: tuple[str, ...]
    run: Callable[[ToolContext, dict[str, Any]], dict[str, Any]]
    results: Callable[[dict[str, Any]], int]
    at_least_one: tuple[str, ...] = ()
    one_group_of: tuple[tuple[str, ...], ...] = ()
    date_params: tuple[str, ...] = ()
    url_params: tuple[str, ...] = ()
    read_only: bool = True
    remote: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or self.name not in TOOL_NAMES:
            raise ValueError(f"a tool name must be one of {', '.join(TOOL_NAMES)}")
        params = self.parameters
        if (
            not isinstance(params, Mapping)
            or params.get("type") != "object"
            or params.get("additionalProperties") is not False
            or not isinstance(params.get("properties"), Mapping)
        ):
            raise ValueError(
                f"{self.name}: parameters must be an object schema with additionalProperties false"
            )
        modes = frozenset(self.modes) if not isinstance(self.modes, str) else frozenset()
        if not modes or not modes <= set(MODES):
            raise ValueError(f"{self.name}: modes must be a non-empty subset of {', '.join(MODES)}")
        object.__setattr__(self, "modes", modes)
        methods = tuple(self.http_methods)
        if methods not in _HTTP_METHODS:
            raise ValueError(f"{self.name}: http_methods must be ('GET', 'POST') or ('POST',)")
        object.__setattr__(self, "http_methods", methods)
        properties = params["properties"]
        named = [
            *self.at_least_one,
            *(member for group in self.one_group_of for member in group),
            *self.date_params,
            *self.url_params,
        ]
        for parameter in named:
            if parameter not in properties:
                raise ValueError(f"{self.name}: a rule names a parameter the schema does not have")
        if not isinstance(self.remote, bool):
            raise ValueError(f"{self.name}: remote must be True or False")

    def description_for(self, mode: str) -> str:
        """``description``, then a space and ``mode_notes[mode]`` when that note exists.

        Raises ``ValueError`` for a mode that is not "shared" or "local".
        """
        _check_mode(mode)
        note = self.mode_notes.get(mode)
        return f"{self.description} {note}" if note else self.description


@dataclass(frozen=True)
class Retrieval:
    """The retrieval functions the serving layer calls, and nothing else.

    Each field is a callable with the signature of the real function it stands for:
    ``search_past`` and ``search`` return envelopes and never raise; ``fetch`` returns an
    object with ``to_dict()``; ``timeline`` and ``trails`` return lists of such objects;
    ``extractive_answer`` returns an answer with ``period``, ``later_copies``, ``coverage``,
    ``to_dict()`` and ``render_text()``; ``validate`` returns a report with ``ok``, ``errors``
    and ``to_dict()``; ``ensure_budget(cap)`` is a context manager yielding a budget with
    ``used``; ``wayback_of(app)`` gives an object with ``history`` and ``host_captures``;
    ``answers_of(app)`` gives an object with ``url_of``; ``lanes_of(app, mode)`` gives the
    lane plans; ``window_of`` gives a window with ``to_dict()``. There is no field for the
    live-page check, so nothing in the serving layer can call it.
    """

    search_past: Callable[..., dict[str, Any]]
    search: Callable[..., dict[str, Any]]
    fetch: Callable[..., Any]
    timeline: Callable[..., list[Any]]
    trails: Callable[..., list[Any]]
    extractive_answer: Callable[..., Any]
    validate: Callable[..., Any]
    ensure_budget: Callable[..., AbstractContextManager[Any]]
    wayback_of: Callable[[App], Any]
    answers_of: Callable[[App], Any]
    lanes_of: Callable[[App, str], list[Any]]
    window_of: Callable[..., Any]


# --------------------------------------------------------- the real binding


def _search_past(
    app: App,
    query: str,
    date_from: Any,
    date_to: Any,
    limit: int = 30,
    lanes: Sequence[str] | None = None,
    mode: str = "shared",
    *,
    rank_mode: str = "gated",
) -> dict[str, Any]:
    """``pastsearch.search.search_past`` (Build 2 section 11.2): an envelope, never an exception."""
    from pastsearch.search import search_past

    return search_past(app, query, date_from, date_to, limit, lanes, mode, rank_mode=rank_mode)


def _search(app: App, query: str, limit: int = 20, mode: str = "shared") -> dict[str, Any]:
    """``pastsearch.search.search`` (Build 2 section 11.2): an envelope, never an exception."""
    from pastsearch.search import search

    return search(app, query, limit, mode)


def _fetch(
    app: App,
    url: str,
    when: Any = None,
    max_chars: int = 20000,
    *,
    question: str | None = None,
    worker: bool = False,
    mode: str = "shared",
    coverage: Coverage | None = None,
) -> Any:
    """``pastsearch.fetch.fetch`` (Build 2 section 8.1); every parameter is passed on unchanged."""
    from pastsearch.fetch import fetch

    return fetch(
        app, url, when, max_chars, question=question, worker=worker, mode=mode, coverage=coverage
    )


def _timeline(
    hits_or_query: Any,
    date_from: Any,
    date_to: Any,
    grain: str = "year",
    *,
    app: App | None = None,
    mode: str = "shared",
    limit: int = 500,
) -> list[Any]:
    """``pastsearch.timeline.timeline`` (Build 2 section 11.3)."""
    from pastsearch.timeline import timeline

    return timeline(hits_or_query, date_from, date_to, grain, app=app, mode=mode, limit=limit)


def _trails(
    app: App, answer_id: str, hit_id: str, *, mode: str = "shared", limit: int = 20
) -> list[Any]:
    """``pastsearch.trails.trails`` (Build 2 section 11.4)."""
    from pastsearch.trails import trails

    return trails(app, answer_id, hit_id, mode=mode, limit=limit)


def _extractive_answer(
    app: App,
    question: str,
    date_from: Any,
    date_to: Any,
    mode: str = "shared",
    *,
    hits: Sequence[Any] | None = None,
    limit: int = 30,
) -> Any:
    """``pastsearch.answer_extractive.extractive_answer`` (Build 2 section 12.1)."""
    from pastsearch.answer_extractive import extractive_answer

    return extractive_answer(app, question, date_from, date_to, mode, hits=hits, limit=limit)


def _validate(answer: Any, app: App, mode: str) -> Any:
    """``pastsearch.citecheck.validate`` (Build 2 section 12.2)."""
    from pastsearch.citecheck import validate

    return validate(answer, app, mode)


def _ensure_budget(cap: int | None = None) -> AbstractContextManager[Any]:
    """``pastsearch.net.ensure_budget`` (Build 2 section 4.3): the per-answer budget."""
    from pastsearch.net import ensure_budget

    return ensure_budget(cap)


def _wayback_of(app: App) -> Any:
    """``app.wayback`` (Build 2 section 14.1): the Wayback client of this install."""
    return app.wayback


def _answers_of(app: App) -> Any:
    """``app.store.answers`` (Build 2 section 5.1): the log of what each answer returned."""
    return app.store.answers


def _lanes_of(app: App, mode: str) -> list[Any]:
    """``app.lanes(mode)`` (Build 2 section 14.1): every search lane's plan for the mode."""
    return app.lanes(mode)


def _window_of(date_from: Any, date_to: Any, *, require: bool = False) -> Any:
    """``pastsearch.lanes.Window.of`` (Build 2 section 3.2)."""
    from pastsearch.lanes import Window

    return Window.of(date_from, date_to, require=require)


def build2_retrieval() -> Retrieval:
    """The binding to the real retrieval functions.

    Imports nothing when called: each field is a wrapper that imports its module inside its
    own body, so building the ``Retrieval`` never fails and never loads a retrieval module.
    Calling a field raises ``ImportError`` only where that module is missing.
    """
    return Retrieval(
        search_past=_search_past,
        search=_search,
        fetch=_fetch,
        timeline=_timeline,
        trails=_trails,
        extractive_answer=_extractive_answer,
        validate=_validate,
        ensure_budget=_ensure_budget,
        wayback_of=_wayback_of,
        answers_of=_answers_of,
        lanes_of=_lanes_of,
        window_of=_window_of,
    )


BUILD2: Retrieval = build2_retrieval()


# -------------------------------------------------------------------- context


@dataclass(frozen=True)
class ToolContext:
    """What a run function gets besides its arguments.

    ``mode`` is the request's mode, decided by ``mode.request_mode`` and nothing else;
    ``notice`` is shown by the coverage tool (the demo sets it); ``examples`` are question
    and period triples the coverage tool offers.
    """

    app: App
    retrieval: Retrieval
    mode: str
    registry: ToolRegistry
    notice: str | None
    examples: tuple[Mapping[str, str | None], ...]


def _check_mode(mode: object) -> str:
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    return mode


# ------------------------------------------------------ addresses and egress


def is_private_address(url: str) -> bool:
    """True when the address names this machine or a private network, or when its host cannot be
    read at all (the check fails closed). Used in shared mode only. Never raises.

    The host is the one inside a replay link when the address is one. Private: an empty
    host; ``localhost``; a name under one of ``PRIVATE_SUFFIXES``; an IP literal that is not
    global (an IPv4-mapped IPv6 literal is judged by its IPv4 address); an IPv6 literal that
    cannot be read; a name with no dot (a single label, or a whole-number address); and a
    name whose last label is all digits or starts with ``0x`` (the short and octal forms
    resolvers read as IPv4).
    """
    try:
        host = util.host_of(util.unwrap_archive_url(url)).lower()
        host = host.replace("[", "").replace("]", "")
        if host.endswith("."):
            host = host[:-1]
        if not host:
            return True
        if host == "localhost" or host.endswith(PRIVATE_SUFFIXES):
            return True
        try:
            address: Any = ipaddress.ip_address(host.split("%", 1)[0])
        except ValueError:
            address = None
        if address is not None:
            mapped = getattr(address, "ipv4_mapped", None)
            if mapped is not None:
                address = mapped
            return not address.is_global
        if ":" in host:
            return True
        if "." not in host:
            return True
        last = host.rsplit(".", 1)[-1]
        return last.isdigit() or last.startswith("0x")
    except Exception:
        return True


def _unsafe_text(text: object) -> bool:
    if not isinstance(text, str):
        return True
    if "\\" in text or any(ord(char) < 0x21 or ord(char) == 0x7F for char in text):
        return True
    head = re.split(r"[?#]", text, maxsplit=1)[0]
    return any(urllib.parse.unquote(piece) in (".", "..") for piece in head.split("/"))


def unsafe_address(url: str) -> bool:
    """True when the address could change which endpoint of an archive a request reaches.
    Used in both modes. Never raises.

    Unsafe: a backslash, a space or a control character anywhere; or, before the first ``?``
    or ``#``, a path piece that is ``.`` or ``..``, written out or percent-encoded. Both the
    address as given and the address inside a replay link are tested, because a replay link
    is unwrapped before its address is used. The reason: an archive's replay address is its
    prefix followed by the caller's address as written, and an HTTP client collapses dot
    segments before it sends, which would turn a read of one capture into a request to
    another endpoint of the same host.
    """
    try:
        return _unsafe_text(url) or _unsafe_text(util.unwrap_archive_url(url))
    except Exception:
        return True


def egress_allowed(host: str) -> bool:
    """True when ``host`` (lower-cased, no port) equals one of ``SHARED_EGRESS_HOSTS`` or is a
    subdomain of one. False for anything that is not text. Never raises."""
    if not isinstance(host, str):
        return False
    name = host.strip().lower().rstrip(".")
    return any(name == allowed or name.endswith("." + allowed) for allowed in SHARED_EGRESS_HOSTS)


# ---------------------------------------------------------------- shared leak


def _leaks(value: Any, sources: Mapping[str, Mapping[str, Any]], depth: int) -> bool:
    if depth > _LEAK_DEPTH:
        return True
    if isinstance(value, Mapping):
        for key in ("source", "lane"):
            named = value.get(key)
            if isinstance(named, str) and not licences.serve_shared_allowed(named, sources):
                return True
        lanes = value.get("lanes")
        if isinstance(lanes, list | tuple):
            for item in lanes:
                if isinstance(item, str) and not licences.serve_shared_allowed(item, sources):
                    return True
        if value.get("n_users") is not None:
            return True
        if value.get("evidence_basis") == "bookmark":
            return True
        if value.get("kind") == "co_tagged":
            return True
        return any(_leaks(item, sources, depth + 1) for item in value.values())
    if isinstance(value, list | tuple):
        return any(_leaks(item, sources, depth + 1) for item in value)
    return False


def shared_leak(
    env: Mapping[str, Any], sources: Mapping[str, Mapping[str, Any]], tool: str
) -> bool:
    """True when a success envelope's data holds anything shared mode must not show. Never raises.

    It walks ``env["data"]`` only (never ``coverage``), through dicts and lists to a depth of
    100; deeper counts as a leak. A leak is: a ``source`` or ``lane`` whose manifest entry
    does not allow shared serving (or is missing); such a name in a ``lanes`` list; an
    ``n_users`` value; an ``evidence_basis`` of ``bookmark``; a ``kind`` of ``co_tagged``; or,
    for the ``fetch`` tool, any page text. An error envelope is never a leak. Any exception
    inside the walk counts as a leak, so the check fails closed.
    """
    try:
        if not env.get("ok"):
            return False
        data = env.get("data")
        if tool == "fetch" and isinstance(data, Mapping):
            text = data.get("text")
            if text is not None and text != "":
                return True
        return _leaks(data, sources, 0)
    except Exception:
        return True


def route_names() -> frozenset[str]:
    """The route names a KeyStore accepts (``KeyStore(routes=route_names())``): ``/v1/<tool>``
    for each tool, ``/v1/tombstones/version``, ``/v1/chat/completions``, ``/v1/models``,
    ``/mcp``, and ``mcp:<tool>`` for each tool. Fixed text only: nothing a caller wrote."""
    names = {"/v1/tombstones/version", "/v1/chat/completions", "/v1/models", "/mcp"}
    for name in TOOL_NAMES:
        names.add(f"/v1/{name}")
        names.add(f"mcp:{name}")
    return frozenset(names)


# ------------------------------------------------------ run-function helpers


def tool_coverage(context: ToolContext) -> Coverage:
    """A new coverage record on the app's clock, with the exclusion ledger's version and
    freshness already recorded. Raises what the ledger raises (a lost ledger file)."""
    app = context.app
    cov = Coverage(clock=getattr(app, "clock", time.monotonic))
    cov.exclusions(app.exclusions.version(), app.exclusions.freshness())
    return cov


def echo(name: str, args: Mapping[str, Any], mode: str) -> dict[str, Any]:
    """``{"tool": name, **args, "mode": mode}``: the request echo of envelopes built here. It
    goes back to the caller who sent the arguments and is never logged."""
    return {"tool": name, **args, "mode": mode}


def recorded[T](
    cov: Coverage, lane: str, fn: Callable[[], T]
) -> tuple[T | None, PastsearchError | None]:
    """Run ``fn`` inside ``cov.timed(lane)`` and return ``(result, None)``.

    An error pastsearch raises on purpose (``PastsearchError``) is recorded as the lane's
    skip and returned as the second item, with None as the result. Any other exception is
    recorded as ``error`` and propagates. The lane's hits are ``len(result)`` when the result
    is a list.
    """
    caught: PastsearchError | None = None
    result: T | None = None
    with cov.timed(lane) as timer:
        try:
            result = fn()
        except PastsearchError as exc:
            caught = exc
            raise
        if isinstance(result, list):
            timer.hits = len(result)
    if caught is not None:
        return None, caught
    return result, None


# ------------------------------------------------------------ the schemas

_DATE_PATTERN = (
    "^([0-9]{4}(-[0-9]{2}(-[0-9]{2}(T[0-9]{2}:[0-9]{2}(:[0-9]{2})?Z?)?)?)?|[0-9]{4,14})$"
)
_URL_PATTERN = "^[Hh][Tt][Tt][Pp][Ss]?://[^\\s/?#]+[^\\s]*$"
_ANSWER_ID_PATTERN = "^a[a-z2-7]{26}$"
_HIT_ID_PATTERN = "^h[a-z2-7]{16}$"
_HOST_PATTERN = (
    "^[A-Za-z0-9]([A-Za-z0-9-]{0,62}[A-Za-z0-9])?(\\.[A-Za-z0-9]([A-Za-z0-9-]{0,62}[A-Za-z0-9])?)*$"
)

_QUERY: dict[str, Any] = {
    "type": "string",
    "minLength": 1,
    "maxLength": 500,
    "description": 'The topic in plain words, for example "rain barrels". At most 500 characters.',
}
_DATE_FROM: dict[str, Any] = {
    "type": ["string", "null"],
    "minLength": 4,
    "maxLength": 20,
    "pattern": _DATE_PATTERN,
    "description": (
        "Start of the period, inclusive: YYYY, YYYY-MM, YYYY-MM-DD, an ISO date-time in UTC or "
        "a 14-digit Wayback timestamp. A year or month means its first day."
    ),
}
_DATE_TO: dict[str, Any] = {
    "type": ["string", "null"],
    "minLength": 4,
    "maxLength": 20,
    "pattern": _DATE_PATTERN,
    "description": (
        "End of the period, inclusive, in the same forms. A year or month means its last day: "
        "2005 means up to 2005-12-31."
    ),
}
_URL: dict[str, Any] = {
    "type": "string",
    "minLength": 8,
    "maxLength": 2048,
    "pattern": _URL_PATTERN,
    "description": (
        "The page's address (http or https). A Wayback Machine replay link is also accepted."
    ),
}
_ANSWER_ID: dict[str, Any] = {
    "type": "string",
    "pattern": _ANSWER_ID_PATTERN,
    "description": (
        "data.answer_id of a search_past or search result (answers expire after 24 hours)."
    ),
}
_HIT_ID: dict[str, Any] = {
    "type": "string",
    "pattern": _HIT_ID_PATTERN,
    "description": "hit_id of one hit of that answer.",
}


def _piece(piece: Mapping[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(dict(piece))


def _object_schema(required: Sequence[str], properties: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(required),
        "properties": dict(properties),
    }


def _data_ref(name: str) -> dict[str, str]:
    return {"$ref": f"#/components/schemas/{name}"}


# -------------------------------------------------------- the run functions


def _run_search_past(context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    return context.retrieval.search_past(
        context.app,
        args["query"],
        args["date_from"],
        args["date_to"],
        args["limit"],
        args["lanes"],
        context.mode,
        rank_mode=args["rank_mode"],
    )


def _run_search(context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    return context.retrieval.search(context.app, args["query"], args["limit"], context.mode)


def _run_fetch(context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    app, retrieval, mode = context.app, context.retrieval, context.mode
    cov = tool_coverage(context)
    req = echo("fetch", args, mode)
    if args["when"] is not None:
        cov.window(args["when"], args["when"])
    try:
        # The mode is the request's own; the worker flag and the question are never passed.
        result = retrieval.fetch(
            app, args["url"], args["when"], args["max_chars"], mode=mode, coverage=cov
        )
    except (PastsearchError, ValueError) as exc:
        return envelope.from_exception(exc, coverage=cov, request=req)
    return envelope.ok(result.to_dict(), coverage=cov, request=req)


def _run_history(context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    app, retrieval, mode = context.app, context.retrieval, context.mode
    req = echo("history", args, mode)
    url = args["url"]
    if url is None:
        url = retrieval.answers_of(app).url_of(args["answer_id"], args["hit_id"])
        if url is None:
            return envelope.error(
                "not_found", "that hit is not part of a current answer", request=req
            )
        # An address given as url was checked by the runner; one found by id is checked here.
        if unsafe_address(url):
            return envelope.error("bad_request", UNSAFE_MESSAGE, request=req)
        if mode == "shared" and is_private_address(url):
            return envelope.error("forbidden_mode", PRIVATE_MESSAGE, request=req)
    # A replay link stands for the address inside it, as in fetch.
    url = util.unwrap_archive_url(url)
    window = retrieval.window_of(args["date_from"], args["date_to"]).to_dict()
    cov = tool_coverage(context)
    if args["date_from"] is not None or args["date_to"] is not None:
        cov.window(args["date_from"], args["date_to"])
    versions, exc = recorded(
        cov,
        "wayback",
        lambda: retrieval.wayback_of(app).history(
            url, args["date_from"], args["date_to"], args["limit"]
        ),
    )
    if exc is not None:
        return envelope.from_exception(exc, coverage=cov, request=req)
    return envelope.ok(
        {
            "url": url,
            "window": window,
            "versions": [version.to_dict() for version in versions or []],
        },
        coverage=cov,
        request=req,
    )


def _run_host_as_of(context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    app, retrieval, mode = context.app, context.retrieval, context.mode
    req = echo("host_as_of", args, mode)
    window = retrieval.window_of(args["date_from"], args["date_to"], require=True).to_dict()
    cov = tool_coverage(context)
    cov.window(args["date_from"], args["date_to"])
    rows, exc = recorded(
        cov,
        "wayback",
        lambda: retrieval.wayback_of(app).host_captures(
            args["host"], args["date_from"], args["date_to"], args["max_pages"]
        ),
    )
    if exc is not None:
        return envelope.from_exception(exc, coverage=cov, request=req)
    captures = rows or []
    return envelope.ok(
        {
            "host": args["host"],
            "window": window,
            "captures": [row.to_dict() for row in captures],
            "complete": len(captures) < args["max_pages"],
        },
        coverage=cov,
        request=req,
    )


def _run_timeline(context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    app, retrieval, mode = context.app, context.retrieval, context.mode
    window = retrieval.window_of(args["date_from"], args["date_to"]).to_dict()
    buckets = retrieval.timeline(
        args["query"],
        args["date_from"],
        args["date_to"],
        args["grain"],
        app=app,
        mode=mode,
        limit=args["limit"],
    )
    cov = tool_coverage(context)
    if args["date_from"] is not None or args["date_to"] is not None:
        cov.window(args["date_from"], args["date_to"])
    cov.lane("local").searched(sum(bucket.total for bucket in buckets))
    return envelope.ok(
        {
            "query": args["query"],
            "window": window,
            "grain": args["grain"],
            "buckets": [bucket.to_dict() for bucket in buckets],
        },
        coverage=cov,
        request=echo("timeline", args, mode),
    )


def _run_trails(context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    app, retrieval, mode = context.app, context.retrieval, context.mode
    found = retrieval.trails(app, args["answer_id"], args["hit_id"], mode=mode, limit=args["limit"])
    return envelope.ok(
        {
            "answer_id": args["answer_id"],
            "hit_id": args["hit_id"],
            "trails": [trail.to_dict() for trail in found],
        },
        coverage=tool_coverage(context),
        request=echo("trails", args, mode),
    )


def _run_answer_past(context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    app, retrieval, mode = context.app, context.retrieval, context.mode
    date_from, date_to = args["date_from"], args["date_to"]
    warnings: list[str] = []
    if date_from is None and date_to is None:
        year = datetime.fromtimestamp(getattr(app, "wall_clock", time.time)(), UTC).year
        date_to = str(year)
        warnings.append(f"no period was given, so the period is everything up to the end of {year}")
    req = echo("answer_past", {**args, "date_to": date_to}, mode)
    answer = retrieval.extractive_answer(
        app, args["question"], date_from, date_to, mode, limit=args["limit"]
    )
    report = retrieval.validate(answer, app, mode)
    if not report.ok:
        log.warning(
            "pastsearch: answer_past withheld an answer failing %s",
            sorted({str(issue.rule) for issue in report.errors}),
        )
        return envelope.error("internal", WITHHELD_MESSAGE, coverage=answer.coverage, request=req)
    return envelope.ok(
        {
            "answer": answer.to_dict(),
            "text": answer.render_text(),
            "validation": report.to_dict(),
        },
        coverage=answer.coverage,
        warnings=warnings,
        request=req,
    )


def _run_verify_answer(context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    app, retrieval, mode = context.app, context.retrieval, context.mode
    # The answer is never echoed back.
    req = {"tool": "verify_answer", "mode": mode}
    answer = args["answer"]
    quotes: list[Any] = []
    for section in ("period", "later_copies"):
        part = answer.get(section)
        if isinstance(part, list | tuple):
            quotes.extend(part)
    # Every quote is one guess at a stretch of stored text, so their number is bounded: in
    # both modes by size, and on a shared server to what answer_past itself gives per page.
    if len(quotes) > MAX_VERIFY_QUOTES:
        return envelope.error("bad_request", VERIFY_SIZE_MESSAGE, request=req)
    if mode == "shared":
        per_page = collections.Counter(
            str(quote.get("page_id")) for quote in quotes if isinstance(quote, Mapping)
        )
        if per_page and max(per_page.values()) > app.cfg.quotes_per_result:
            return envelope.error("bad_request", VERIFY_PAGE_MESSAGE, request=req)
    report = retrieval.validate(answer, app, mode)
    return envelope.ok({"report": report.to_dict()}, coverage=tool_coverage(context), request=req)


def _fetch_steps(context: ToolContext) -> list[dict[str, str]]:
    app, mode = context.app, context.mode
    if mode == "local":
        live = ("ready", "")
    else:
        live = ("not_enabled", "local mode only")
    if not app.cfg.enable_commoncrawl:
        crawl = ("not_enabled", "turned off in the configuration")
    elif not licences.lane_allowed("commoncrawl", mode, app.sources)[0]:
        crawl = ("not_enabled", "not served in shared mode (licence)")
    else:
        crawl = ("ready", "")
    states = {"live": live, "wayback": ("ready", ""), "commoncrawl": crawl, "local": ("ready", "")}
    return [
        {"name": step, "status": states[step][0], "reason": states[step][1]} for step in FETCH_STEPS
    ]


def _run_coverage(context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    app, retrieval, mode = context.app, context.retrieval, context.mode
    cfg, caps = app.cfg, mode_module.capabilities(mode)
    plans = retrieval.lanes_of(app, mode)
    status = app.net.status()
    left = app.store.budget_remaining()
    data = {
        "mode": mode,
        "capabilities": dataclasses.asdict(caps),
        "lanes": [
            {
                "name": plan.name,
                "status": plan.status,
                "reason": plan.reason,
                "remote": None if plan.lane is None else bool(plan.lane.remote),
            }
            for plan in plans
        ],
        "fetch_steps": _fetch_steps(context),
        "sources": [
            {
                "id": source_id,
                "name": entry["name"],
                "licence": entry["licence"],
                "licence_url": entry["licence_url"],
                "redistributable": entry["redistributable"],
                "commercial_ok": entry["commercial_ok"],
                "serve_shared": entry["serve_shared"],
                "terms_checked_on": entry["terms_checked_on"],
            }
            for source_id, entry in sorted(app.sources.items())
        ],
        "budgets": {
            "per_answer_cap": cfg.per_answer_cap,
            "wayback_requests_left_today": left["wayback_requests"],
            "cdx_rows_left_today": left["cdx_rows"],
            "fetches_left_today": left["fetches"],
            "lane_requests_left_today": dict(status.get("daily", {})),
            "holds": dict(status.get("holds", status.get("rate_limit_holds", {}))),
            "offline": bool(status.get("offline", False)),
        },
        "exclusions": {
            "version": app.exclusions.version(),
            "freshness": app.exclusions.freshness(),
        },
        # 0 means questions are never stored.
        "questions_kept_days": max(0, int(cfg.asks_retention_days)),
        "tools": list(context.registry.names(mode)),
        "notice": context.notice,
        "examples": [dict(example) for example in context.examples],
    }
    return envelope.ok(
        data, coverage=tool_coverage(context), request={"tool": "coverage", "mode": mode}
    )


# ---------------------------------------------------------- result counters


def _count_of(*path: str) -> Callable[[dict[str, Any]], int]:
    """A counter of the list found under ``data`` by ``path``; 0 when it is not there."""

    def count(env: dict[str, Any]) -> int:
        value: Any = env.get("data")
        for key in path:
            value = value.get(key) if isinstance(value, Mapping) else None
        return len(value) if isinstance(value, list | tuple) else 0

    return count


def _count_one(env: dict[str, Any]) -> int:
    return 1


def _count_none(env: dict[str, Any]) -> int:
    return 0


def _count_answer(env: dict[str, Any]) -> int:
    return _count_of("answer", "period")(env) + _count_of("answer", "later_copies")(env)


# ------------------------------------------------------------- the ten specs

_BOTH = frozenset(MODES)
_READ = ("GET", "POST")


def _limit(default: int, high: int, description: str) -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 1,
        "maximum": high,
        "default": default,
        "description": description,
    }


def _nullable(piece: Mapping[str, Any], **changes: Any) -> dict[str, Any]:
    """A copy of a shared piece that also allows null, with the given keys replaced."""
    schema = _piece(piece)
    schema["type"] = [schema["type"], "null"]
    schema.update(changes)
    return schema


def _build_specs() -> tuple[ToolSpec, ...]:
    search_past = ToolSpec(
        name="search_past",
        title="Search the web's past by topic and period",
        description=(
            "Search the web's past by topic and period. Give the topic in plain words and a "
            "period with date_from, date_to or both (YYYY, YYYY-MM or YYYY-MM-DD; a year means "
            "the whole year). Returns pointers to archived pages. Each hit has its capture time "
            "(capture_ts), the date the page gives itself (dateline), a period label and "
            "replay_url, the Wayback Machine link to give the reader. Labels: P1 dated and "
            "captured in the period; P2 captured in the period with no dateline; E written "
            "before the period and captured in it; P3 dated in the period but only a later "
            "capture is held, so the text may have changed; B captured before the period; L "
            "captured after it; U dates in conflict. Only P1, P2 and E are evidence from the "
            "period. Quote only snippet text returned here, word for word, with its link. "
            "data.answer_id with a hit_id is what trails and history take. Read coverage: it "
            "lists every source searched or skipped and why. When nothing is found, say it was "
            "not found in the sources searched, never that it did not exist."
        ),
        mode_notes={
            "shared": (
                "On this shared server quotes are at most 25 words and the Delicious and "
                "Hacker News lanes are not served."
            ),
            "local": (
                "In local mode the Delicious and Hacker News lanes may run, and pages gone from "
                "the live web are listed in dead_pages with archived copies in archived_of_dead."
            ),
        },
        parameters=_object_schema(
            ["query"],
            {
                "query": _piece(_QUERY),
                "date_from": _piece(_DATE_FROM),
                "date_to": _piece(_DATE_TO),
                "limit": _limit(30, 100, "How many results to return, 1 to 100."),
                "lanes": {
                    "type": ["array", "null"],
                    "items": {"type": "string", "enum": list(LANE_NAMES)},
                    "minItems": 1,
                    "maxItems": 4,
                    "uniqueItems": True,
                    "description": (
                        "Search only these lanes. Default: every lane of this install. "
                        "delicious and hn are served in local mode only."
                    ),
                },
                "rank_mode": {
                    "type": "string",
                    "enum": ["gated", "brief"],
                    "default": "gated",
                    "description": (
                        "gated: period evidence first and weak matches dropped. brief: no "
                        "floor, and later copies of period pages (P3) rank above pages written "
                        "before the period (E)."
                    ),
                },
            },
        ),
        data_schema=_data_ref("SearchPastData"),
        modes=_BOTH,
        http_methods=_READ,
        run=_run_search_past,
        results=_count_of("hits"),
        at_least_one=("date_from", "date_to"),
        date_params=("date_from", "date_to"),
        remote=True,
    )
    search = ToolSpec(
        name="search",
        title="Search this install's stored pages",
        description=(
            "Search the pages this install has already stored, by their words, with no period "
            "and no request to any archive. Use it to find a stored page again; use search_past "
            "to research a topic in a period. Returns hits in the same form as search_past and "
            "a data.answer_id for trails and history."
        ),
        mode_notes={},
        parameters=_object_schema(
            ["query"],
            {
                "query": _piece(_QUERY),
                "limit": _limit(20, 100, "How many results to return, 1 to 100."),
            },
        ),
        data_schema=_data_ref("SearchData"),
        modes=_BOTH,
        http_methods=_READ,
        run=_run_search,
        results=_count_of("hits"),
    )
    fetch = ToolSpec(
        name="fetch",
        title="Look up one archived capture",
        description=(
            "Look up one archived capture of an address: title, capture time, dateline, period "
            "label and the Wayback Machine link. when picks the capture nearest that time. A "
            "Wayback replay link is read as the address and time it points to. Each call may "
            "make up to 6 requests to the Internet Archive, so fetch only pages you will use, "
            "and give the reader replay_url."
        ),
        mode_notes={
            "shared": (
                "On this shared server no page text is returned (text is empty) and the live "
                "web is never fetched."
            ),
            "local": (
                "In local mode up to max_chars characters of the stored text are returned, and "
                "a page asked for with no past date may be fetched from the live web."
            ),
        },
        parameters=_object_schema(
            ["url"],
            {
                "url": _piece(_URL),
                "when": {
                    "type": ["string", "null"],
                    "minLength": 4,
                    "maxLength": 20,
                    "pattern": _DATE_PATTERN,
                    "description": (
                        "The capture time wanted, in the forms of date_from. The capture "
                        "nearest it is used; without it, the newest. A 14-digit timestamp "
                        "names one exact capture."
                    ),
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200000,
                    "default": 20000,
                    "description": "Most characters of stored text to return (local mode only).",
                },
            },
        ),
        data_schema=_data_ref("FetchData"),
        modes=_BOTH,
        http_methods=_READ,
        run=_run_fetch,
        results=_count_one,
        date_params=("when",),
        url_params=("url",),
        remote=True,
    )
    history = ToolSpec(
        name="history",
        title="List the versions of one address in the Wayback Machine",
        description=(
            "List the versions of one address held by the Wayback Machine: captures grouped by "
            "content, each with its first and last capture time, the number of captures and a "
            "replay link to the first. Give url, or answer_id with hit_id from a search_past or "
            "search result. date_from and date_to narrow the captures. Makes one request to the "
            "Wayback Machine's CDX API unless the answer is cached."
        ),
        mode_notes={},
        parameters=_object_schema(
            [],
            {
                "url": _nullable(
                    _URL, description="The page's address. Give url, or answer_id with hit_id."
                ),
                "answer_id": _nullable(_ANSWER_ID),
                "hit_id": _nullable(_HIT_ID),
                "date_from": _piece(_DATE_FROM),
                "date_to": _piece(_DATE_TO),
                "limit": _limit(200, 10000, "Most capture rows to read, 1 to 10000."),
            },
        ),
        data_schema=_data_ref("HistoryData"),
        modes=_BOTH,
        http_methods=_READ,
        run=_run_history,
        results=_count_of("versions"),
        one_group_of=(("url",), ("answer_id", "hit_id")),
        date_params=("date_from", "date_to"),
        url_params=("url",),
        remote=True,
    )
    host_as_of = ToolSpec(
        name="host_as_of",
        title="List a host's captured pages in a period",
        description=(
            "List the pages of one host captured in a period, with one request to the Wayback "
            "Machine's CDX API and at most max_pages pages. Give a bare host name and at least "
            "one of date_from and date_to. complete is false when the list was cut at "
            "max_pages. Available in local mode only."
        ),
        mode_notes={},
        parameters=_object_schema(
            ["host"],
            {
                "host": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 253,
                    "pattern": _HOST_PATTERN,
                    "description": (
                        "A bare host name, such as www.example.com: no scheme, path or port."
                    ),
                },
                "date_from": _piece(_DATE_FROM),
                "date_to": _piece(_DATE_TO),
                "max_pages": _limit(500, 500, "Most pages to list, 1 to 500."),
            },
        ),
        data_schema=_data_ref("HostAsOfData"),
        modes=frozenset({"local"}),
        http_methods=_READ,
        run=_run_host_as_of,
        results=_count_of("captures"),
        at_least_one=("date_from", "date_to"),
        date_params=("date_from", "date_to"),
        remote=True,
    )
    timeline = ToolSpec(
        name="timeline",
        title="Count stored evidence per year or month",
        description=(
            "Count the stored evidence for a topic per year or month, split by period label, "
            "using only this install's stored pages and no request to any archive. Use it to "
            "see when a topic was written about; use search_past for the pages themselves. A "
            "bucket is counted by the first of a page's dateline, capture time and evidence "
            "date that falls in the period."
        ),
        mode_notes={},
        parameters=_object_schema(
            ["query"],
            {
                "query": _piece(_QUERY),
                "date_from": _piece(_DATE_FROM),
                "date_to": _piece(_DATE_TO),
                "grain": {
                    "type": "string",
                    "enum": ["year", "month"],
                    "default": "year",
                    "description": "One bucket per year or per month.",
                },
                "limit": _limit(500, 500, "Most stored pages to count, 1 to 500."),
            },
        ),
        data_schema=_data_ref("TimelineData"),
        modes=_BOTH,
        http_methods=_READ,
        run=_run_timeline,
        results=_count_of("buckets"),
        date_params=("date_from", "date_to"),
    )
    trails = ToolSpec(
        name="trails",
        title="Trails from one result",
        description=(
            "Follow on from one result: pages linked from it, its blogroll, other pages of the "
            "same voice and, in local mode, pages bookmarked with the same tags. A trail only "
            "ever leads to a page the same answer already returned, never to a new address. "
            "Give answer_id and hit_id from search_past or search; answers expire after 24 "
            "hours."
        ),
        mode_notes={},
        parameters=_object_schema(
            ["answer_id", "hit_id"],
            {
                "answer_id": _piece(_ANSWER_ID),
                "hit_id": _piece(_HIT_ID),
                "limit": _limit(20, 100, "Most trails to return, 1 to 100."),
            },
        ),
        data_schema=_data_ref("TrailsData"),
        modes=_BOTH,
        http_methods=_READ,
        run=_run_trails,
        results=_count_of("trails"),
    )
    answer_past = ToolSpec(
        name="answer_past",
        title="Answer from the period with exact quotes",
        description=(
            "Answer a question from the period with exact quotes. data.text is a short "
            "plain-text answer: each quote is numbered and followed by its voice, dates, period "
            "label and Wayback Machine link, and the coverage statement comes last. data.answer "
            "is the same answer as structured data. Quotes are copied exactly from stored "
            "captures and checked before they are returned. The period section holds only P1, "
            "P2 and E; later copies of period pages (P3) are listed apart. When fewer than two "
            'pages give period evidence, the answer opens with "No period evidence found in '
            'what was searched." Give date_from, date_to or both; without them the period is '
            "everything up to the end of the current year. Repeat the numbered quotes and their "
            "links as given and add no claim of your own."
        ),
        mode_notes={
            "shared": (
                "On this shared server a quote is at most 25 words and 10 percent of its page, "
                "with one quote per page and three per voice."
            )
        },
        parameters=_object_schema(
            ["question"],
            {
                "question": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 500,
                    "description": "The question in plain words. At most 500 characters.",
                },
                "date_from": _piece(_DATE_FROM),
                "date_to": _piece(_DATE_TO),
                "limit": _limit(30, 100, "Most stored pages to quote from, 1 to 100."),
            },
        ),
        data_schema=_data_ref("AnswerPastData"),
        modes=_BOTH,
        http_methods=_READ,
        run=_run_answer_past,
        results=_count_answer,
        date_params=("date_from", "date_to"),
    )
    verify_answer = ToolSpec(
        name="verify_answer",
        title="Check an answer's quotes, dates and labels",
        description=(
            "Check an answer before relying on it. Every quote must be the exact text of the "
            "stored page it cites, not excluded, allowed in this mode, labelled and placed in "
            "the right section, within the quote limits and numbered in order. Give the answer "
            "object as answer_past returned it in data.answer. Returns report.ok and the errors "
            "by quote number; a quote that fails is dropped, never repaired. Makes no request "
            "to any archive."
        ),
        mode_notes={},
        parameters=_object_schema(
            ["answer"],
            {
                "answer": {
                    "type": "object",
                    "description": (
                        "The answer exactly as answer_past returned it in data.answer: "
                        "question, window, mode, opening, period, later_copies, notes, coverage."
                    ),
                }
            },
        ),
        data_schema=_data_ref("VerifyData"),
        modes=_BOTH,
        http_methods=("POST",),
        run=_run_verify_answer,
        results=_count_none,
    )
    coverage_tool = ToolSpec(
        name="coverage",
        title="What this install can search",
        description=(
            "Say what this install can search before asking: each search lane and fetch step "
            "with its status and the reason, the sources with their licences, the request "
            "budgets left today, the exclusion ledger's version, how many days this install "
            "keeps the questions it is asked (questions_kept_days; 0 means they are never "
            "stored) and the tools available in this mode. Makes no request to any archive."
        ),
        mode_notes={},
        parameters=_object_schema([], {}),
        data_schema=_data_ref("CoverageData"),
        modes=_BOTH,
        http_methods=_READ,
        run=_run_coverage,
        results=_count_none,
    )
    specs = (
        search_past,
        search,
        fetch,
        history,
        host_as_of,
        timeline,
        trails,
        answer_past,
        verify_answer,
        coverage_tool,
    )
    for spec in specs:
        if spec.remote != (spec.name in REMOTE_TOOLS):
            raise ValueError(f"{spec.name}: remote disagrees with REMOTE_TOOLS")
    return specs


_SPECS: tuple[ToolSpec, ...] = _build_specs()


def default_specs() -> tuple[ToolSpec, ...]:
    """The ten ToolSpecs, in ``TOOL_NAMES`` order. A new tuple of the same objects each call."""
    # tuple() of a tuple hands back the same object, so the copy is made through a list.
    return tuple(list(_SPECS))


# ------------------------------------------------------------- the registry


def _type_names(schema: Mapping[str, Any]) -> tuple[str, ...]:
    declared = schema.get("type")
    if isinstance(declared, str):
        return (declared,)
    if isinstance(declared, list | tuple):
        return tuple(str(name) for name in declared)
    return ()


def _type_words(names: Sequence[str]) -> str:
    return " or ".join(_TYPE_WORDS.get(name, name) for name in names)


def _matches_type(value: Any, name: str) -> bool:
    if name == "string":
        return isinstance(value, str)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "array":
        return isinstance(value, list | tuple)
    if name == "object":
        return isinstance(value, Mapping)
    if name == "null":
        return value is None
    return False


def _check_value(name: str, value: Any, schema: Mapping[str, Any]) -> Any:
    """``value`` checked against the schema subset the tool schemas use; ``ValueError`` with a
    fixed message that never repeats the value."""
    names = _type_names(schema)
    if not any(_matches_type(value, type_name) for type_name in names):
        raise ValueError(f"{name} must be {_type_words(names)}")
    if isinstance(value, str):
        low, high = schema.get("minLength"), schema.get("maxLength")
        # The length checks come first, so no pattern ever runs over text longer than allowed.
        if isinstance(low, int) and low >= 1 and not value.strip():
            raise ValueError(f"{name} must not be blank")
        if (isinstance(low, int) and len(value) < low) or (
            isinstance(high, int) and len(value) > high
        ):
            raise ValueError(f"{name} must be {low} to {high} characters long")
        pattern = schema.get("pattern")
        if isinstance(pattern, str):
            if high is None and len(value) > _PATTERN_ONLY_MAX:
                raise ValueError(f"{name} has the wrong form")
            if re.fullmatch(pattern, value) is None:
                raise ValueError(f"{name} has the wrong form")
        choices = schema.get("enum")
        if isinstance(choices, list | tuple) and value not in choices:
            raise ValueError(f"{name} must be one of {', '.join(str(item) for item in choices)}")
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        low, high = schema.get("minimum"), schema.get("maximum")
        if (isinstance(low, int) and value < low) or (isinstance(high, int) and value > high):
            raise ValueError(f"{name} must be from {low} to {high}")
        return value
    if isinstance(value, list | tuple):
        items = list(value)
        low, high = schema.get("minItems"), schema.get("maxItems")
        if (isinstance(low, int) and len(items) < low) or (
            isinstance(high, int) and len(items) > high
        ):
            raise ValueError(f"{name} must list {low} to {high} items")
        if schema.get("uniqueItems"):
            seen: list[Any] = []
            for item in items:
                if any(type(item) is type(other) and item == other for other in seen):
                    raise ValueError(f"{name} must not list an item twice")
                seen.append(item)
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            items = [_check_value(f"{name} item", item, item_schema) for item in items]
        return items
    # An object is checked for type only; its content is the retrieval function's business.
    return value


def _name_list(names: Sequence[str]) -> str:
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


class ToolRegistry:
    """The tools of one server, by name, with the one validator of their arguments."""

    def __init__(self, specs: Sequence[ToolSpec] | None = None) -> None:
        """``specs`` None means ``default_specs()``. Raises ``ValueError`` on two specs with one
        name, or on an item that is not a ``ToolSpec``."""
        chosen = default_specs() if specs is None else tuple(specs)
        table: dict[str, ToolSpec] = {}
        for spec in chosen:
            if not isinstance(spec, ToolSpec):
                raise ValueError("a registry holds ToolSpec objects")
            if spec.name in table:
                raise ValueError(f"two tools are named {spec.name}")
            table[spec.name] = spec
        self._specs = table

    def names(self, mode: str | None = None) -> tuple[str, ...]:
        """Tool names in registry order; with a mode, only the tools whose modes include it.

        Raises ``ValueError`` for a mode that is not "shared" or "local".
        """
        if mode is None:
            return tuple(self._specs)
        _check_mode(mode)
        return tuple(name for name, spec in self._specs.items() if mode in spec.modes)

    def spec(self, name: str) -> ToolSpec:
        """The spec of ``name``. Raises ``ValueError("unknown tool")`` for any other name."""
        found = self._specs.get(name) if isinstance(name, str) else None
        if found is None:
            raise ValueError("unknown tool")
        return found

    def validate(self, name: str, args: Mapping[str, Any] | None) -> dict[str, Any]:
        """The checked arguments of tool ``name`` with defaults filled, as a new dict holding
        every property of the schema.

        Raises ``ValueError`` with a fixed message for an unknown tool, arguments that are not
        a JSON object, an unknown parameter, a missing required one, a value of the wrong type,
        length, form, range or choice, a broken "at least one" or "one group" rule, an
        unreadable date, or a period that starts after it ends. A message names the parameter
        and never repeats a value the caller sent.
        """
        spec = self.spec(name)
        if args is None:
            args = {}
        if not isinstance(args, Mapping) or not all(isinstance(key, str) for key in args):
            raise ValueError("the arguments must be a JSON object")
        schema = spec.parameters
        properties: Mapping[str, Mapping[str, Any]] = schema["properties"]
        for key in args:
            if key not in properties:
                raise ValueError(_unknown_parameter(key))
        required = tuple(schema.get("required", ()))
        clean: dict[str, Any] = {}
        for key, prop in properties.items():
            if key not in args:
                if key in required:
                    raise ValueError(f"{key} is required")
                clean[key] = copy.deepcopy(prop["default"]) if "default" in prop else None
                continue
            value = args[key]
            if value is None and "null" in _type_names(prop):
                clean[key] = None
                continue
            clean[key] = _check_value(key, value, prop)
        if spec.at_least_one and all(clean[key] is None for key in spec.at_least_one):
            raise ValueError(f"give at least one of {_name_list(spec.at_least_one)}")
        if spec.one_group_of:
            given = [
                group for group in spec.one_group_of if all(clean[key] is not None for key in group)
            ]
            stray = len(given) == 1 and any(
                clean[key] is not None
                for group in spec.one_group_of
                if group is not given[0]
                for key in group
            )
            if len(given) != 1 or stray:
                raise ValueError("give url, or answer_id with hit_id, but not both")
        for key in spec.date_params:
            if clean[key] is not None and util.parse_date(clean[key]) is None:
                raise ValueError(f"{key} is not a readable date")
        if "date_from" in spec.date_params and "date_to" in spec.date_params:
            low, high = clean["date_from"], clean["date_to"]
            if low is not None and high is not None:
                start, end = util.parse_date(low), util.parse_date(high, end=True)
                if start is not None and end is not None and start > end:
                    raise ValueError("date_from is after date_to")
        return clean

    def from_query(self, name: str, pairs: Sequence[tuple[str, str]]) -> dict[str, Any]:
        """Query-string pairs (already decoded) turned into typed arguments, then ``validate``.

        An empty value counts as absent; an integer parameter must be written as a whole
        number of at most nine digits; an array parameter is a comma-separated list. Raises
        ``ValueError`` with a fixed message for a tool that takes POST only, a name given
        twice, an unknown name, a number or list that cannot be read, and everything
        ``validate`` refuses.
        """
        spec = self.spec(name)
        if "GET" not in spec.http_methods:
            raise ValueError("this tool takes POST with a JSON body")
        properties: Mapping[str, Mapping[str, Any]] = spec.parameters["properties"]
        seen: set[str] = set()
        for key, _ in pairs:
            if key in seen:
                if isinstance(key, str) and _SAFE_NAME_RE.fullmatch(key):
                    raise ValueError(f"parameter {key} is given more than once")
                raise ValueError("a parameter is given more than once")
            seen.add(key)
        converted: dict[str, Any] = {}
        for key, text in pairs:
            if key not in properties:
                raise ValueError(_unknown_parameter(key))
            if text == "":
                continue
            kinds = _type_names(properties[key])
            if "integer" in kinds:
                if not isinstance(text, str) or _INTEGER_TEXT_RE.fullmatch(text) is None:
                    raise ValueError(f"{key} must be a whole number")
                converted[key] = int(text)
            elif "array" in kinds:
                items = [item.strip() for item in text.split(",")]
                if any(not item for item in items):
                    raise ValueError(f"{key} has an empty item")
                converted[key] = items
            else:
                converted[key] = text
        return self.validate(name, converted)


def _unknown_parameter(key: object) -> str:
    if isinstance(key, str) and _SAFE_NAME_RE.fullmatch(key):
        return f"unknown parameter {key}"
    return "unknown parameter"


# ------------------------------------------------------------------ outcomes


@dataclass(frozen=True)
class CallOutcome:
    """What one tool call gave: the envelope, the result count of a success (else 0), and the
    Archive requests the call sent (0 when it did not run or timed out)."""

    envelope: dict[str, Any]
    results: int
    upstream_requests: int


def finish(app: App, env: dict[str, Any], mode: str, tool: str) -> dict[str, Any]:
    """The envelope as it leaves: exclusions filled in, and withheld when shared mode must not
    show it.

    When the envelope's coverage has no exclusions record, a copy gets the ledger's version
    and freshness in the form every coverage record has. In shared mode an envelope for which
    ``shared_leak`` is true is replaced by an ``internal`` error with ``LEAK_MESSAGE``. Runs
    on the worker thread. Raises what the ledger raises (a lost ledger file).
    """
    cov = env.get("coverage")
    if isinstance(cov, dict) and cov.get("exclusions") is None:
        record = Coverage()
        record.exclusions(app.exclusions.version(), app.exclusions.freshness())
        env = {**env, "coverage": {**cov, "exclusions": record.to_dict()["exclusions"]}}
    if mode == "shared" and shared_leak(env, app.sources, tool):
        log.warning("pastsearch: %s withheld by the shared-mode licence check", tool)
        return envelope.error("internal", LEAK_MESSAGE, request=env.get("request"))
    return env


def _internal(request: Mapping[str, Any] | None) -> dict[str, Any]:
    """The internal-error envelope with the fixed message and no exception text."""
    return envelope.from_exception(RuntimeError(), request=request)


def _check_deadline(deadline_s: object) -> float:
    if (
        isinstance(deadline_s, bool)
        or not isinstance(deadline_s, int | float)
        or not math.isfinite(deadline_s)
        or not 0 < deadline_s <= MAX_DEADLINE_S
    ):
        raise ValueError(f"deadline_s must be a finite number above 0, at most {MAX_DEADLINE_S:g}")
    return float(deadline_s)


def _check_whole(value: object, low: int, high: int, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{what} must be a whole number from {low} to {high}")
    return value


def _check_examples(
    examples: Sequence[Mapping[str, str | None]],
) -> tuple[Mapping[str, str | None], ...]:
    if isinstance(examples, str | bytes | Mapping) or not isinstance(examples, Sequence):
        raise ValueError("examples must be a list of query, date_from and date_to")
    if len(examples) > _MAX_EXAMPLES:
        raise ValueError(f"at most {_MAX_EXAMPLES} examples")
    checked: list[Mapping[str, str | None]] = []
    for example in examples:
        if not isinstance(example, Mapping) or set(example) != set(_EXAMPLE_KEYS):
            raise ValueError("an example is a mapping of exactly query, date_from and date_to")
        if any(value is not None and not isinstance(value, str) for value in example.values()):
            raise ValueError("an example's values must be text or None")
        checked.append(types.MappingProxyType({key: example[key] for key in _EXAMPLE_KEYS}))
    return tuple(checked)


def _check_notice(notice: object) -> str | None:
    if notice is None:
        return None
    if (
        not isinstance(notice, str)
        or not 1 <= len(notice) <= _MAX_NOTICE_CHARS
        or not notice.strip()
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in notice)
    ):
        raise ValueError(f"notice must be one line of 1 to {_MAX_NOTICE_CHARS} characters")
    return notice


class ToolRunner:
    """Runs tool calls of one ``App`` on one dedicated worker thread.

    ``app``, ``registry`` and ``retrieval`` are the runner's own; nothing else may call the
    retrieval functions of this ``App`` while the runner is open. One call runs at a time
    and the rest queue, so the event loop never waits on the store or the network.
    """

    app: App
    registry: ToolRegistry
    retrieval: Retrieval

    def __init__(
        self,
        app: App,
        registry: ToolRegistry,
        retrieval: Retrieval | None = None,
        *,
        max_queue: int = 32,
        caller_concurrency: int = 4,
        caller_upstream_per_day: int = 100,
        notice: str | None = None,
        examples: Sequence[Mapping[str, str | None]] = (),
    ) -> None:
        """``retrieval`` None means ``BUILD2``, the real functions.

        ``max_queue`` is the most calls queued or running; ``caller_concurrency`` the most
        calls one caller may have queued or running; ``caller_upstream_per_day`` the most
        Archive requests one caller may cause in a UTC day through the remote tools (0 turns
        that limit off). ``notice`` and ``examples`` are shown by the coverage tool.

        Raises ``ValueError`` for ``max_queue`` or ``caller_concurrency`` outside
        1..``MAX_QUEUE``, ``caller_upstream_per_day`` outside 0..1000000, a bool for any of
        the three, a notice that is not one line of 1 to 300 characters, more than 6
        examples, or an example that is not a mapping of exactly query, date_from and date_to
        to text or None. Creates the worker thread pool (one thread) and the answerer pool
        (``ANSWERER_THREADS`` threads); neither starts a thread before its first use.
        """
        if not isinstance(registry, ToolRegistry):
            raise ValueError("registry must be a ToolRegistry")
        if retrieval is not None and not isinstance(retrieval, Retrieval):
            raise ValueError("retrieval must be a Retrieval or None")
        self._max_queue = _check_whole(max_queue, 1, MAX_QUEUE, "max_queue")
        self._caller_concurrency = _check_whole(
            caller_concurrency, 1, MAX_QUEUE, "caller_concurrency"
        )
        self._caller_upstream_per_day = _check_whole(
            caller_upstream_per_day, 0, _MAX_UPSTREAM_PER_DAY, "caller_upstream_per_day"
        )
        self._notice = _check_notice(notice)
        self._examples = _check_examples(examples)
        self.app = app
        self.registry = registry
        self.retrieval = retrieval if retrieval is not None else BUILD2
        self._lock = threading.Lock()
        self._closed = False
        self._pending = 0
        self._answering = 0
        self._inflight: dict[str, int] = {}
        self._upstream: dict[str, int] = {}
        self._upstream_day = ""
        self._worker_ident: int | None = None
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="pastsearch-tool", initializer=self._note_worker
        )
        self._answer_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=ANSWERER_THREADS, thread_name_prefix="pastsearch-answer"
        )

    # ------------------------------------------------------------- state

    def _note_worker(self) -> None:
        self._worker_ident = threading.get_ident()

    def _on_worker(self) -> bool:
        return self._worker_ident is not None and threading.get_ident() == self._worker_ident

    @property
    def closed(self) -> bool:
        """True once ``close`` has been called."""
        with self._lock:
            return self._closed

    @property
    def pending(self) -> int:
        """Calls queued or running."""
        with self._lock:
            return self._pending

    def _wall_now(self) -> float:
        return float(getattr(self.app, "wall_clock", time.time)())

    def _roll_day(self, now: float) -> None:
        """Empty the daily counts when the UTC day changed. Called under the lock."""
        day = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d")
        if day != self._upstream_day:
            self._upstream.clear()
            self._upstream_day = day

    def _upstream_today(self, caller_key: str) -> int:
        """The Archive requests ``caller_key`` caused today. Called under the lock."""
        if caller_key in self._upstream:
            return self._upstream[caller_key]
        if len(self._upstream) >= MAX_TRACKED_CALLERS:
            return self._upstream.get(_OTHER_CALLERS, 0)
        return 0

    def _count_upstream(self, caller_key: str | None, used: int) -> None:
        """Add ``used`` Archive requests to the caller's count of today."""
        if caller_key is None or used <= 0:
            return
        with self._lock:
            self._roll_day(self._wall_now())
            key = caller_key
            if key not in self._upstream and len(self._upstream) >= MAX_TRACKED_CALLERS:
                key = _OTHER_CALLERS
            self._upstream[key] = self._upstream.get(key, 0) + used

    def _released(self, caller_key: str | None) -> Callable[[Any], None]:
        """The done-callback that gives one queue slot (and one of the caller's) back."""

        def release(_future: Any) -> None:
            with self._lock:
                self._pending = max(0, self._pending - 1)
                if caller_key is not None:
                    left = self._inflight.get(caller_key, 0) - 1
                    if left > 0:
                        self._inflight[caller_key] = left
                    else:
                        self._inflight.pop(caller_key, None)

        return release

    # ------------------------------------------------------------- calls

    def _submit(
        self,
        name: str,
        args: Mapping[str, Any] | None,
        mode: str,
        deadline_s: float,
        tags: Mapping[str, str] | None,
        caller_key: str | None,
        budget_cap: int | None,
    ) -> tuple[CallOutcome | None, concurrent.futures.Future[CallOutcome] | None, dict[str, Any]]:
        """Steps 1 to 9 of a call: a refusal, or the future of the queued call; and the echo."""
        _check_mode(mode)
        _check_deadline(deadline_s)
        if caller_key is not None and (
            not isinstance(caller_key, str) or not 1 <= len(caller_key) <= _MAX_CALLER_KEY_CHARS
        ):
            raise ValueError(
                f"caller_key must be None or 1 to {_MAX_CALLER_KEY_CHARS} characters of text"
            )
        if budget_cap is not None and (
            isinstance(budget_cap, bool) or not isinstance(budget_cap, int) or budget_cap < 1
        ):
            raise ValueError("budget_cap must be None or a whole number of at least 1")
        known = isinstance(name, str) and len(name) <= _MAX_NAME_CHARS
        request: dict[str, Any] = {"tool": name if known else None, "mode": mode}

        def refuse(env: dict[str, Any]) -> tuple[CallOutcome, None, dict[str, Any]]:
            return CallOutcome(env, 0, 0), None, request

        if self.closed:
            return refuse(envelope.error("internal", SHUTDOWN_MESSAGE, request=request))
        try:
            spec = self.registry.spec(name)
        except ValueError:
            return refuse(envelope.error("bad_request", "unknown tool", request=request))
        if mode not in spec.modes:
            only = " and ".join(sorted(spec.modes))
            return refuse(
                envelope.error(
                    "forbidden_mode", f"{spec.name} runs in {only} mode only", request=request
                )
            )
        try:
            clean = self.registry.validate(name, args)
        except ValueError as exc:
            return refuse(envelope.from_exception(exc, request=request))
        for parameter in spec.url_params:
            value = clean.get(parameter)
            if value is None:
                continue
            if unsafe_address(value):
                return refuse(envelope.error("bad_request", UNSAFE_MESSAGE, request=request))
            if mode == "shared" and is_private_address(value):
                return refuse(envelope.error("forbidden_mode", PRIVATE_MESSAGE, request=request))
        kept: dict[str, str] = {}
        if isinstance(tags, Mapping):
            for key in TAG_KEYS:
                value = tags.get(key)
                if isinstance(value, str) and _TAG_VALUE_RE.fullmatch(value):
                    kept[key] = value

        with self._lock:
            if self._closed:
                refusal: dict[str, Any] | None = envelope.error(
                    "internal", SHUTDOWN_MESSAGE, request=request
                )
            elif self._pending >= self._max_queue:
                refusal = envelope.error(
                    "rate_limited", BUSY_MESSAGE, retry_after_s=1, request=request
                )
            elif (
                caller_key is not None
                and self._inflight.get(caller_key, 0) >= self._caller_concurrency
            ):
                refusal = envelope.error(
                    "rate_limited", CALLER_BUSY_MESSAGE, retry_after_s=1, request=request
                )
            else:
                refusal = None
                if caller_key is not None and spec.remote and self._caller_upstream_per_day > 0:
                    now = self._wall_now()
                    self._roll_day(now)
                    if self._upstream_today(caller_key) >= self._caller_upstream_per_day:
                        midnight = (math.floor(now / _DAY_SECONDS) + 1) * _DAY_SECONDS
                        refusal = envelope.error(
                            "rate_limited",
                            CALLER_UPSTREAM_MESSAGE,
                            retry_after_s=max(1, math.ceil(midnight - now)),
                            request=request,
                        )
            if refusal is not None:
                return refuse(refusal)
            self._pending += 1
            if caller_key is not None:
                self._inflight[caller_key] = self._inflight.get(caller_key, 0) + 1
            # A new, empty context: the call inherits no budget and nothing of the request's
            # task, and its tags and budget cannot reach the next call on the same thread.
            context = contextvars.Context()
            try:
                future = self._executor.submit(
                    context.run, self._execute, spec, clean, mode, kept, caller_key, budget_cap
                )
            except RuntimeError:  # the pool was shut down between the check and the submit
                future = None
        release = self._released(caller_key)
        if future is None:
            release(None)
            return refuse(envelope.error("internal", SHUTDOWN_MESSAGE, request=request))
        # Outside the lock: the callback takes it, and runs at once for a finished future.
        future.add_done_callback(release)
        return None, future, request

    def _execute(
        self,
        spec: ToolSpec,
        clean: dict[str, Any],
        mode: str,
        tags: Mapping[str, str],
        caller_key: str | None,
        budget_cap: int | None,
    ) -> CallOutcome:
        """One call, on the worker thread, inside the call's own context and budget."""
        request = {"tool": spec.name, "mode": mode}
        used = 0
        try:
            CALL_TAGS.set(types.MappingProxyType(dict(tags)))
            context = ToolContext(
                self.app, self.retrieval, mode, self.registry, self._notice, self._examples
            )
            per_answer = self.app.cfg.per_answer_cap
            cap = per_answer if budget_cap is None else min(budget_cap, per_answer)
            try:
                with self.retrieval.ensure_budget(cap) as budget:
                    before = budget.used
                    try:
                        env = spec.run(context, clean)
                    finally:
                        used = max(0, budget.used - before)
            except Exception as exc:
                log.warning("pastsearch: tool %s failed with %s", spec.name, type(exc).__name__)
                env = envelope.from_exception(exc, request=request)
        finally:
            # Counted here and not on the event loop, so a call whose caller stopped waiting
            # still counts against that caller.
            self._count_upstream(caller_key, used)
        try:
            env = finish(self.app, env, mode, spec.name)
            results = spec.results(env) if env["ok"] else 0
            if isinstance(results, bool) or not isinstance(results, int) or results < 0:
                results = 0
            return CallOutcome(env, results, used)
        except Exception as exc:
            log.warning(
                "pastsearch: tool %s could not be finished (%s)", spec.name, type(exc).__name__
            )
            return CallOutcome(_internal(request), 0, used)

    @staticmethod
    def _timed_out(deadline_s: float, request: Mapping[str, Any] | None) -> CallOutcome:
        env = envelope.error(
            "timeout", f"the request did not finish within {deadline_s:g} s", request=request
        )
        return CallOutcome(env, 0, 0)

    @staticmethod
    def _shut_down(request: Mapping[str, Any] | None) -> CallOutcome:
        return CallOutcome(envelope.error("internal", SHUTDOWN_MESSAGE, request=request), 0, 0)

    async def call(
        self,
        name: str,
        args: Mapping[str, Any] | None,
        *,
        mode: str,
        deadline_s: float,
        tags: Mapping[str, str] | None = None,
        caller_key: str | None = None,
        budget_cap: int | None = None,
    ) -> CallOutcome:
        """Run one tool on the worker thread. Never raises for the tool's outcome.

        ``mode`` is the request's mode. ``caller_key`` identifies the caller for the two
        per-caller limits: None means the operator, or a caller inside the process such as a
        test, and lifts both; nothing else does. ``budget_cap`` None means
        ``app.cfg.per_answer_cap``; a number is the most Archive requests this call may make
        and is used as ``min(budget_cap, app.cfg.per_answer_cap)``. ``tags`` reach the
        retrieval functions through ``current_tags()``; unknown keys are dropped.

        A refusal (runner closed, unknown tool, mode, arguments, an unsafe or private
        address, queue full, a per-caller limit) comes back as an error envelope without the
        ``App`` being touched; a call not finished within ``deadline_s`` gives ``timeout``,
        and its later result is dropped.

        Raises ``ValueError`` only for a mode other than "shared" or "local", a ``deadline_s``
        that is not finite in (0, ``MAX_DEADLINE_S``], a ``caller_key`` that is not None or 1
        to 80 characters of text, or a ``budget_cap`` that is not None or a whole number of
        at least 1 (a bool is refused).
        """
        refusal, future, request = self._submit(
            name, args, mode, deadline_s, tags, caller_key, budget_cap
        )
        if future is None:
            assert refusal is not None
            return refusal
        try:
            return await asyncio.wait_for(asyncio.wrap_future(future), timeout=deadline_s)
        except TimeoutError:
            future.cancel()
            return self._timed_out(deadline_s, request)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if future.cancelled() and (task is None or not task.cancelling()):
                # The runner closed while the call was queued; nobody cancelled the caller.
                return self._shut_down(request)
            future.cancel()
            raise

    def call_blocking(
        self,
        name: str,
        args: Mapping[str, Any] | None,
        *,
        mode: str,
        deadline_s: float,
        tags: Mapping[str, str] | None = None,
        caller_key: str | None = None,
        budget_cap: int | None = None,
    ) -> CallOutcome:
        """The same as ``call``, from a thread that is neither the worker nor running an event
        loop (the answerers).

        Raises ``RuntimeError`` when called on the worker thread (it would wait for itself) or
        under a running loop (it would block it), and ``ValueError`` as ``call`` does.
        """
        if self._on_worker():
            raise RuntimeError("call_blocking must not be called on the worker thread")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError("call_blocking must not be called under a running event loop")
        refusal, future, request = self._submit(
            name, args, mode, deadline_s, tags, caller_key, budget_cap
        )
        if future is None:
            assert refusal is not None
            return refusal
        try:
            return future.result(timeout=deadline_s)
        except concurrent.futures.TimeoutError:
            future.cancel()
            return self._timed_out(deadline_s, request)
        except concurrent.futures.CancelledError:
            return self._shut_down(request)

    async def call_app(
        self, fn: Callable[[App], dict[str, Any]], *, deadline_s: float
    ) -> dict[str, Any]:
        """Run ``fn(app)`` on the worker thread and return the envelope it builds.

        No budget is opened, and ``fn`` must make no request. An exception from ``fn`` gives
        ``envelope.from_exception(exc)``; a closed runner gives ``internal``, a full queue
        ``rate_limited`` and a missed deadline ``timeout``. Raises ``ValueError`` for a bad
        ``deadline_s``.
        """
        _check_deadline(deadline_s)

        def work() -> dict[str, Any]:
            try:
                return fn(self.app)
            except Exception as exc:
                log.warning("pastsearch: an app read failed with %s", type(exc).__name__)
                return envelope.from_exception(exc)

        with self._lock:
            if self._closed:
                return envelope.error("internal", SHUTDOWN_MESSAGE)
            if self._pending >= self._max_queue:
                return envelope.error("rate_limited", BUSY_MESSAGE, retry_after_s=1)
            self._pending += 1
            try:
                future = self._executor.submit(contextvars.Context().run, work)
            except RuntimeError:
                future = None
        release = self._released(None)
        if future is None:
            release(None)
            return envelope.error("internal", SHUTDOWN_MESSAGE)
        future.add_done_callback(release)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(future), timeout=deadline_s)
        except TimeoutError:
            future.cancel()
            return self._timed_out(deadline_s, None).envelope
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if future.cancelled() and (task is None or not task.cancelling()):
                return envelope.error("internal", SHUTDOWN_MESSAGE)
            future.cancel()
            raise

    async def run_answerer[T](self, fn: Callable[[], T], *, deadline_s: float) -> T:
        """Run ``fn()`` on one of the ``ANSWERER_THREADS`` answerer threads, in a new empty
        context, and return its result.

        Nothing is queued: raises ``RunnerBusy`` when that many answerers are running, or when
        the runner is closed. An answerer counts as running until ``fn`` really returns, also
        after its caller stopped waiting. Raises ``TimeoutError`` when ``fn`` has not returned
        within ``deadline_s`` (the thread is left to finish and its result is dropped). An
        exception from ``fn`` propagates. Raises ``ValueError`` for a bad ``deadline_s``.
        ``fn`` must not touch the App except through ``call_blocking``.
        """
        _check_deadline(deadline_s)
        with self._lock:
            if self._closed or self._answering >= ANSWERER_THREADS:
                raise RunnerBusy()
            self._answering += 1
            try:
                future = self._answer_pool.submit(contextvars.Context().run, fn)
            except RuntimeError:
                self._answering -= 1
                raise RunnerBusy() from None

        def release(_future: Any) -> None:
            with self._lock:
                self._answering = max(0, self._answering - 1)

        future.add_done_callback(release)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(future), timeout=deadline_s)
        except TimeoutError:
            future.cancel()
            raise
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if future.cancelled() and (task is None or not task.cancelling()):
                # The runner closed before the answerer started.
                raise RunnerBusy() from None
            raise

    def close(self, *, close_app: bool = False) -> None:
        """Stop the runner. Safe to call more than once.

        Marks the runner closed, shuts the answerer pool down without waiting, cancels the
        queued calls and waits for the running one, then closes the ``App`` when ``close_app``
        is True, so the store is never closed under a running call. Raises ``RuntimeError``
        when called on the worker thread, which would wait for itself.
        """
        if self._on_worker():
            raise RuntimeError("close must not be called on the worker thread")
        with self._lock:
            self._closed = True
        self._answer_pool.shutdown(wait=False, cancel_futures=True)
        self._executor.shutdown(wait=True, cancel_futures=True)
        if close_app:
            self.app.close()
