"""The OpenAI-compatible endpoint: ``GET /v1/models`` and ``POST /v1/chat/completions``.

A program or a local model front end that speaks the OpenAI chat API can call
pastsearch here. The model ``pastsearch-extractive`` answers the last user
message with the ``answer_past`` tool of the registry: numbered quotes copied
exactly from stored captures, each with its dates, period label and Wayback
Machine link, and the coverage statement last. No language model is involved.

The period of the answer comes from the optional extension field
``"pastsearch": {"date_from": ..., "date_to": ..., "limit": ...}`` of the
request body. Without it, ``answer_past``'s own default applies: everything up
to the end of the current UTC year, with a warning in the envelope. The
question text is never parsed for dates.

Other models register on a ``ModelRegistry`` without any change to this file
(the later ``pastsearch-librarian`` of ``pastsearch/ai``). Each model is an
``Answerer``: a synchronous function that gets the parsed request and a
``ToolCaller`` and returns a ``ChatAnswer``. Answerers run on the runner's
answerer threads (``ToolRunner.run_answerer``), never on the event loop and
never on the worker thread; every tool call they make goes through
``BlockingToolCaller``, which keeps one chat answer to one deadline, one
per-answer cap of Archive requests and ``MAX_TOOL_CALLS_PER_ANSWER`` calls.

Errors are answered in the OpenAI error shape, with the envelope behind them
under ``x_pastsearch``, the HTTP status of ``envelope.http_status`` and
``Retry-After`` when the envelope sets it. Errors are never streamed. No
question text, token or address is ever logged; a log line names an
exception's type only.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

from pastsearch import envelope
from pastsearch.httpsec import (
    Caller,
    Gate,
    GateRefusal,
    ServerSettings,
    json_response,
    read_json_body,
    scope_tags,
)
from pastsearch.tools import BUSY_MESSAGE, RunnerBusy, ToolRunner

__all__ = [
    "ACCEPTED_IGNORED",
    "ANSWER_BUDGET_MESSAGE",
    "ANSWERER_FAILED_MESSAGE",
    "ANSWER_CALLS_MESSAGE",
    "CHUNK_CHARS",
    "EXTENSION_FIELDS",
    "EXTENSION_KEY",
    "EXTRACTIVE_MODEL_ID",
    "LIBRARIAN_MODEL_ID",
    "MAX_MESSAGES",
    "MAX_TOOL_CALLS_PER_ANSWER",
    "ROLES",
    "Answerer",
    "BlockingToolCaller",
    "ChatAnswer",
    "ChatMessage",
    "ChatModel",
    "ChatRequest",
    "ModelRegistry",
    "ToolCaller",
    "chunks",
    "completion",
    "default_models",
    "extractive_answerer",
    "openai_error",
    "parse_chat_request",
    "routes",
    "split_content",
]

log = logging.getLogger("pastsearch.openai_compat")

EXTRACTIVE_MODEL_ID = "pastsearch-extractive"
LIBRARIAN_MODEL_ID = "pastsearch-librarian"  # registered later by pastsearch/ai (not built here)
EXTENSION_KEY = "pastsearch"
EXTENSION_FIELDS: tuple[str, ...] = ("date_from", "date_to", "limit")
ROLES: tuple[str, ...] = ("system", "developer", "user", "assistant", "tool")
MAX_MESSAGES = 200
CHUNK_CHARS = 400
ACCEPTED_IGNORED: frozenset[str] = frozenset(
    {
        "temperature",
        "top_p",
        "max_tokens",
        "max_completion_tokens",
        "presence_penalty",
        "frequency_penalty",
        "logit_bias",
        "logprobs",
        "top_logprobs",
        "seed",
        "stop",
        "user",
        "n",
        "response_format",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "functions",
        "function_call",
        "metadata",
        "store",
        "service_tier",
        "reasoning_effort",
        "modalities",
        "prediction",
        "audio",
        "web_search_options",
    }
)
MAX_TOOL_CALLS_PER_ANSWER = 12
ANSWER_CALLS_MESSAGE = "this answer has made all the tool calls one answer may make"
ANSWER_BUDGET_MESSAGE = "this answer has used its requests to the archives"

CHAT_ROUTE = "/v1/chat/completions"
MODELS_ROUTE = "/v1/models"
NOT_SERVED_MESSAGE = "that model is not served here in this mode"
QUERY_MESSAGE = "this route takes no query parameters"
ANSWERER_FAILED_MESSAGE = "the model could not answer this request"

# The modes of config.MODES. openai_compat.py may not import config (contract section 2), so the
# two names are written here; ModelRegistry refuses any other.
_MODES: tuple[str, ...] = ("shared", "local")
_MODEL_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_SAFE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,39}")
_KNOWN_FIELDS: frozenset[str] = frozenset(
    {"model", "messages", "stream", "stream_options", EXTENSION_KEY}
)
_MAX_COUNT = 2**31  # keys.MAX_COUNT: the largest count KeyStore.meter takes


# ------------------------------------------------------------------- shapes


@dataclass(frozen=True)
class ChatMessage:
    """One message of a chat request: its role (one of ``ROLES``) and its text."""

    role: str
    text: str


@dataclass(frozen=True)
class ChatRequest:
    """A chat request as ``parse_chat_request`` understood it.

    ``question`` is the last message's text, stripped; that message's role is
    "user". ``window_args`` holds the extension fields present (keys from
    ``EXTENSION_FIELDS``), unchecked: ``answer_past`` checks them. ``mode`` is
    the request's mode from the gate.
    """

    model: str
    messages: tuple[ChatMessage, ...]
    question: str
    window_args: dict[str, Any]
    stream: bool
    include_usage: bool
    mode: str


@dataclass(frozen=True)
class ChatAnswer:
    """What an answerer returns: the assistant message and the envelope behind it.

    ``content`` is "" when ``envelope`` is an error. ``tokens_in`` and
    ``tokens_out`` are the model tokens a language model used (0 for the
    extractive model). Raises ``ValueError`` when ``content`` is not text,
    ``envelope`` is not a mapping with a boolean ``ok``, or a token count is
    not a whole number from 0 to 2**31 (a bool is refused).
    """

    content: str
    envelope: dict[str, Any]
    tokens_in: int = 0
    tokens_out: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.content, str):
            raise ValueError("ChatAnswer.content must be text")
        if not isinstance(self.envelope, Mapping) or not isinstance(self.envelope.get("ok"), bool):
            raise ValueError("ChatAnswer.envelope must be an envelope")
        for name in ("tokens_in", "tokens_out"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not 0 <= value <= _MAX_COUNT
            ):
                raise ValueError(f"ChatAnswer.{name} must be a whole number from 0 to {_MAX_COUNT}")


class ToolCaller(Protocol):
    """What an answerer calls tools through."""

    def call(self, name: str, args: Mapping[str, Any]) -> dict[str, Any]:
        """One tool of the registry, in the request's mode, under the request's deadline.

        Returns the tool's envelope; never raises for the tool's outcome.
        """
        ...


Answerer = Callable[[ChatRequest, ToolCaller], ChatAnswer]


@dataclass(frozen=True)
class ChatModel:
    """One model of the endpoint.

    ``model_id`` matches ``^[a-z0-9][a-z0-9._-]{0,63}$``; ``modes`` is a
    non-empty subset of the modes "shared" and "local"; ``answer`` is a
    synchronous ``Answerer`` that runs on an answerer thread
    (``ToolRunner.run_answerer``) and must reach the App only through the
    ``ToolCaller`` it is given. ``ModelRegistry.register`` checks the fields.
    """

    model_id: str
    modes: frozenset[str]
    answer: Answerer
    owned_by: str = "pastsearch"


class ModelRegistry:
    """The models the endpoint serves, in registration order. Thread-safe.

    The assembly registers models before the server starts; ``pastsearch/ai``
    registers ``LIBRARIAN_MODEL_ID`` here later without changing this file.
    """

    def __init__(self) -> None:
        self._models: dict[str, ChatModel] = {}
        self._lock = threading.Lock()

    def register(self, model: ChatModel) -> None:
        """Add ``model``.

        Raises ``ValueError`` for anything that is not a ``ChatModel``, an id
        that does not match ``^[a-z0-9][a-z0-9._-]{0,63}$``, modes that are
        not a non-empty set of "shared" and "local", an ``answer`` that is not
        callable, an ``owned_by`` that is not 1 to 64 characters of one line,
        or an id already registered. Never replaces a registered model.
        """
        if not isinstance(model, ChatModel):
            raise ValueError("register takes a ChatModel")
        if not isinstance(model.model_id, str) or _MODEL_ID.fullmatch(model.model_id) is None:
            raise ValueError("a model id is 1 to 64 characters: a-z, 0-9, dot, dash, underscore")
        modes = model.modes
        if (
            not isinstance(modes, frozenset | set)
            or not modes
            or not all(isinstance(m, str) and m in _MODES for m in modes)
        ):
            raise ValueError("a model's modes must be a non-empty set of shared and local")
        if not callable(model.answer):
            raise ValueError("a model's answer must be callable")
        owner = model.owned_by
        if not isinstance(owner, str) or not 1 <= len(owner) <= 64 or not owner.isprintable():
            raise ValueError("owned_by must be 1 to 64 printable characters")
        with self._lock:
            if model.model_id in self._models:
                raise ValueError("a model with that id is already registered")
            self._models[model.model_id] = model

    def get(self, model_id: str, mode: str) -> ChatModel | None:
        """The model ``model_id`` when it is served in ``mode``; None when unknown or not served.

        Raises ``ValueError`` for a mode other than "shared" or "local".
        """
        _check_mode(mode)
        with self._lock:
            model = self._models.get(model_id) if isinstance(model_id, str) else None
        if model is None or mode not in model.modes:
            return None
        return model

    def ids(self, mode: str) -> list[str]:
        """The ids served in ``mode``, in registration order.

        Raises ``ValueError`` for a mode other than "shared" or "local".
        """
        _check_mode(mode)
        with self._lock:
            return [mid for mid, model in self._models.items() if mode in model.modes]


def _check_mode(mode: object) -> str:
    if not isinstance(mode, str) or mode not in _MODES:
        raise ValueError("mode must be shared or local")
    return mode


# -------------------------------------------------------------- answerers


def extractive_answerer(request: ChatRequest, tools: ToolCaller) -> ChatAnswer:
    """The answerer of ``pastsearch-extractive``: the ``answer_past`` tool, nothing else.

    Calls ``tools.call("answer_past", {"question": request.question,
    **request.window_args})`` and returns ``ChatAnswer(data.text, env)`` for a
    success envelope and ``ChatAnswer("", env)`` for an error envelope. No
    language model is involved, nothing is rewritten, and the question text is
    never parsed for dates. Never raises for the tool's outcome.
    """
    env = tools.call("answer_past", {"question": request.question, **request.window_args})
    if env.get("ok"):
        data = env.get("data")
        text = data.get("text") if isinstance(data, Mapping) else None
        return ChatAnswer(text if isinstance(text, str) else "", env)
    return ChatAnswer("", env)


def default_models(settings: ServerSettings) -> ModelRegistry:
    """The registry the server starts with.

    It holds ``ChatModel(EXTRACTIVE_MODEL_ID,
    frozenset(settings.openai_extractive_modes), extractive_answerer)`` when
    that tuple is non-empty, and is empty otherwise (the endpoint then lists
    no model and answers every chat request with 404).
    """
    models = ModelRegistry()
    if settings.openai_extractive_modes:
        models.register(
            ChatModel(
                EXTRACTIVE_MODEL_ID,
                frozenset(settings.openai_extractive_modes),
                extractive_answerer,
            )
        )
    return models


class BlockingToolCaller:
    """The ``ToolCaller`` handed to answerers: ``runner.call_blocking`` for one chat answer.

    Every call runs in the request's mode, with the request's tags and caller
    key. One chat request is one answer, so its calls share three limits:

    - time: every call gets what is left of ``deadline_s``, measured by
      ``clock`` from the moment this object was made; with nothing left,
      ``call`` returns the timeout envelope of the runner without calling;
    - Archive requests: a remote tool (``spec.remote``) is called with
      ``budget_cap = per_answer_cap - upstream_requests``; when that is 0 or
      less, ``call`` returns ``envelope.error("cap_exceeded",
      ANSWER_BUDGET_MESSAGE)`` without calling. So one chat answer makes at
      most ``per_answer_cap`` Archive requests however many tools it calls;
    - calls: after ``MAX_TOOL_CALLS_PER_ANSWER`` calls, ``call`` returns
      ``envelope.error("cap_exceeded", ANSWER_CALLS_MESSAGE)`` without calling.

    ``results``, ``upstream_requests`` and ``calls`` are the sums over the
    calls that reached the runner, for metering. A lock makes them safe for
    the one answerer thread that calls and the event loop that reads them
    afterwards. An unknown tool name is passed to the runner, which answers
    ``bad_request``. ``ValueError`` from the constructor for a mode other than
    "shared" or "local" or a ``deadline_s`` that is not a finite number above
    0. Must not be used on the worker thread or under a running event loop
    (``call_blocking`` raises ``RuntimeError`` there).
    """

    def __init__(
        self,
        runner: ToolRunner,
        mode: str,
        deadline_s: float,
        tags: Mapping[str, str],
        *,
        caller_key: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        _check_mode(mode)
        if (
            isinstance(deadline_s, bool)
            or not isinstance(deadline_s, int | float)
            or not 0 < float(deadline_s) < float("inf")
        ):
            raise ValueError("deadline_s must be a finite number of seconds above 0")
        self._runner = runner
        self._mode = mode
        self._deadline_s = float(deadline_s)
        self._tags = dict(tags or {})
        self._caller_key = caller_key
        self._clock = clock
        self._start = clock()
        self._lock = threading.Lock()
        self.results = 0
        self.upstream_requests = 0
        self.calls = 0

    def _remote(self, name: str) -> bool:
        try:
            return bool(self._runner.registry.spec(name).remote)
        except ValueError:
            return False  # an unknown tool: the runner answers bad_request

    def call(self, name: str, args: Mapping[str, Any]) -> dict[str, Any]:
        """Run tool ``name`` with ``args`` for this answer and return its envelope.

        Never raises for the tool's outcome: a refusal by one of the three
        limits above, or by the runner, is an error envelope.
        """
        request = {"tool": name if isinstance(name, str) and len(name) <= 40 else None}
        request["mode"] = self._mode
        left_s = self._deadline_s - (self._clock() - self._start)
        if left_s <= 0:
            return envelope.error(
                "timeout",
                f"the request did not finish within {self._deadline_s:g} s",
                request=request,
            )
        remote = self._remote(name)
        with self._lock:
            if self.calls >= MAX_TOOL_CALLS_PER_ANSWER:
                return envelope.error("cap_exceeded", ANSWER_CALLS_MESSAGE)
            budget_cap: int | None = None
            if remote:
                # Reading the cap is a plain read of the configuration, not a use of the App.
                budget_cap = int(self._runner.app.cfg.per_answer_cap) - self.upstream_requests
                if budget_cap <= 0:
                    return envelope.error("cap_exceeded", ANSWER_BUDGET_MESSAGE)
            self.calls += 1
        outcome = self._runner.call_blocking(
            name,
            args,
            mode=self._mode,
            deadline_s=left_s,
            tags=self._tags,
            caller_key=self._caller_key,
            budget_cap=budget_cap,
        )
        with self._lock:
            self.results += outcome.results
            self.upstream_requests += outcome.upstream_requests
        return outcome.envelope


# ---------------------------------------------------------------- requests


def _field_name(key: object, prefix: str = "") -> str:
    if isinstance(key, str) and _SAFE_NAME.fullmatch(key):
        return f"unknown field {prefix}{key}"
    return "unknown field"


def _message_text(content: object) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts: list[str] = []
        for part in content:
            if (
                not isinstance(part, dict)
                or part.get("type") != "text"
                or not isinstance(part.get("text"), str)
            ):
                raise ValueError("only text content is supported")
            texts.append(part["text"])
        return "\n".join(texts)
    raise ValueError("only text content is supported")


def parse_chat_request(body: Any, mode: str) -> ChatRequest:
    """Read a chat request body (parsed JSON) for a request in ``mode``.

    The checks run in this order; the first failure raises ``ValueError``
    with its fixed message, which never repeats a value the caller sent:
    a body that is not an object; a field outside ``model``, ``messages``,
    ``stream``, ``stream_options``, ``EXTENSION_KEY`` and ``ACCEPTED_IGNORED``
    (the accepted-and-ignored fields are read only for ``n``, which must be 1
    or null, and ``response_format``, which must be null or {"type": "text"});
    ``model``; ``messages`` (1 to ``MAX_MESSAGES`` objects, each role in
    ``ROLES``, text content only); the last message (from the user, not
    blank); ``stream`` and ``stream_options``; the extension object. The
    question's length and the extension values are checked by ``answer_past``.
    Also ``ValueError`` for a mode other than "shared" or "local".
    """
    _check_mode(mode)
    if not isinstance(body, dict):
        raise ValueError("the request body must be a JSON object")
    for key in body:
        if key not in _KNOWN_FIELDS and key not in ACCEPTED_IGNORED:
            raise ValueError(_field_name(key))
    n = body.get("n")
    if n is not None and (isinstance(n, bool) or not isinstance(n, int) or n != 1):
        raise ValueError("only n = 1 is supported")
    response_format = body.get("response_format")
    if response_format is not None and response_format != {"type": "text"}:
        raise ValueError("only text responses are supported")
    model = body.get("model")
    if not isinstance(model, str) or not model:
        raise ValueError("model is required")
    raw_messages = body.get("messages")
    if (
        not isinstance(raw_messages, list)
        or not 1 <= len(raw_messages) <= MAX_MESSAGES
        or not all(isinstance(m, dict) for m in raw_messages)
    ):
        raise ValueError(f"messages must be a list of 1 to {MAX_MESSAGES} messages")
    messages: list[ChatMessage] = []
    for raw in raw_messages:
        role = raw.get("role")
        if not isinstance(role, str) or role not in ROLES:
            raise ValueError("a message has an unknown role")
        messages.append(ChatMessage(role, _message_text(raw.get("content"))))
    last = messages[-1]
    if last.role != "user":
        raise ValueError("the last message must come from the user")
    question = last.text.strip()
    if not question:
        raise ValueError("the last user message is empty")
    stream = body.get("stream")
    if stream is None:
        stream = False
    if not isinstance(stream, bool):
        raise ValueError("stream must be true or false")
    include_usage = False
    options = body.get("stream_options")
    if options is not None:
        if (
            not isinstance(options, dict)
            or set(options) != {"include_usage"}
            or not isinstance(options["include_usage"], bool)
        ):
            raise ValueError('stream_options must be {"include_usage": true or false}')
        include_usage = options["include_usage"]
    extension = body.get(EXTENSION_KEY)
    window_args: dict[str, Any] = {}
    if extension is not None:
        if not isinstance(extension, dict):
            raise ValueError(f"{EXTENSION_KEY} must be an object")
        for key, value in extension.items():
            if key not in EXTENSION_FIELDS:
                raise ValueError(_field_name(key, f"{EXTENSION_KEY}."))
            window_args[key] = value
    return ChatRequest(
        model=model,
        messages=tuple(messages),
        question=question,
        window_args=window_args,
        stream=stream,
        include_usage=include_usage,
        mode=mode,
    )


# --------------------------------------------------------------- responses


def _dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def split_content(content: str) -> list[str]:
    """``content`` cut into pieces whose concatenation is exactly ``content``.

    Lines (``str.splitlines(keepends=True)``) are packed into pieces of at
    most ``CHUNK_CHARS`` characters; a longer line is cut every
    ``CHUNK_CHARS`` characters. An empty text gives no piece. ``ValueError``
    when ``content`` is not text.
    """
    if not isinstance(content, str):
        raise ValueError("content must be text")
    pieces: list[str] = []
    current = ""
    for line in content.splitlines(keepends=True):
        while len(line) > CHUNK_CHARS:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(line[:CHUNK_CHARS])
            line = line[CHUNK_CHARS:]
        if current and len(current) + len(line) > CHUNK_CHARS:
            pieces.append(current)
            current = ""
        current += line
    if current:
        pieces.append(current)
    return pieces


def _usage(answer: ChatAnswer) -> dict[str, int]:
    return {
        "prompt_tokens": answer.tokens_in,
        "completion_tokens": answer.tokens_out,
        "total_tokens": answer.tokens_in + answer.tokens_out,
    }


def completion(
    answer: ChatAnswer, request: ChatRequest, *, completion_id: str, created: int
) -> dict[str, Any]:
    """The non-streaming response: a ``chat.completion`` object.

    ``{"id", "object": "chat.completion", "created", "model", "choices": [one
    assistant message with finish_reason "stop"], "usage", "x_pastsearch":
    <answer.envelope>}``. A fresh dict; never raises for a valid ``ChatAnswer``.
    """
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": request.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": answer.content},
                "logprobs": None,
                "finish_reason": "stop",
            }
        ],
        "usage": _usage(answer),
        "x_pastsearch": answer.envelope,
    }


def chunks(
    answer: ChatAnswer, request: ChatRequest, *, completion_id: str, created: int
) -> Iterator[str]:
    """The streaming response as server-sent events, each ``"data: " + json + "\\n\\n"``.

    In order: a first chunk whose delta has the role "assistant" and empty
    content; one chunk per piece of ``split_content(answer.content)``; a stop
    chunk with an empty delta, ``finish_reason`` "stop" and the envelope under
    ``x_pastsearch``; the usage chunk when ``request.include_usage``; then
    ``data: [DONE]``. The answer is complete before the first item, so the
    stream carries the final answer.
    """
    head = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": request.model,
    }

    def chunk(delta: dict[str, Any], finish: str | None) -> dict[str, Any]:
        return {
            **head,
            "choices": [{"index": 0, "delta": delta, "logprobs": None, "finish_reason": finish}],
        }

    yield "data: " + _dumps(chunk({"role": "assistant", "content": ""}, None)) + "\n\n"
    for piece in split_content(answer.content):
        yield "data: " + _dumps(chunk({"content": piece}, None)) + "\n\n"
    yield "data: " + _dumps({**chunk({}, "stop"), "x_pastsearch": answer.envelope}) + "\n\n"
    if request.include_usage:
        yield "data: " + _dumps({**head, "choices": [], "usage": _usage(answer)}) + "\n\n"
    yield "data: [DONE]\n\n"


def openai_error(env: Mapping[str, Any]) -> dict[str, Any]:
    """The OpenAI error object for an error envelope.

    ``{"error": {"message", "type": <kind>, "param": null, "code": <kind>},
    "x_pastsearch": env}``. ``ValueError`` when ``env`` is not an error
    envelope.
    """
    err = env.get("error") if isinstance(env, Mapping) else None
    if not isinstance(err, Mapping) or env.get("ok") is not False:
        raise ValueError("openai_error takes an error envelope")
    return {
        "error": {
            "message": err.get("message"),
            "type": err.get("kind"),
            "param": None,
            "code": err.get("kind"),
        },
        "x_pastsearch": dict(env),
    }


def _error_response(env: Mapping[str, Any], headers: Mapping[str, str] | None = None) -> Response:
    """``openai_error(env)`` with the envelope's status and Retry-After, plus ``headers``."""
    out = dict(headers or {})
    retry = env["error"].get("retry_after_s")
    if retry is not None:
        out["Retry-After"] = str(retry)
    return json_response(openai_error(env), envelope.http_status(env), out)


# ------------------------------------------------------------------ routes


def routes(
    runner: ToolRunner, gate: Gate, settings: ServerSettings, models: ModelRegistry
) -> list[Route]:
    """The two routes: ``GET /v1/models`` and ``POST /v1/chat/completions``.

    Both are gated (``gate.admit``) and metered once per admitted request. A
    route answers in the OpenAI shapes, never with a bare envelope. Neither
    takes query parameters (``bad_request``). Never closes the runner or the
    gate.
    """

    async def list_models(request: Request) -> Response:
        try:
            caller = await gate.admit(request.scope, MODELS_ROUTE)
        except GateRefusal as refusal:
            return _error_response(refusal.envelope, refusal.headers)
        if request.query_params:
            await gate.meter(caller, MODELS_ROUTE)
            return _error_response(envelope.error("bad_request", QUERY_MESSAGE))
        served = [m for m in (models.get(mid, caller.mode) for mid in models.ids(caller.mode)) if m]
        await gate.meter(caller, MODELS_ROUTE, results=len(served))
        return json_response(
            {
                "object": "list",
                "data": [
                    {
                        "id": model.model_id,
                        "object": "model",
                        "created": 0,
                        "owned_by": model.owned_by,
                    }
                    for model in served
                ],
            }
        )

    async def chat_completions(request: Request) -> Response:
        try:
            caller = await gate.admit(request.scope, CHAT_ROUTE)
        except GateRefusal as refusal:
            return _error_response(refusal.envelope, refusal.headers)
        return await _chat(request, caller)

    async def _chat(request: Request, caller: Caller) -> Response:
        # Every request admitted above is metered exactly once, in the finally block.
        tools_: BlockingToolCaller | None = None
        answer: ChatAnswer | None = None
        try:
            try:
                if request.query_params:
                    raise ValueError(QUERY_MESSAGE)
                body = await read_json_body(request, settings.max_body_bytes)
                chat = parse_chat_request(body, caller.mode)
            except ValueError as exc:
                return _error_response(envelope.from_exception(exc))
            model = models.get(chat.model, caller.mode)
            if model is None:
                return _error_response(envelope.error("not_found", NOT_SERVED_MESSAGE))
            tools_ = BlockingToolCaller(
                runner,
                caller.mode,
                settings.deadline_seconds,
                scope_tags(request.scope),
                caller_key=caller.key,
            )
            caller_tools = tools_
            try:
                result = await runner.run_answerer(
                    lambda: model.answer(chat, caller_tools), deadline_s=settings.deadline_seconds
                )
            except RunnerBusy:
                return _error_response(envelope.error("rate_limited", BUSY_MESSAGE, 1))
            except TimeoutError:
                return _error_response(
                    envelope.error(
                        "timeout",
                        f"the request did not finish within {settings.deadline_seconds:g} s",
                    )
                )
            except Exception as exc:
                # Whatever an answerer raises is internal, a ValueError included: its text
                # was not written for the caller.
                log.warning("pastsearch: a chat model failed with %s", type(exc).__name__)
                return _error_response(envelope.error("internal", ANSWERER_FAILED_MESSAGE))
            if not isinstance(result, ChatAnswer):
                log.warning("pastsearch: a chat model returned %s", type(result).__name__)
                return _error_response(envelope.error("internal", ANSWERER_FAILED_MESSAGE))
            answer = result
            if not answer.envelope["ok"]:
                return _error_response(answer.envelope)
            completion_id = "chatcmpl-" + secrets.token_hex(12)
            created = int(getattr(runner.app, "wall_clock", time.time)())
            if not chat.stream:
                return json_response(
                    completion(answer, chat, completion_id=completion_id, created=created)
                )
            # The pieces are built before the first byte, so nothing can fail mid-stream.
            events = list(chunks(answer, chat, completion_id=completion_id, created=created))
            return StreamingResponse(
                iter(events),
                media_type="text/event-stream",
                headers={"cache-control": "no-store", "x-accel-buffering": "no"},
            )
        except Exception as exc:
            log.warning("pastsearch: chat completion failed with %s", type(exc).__name__)
            return _error_response(envelope.from_exception(exc))
        finally:
            await gate.meter(
                caller,
                CHAT_ROUTE,
                results=tools_.results if tools_ is not None else 0,
                upstream_requests=tools_.upstream_requests if tools_ is not None else 0,
                tokens_in=answer.tokens_in if answer is not None else 0,
                tokens_out=answer.tokens_out if answer is not None else 0,
            )

    return [
        Route(MODELS_ROUTE, list_models, methods=["GET"]),
        Route(CHAT_ROUTE, chat_completions, methods=["POST"]),
    ]
