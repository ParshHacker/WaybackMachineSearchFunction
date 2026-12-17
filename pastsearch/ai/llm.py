"""A thin client for the operator's OpenAI-compatible model server (chat, embeddings, token counts).

Model endpoints are not archives. This module owns its own ``httpx.Client``
(``trust_env=False``, no redirects, explicit time-outs from the profile, and an
injectable transport for tests) and never goes through ``pastsearch.net``.

``LLM(profile, mode=...)`` refuses a profile that ``check_fit`` finds a
problem with (``ProfileRefused``) before any client is built. ``chat`` sends
one Chat Completions request and returns a ``Reply`` with the content, the
parsed JSON when a schema was given, the tool calls (arguments always as a
dict), the reasoning kept apart from the content (``reasoning_content``,
``reasoning``, the profile's own field, or a leading ``<think>`` block), the
finish reason, the token usage and the model name. ``Reply.as_message`` and
``LLM.assistant_message`` turn a reply back into the assistant message the
next request carries, with tool arguments as text or as objects and the
reasoning echoed when the profile requires it.

Errors map to ``envelope.ERROR_KINDS`` through each class's ``error_kind``: a
time-out gives ``LLMTimeout``, a server that cannot be reached or answers 5xx
gives ``LLMUnavailable``, a 429 gives ``LLMRateLimited`` with
``retry_after_s``, and anything else that went wrong with the request or its
answer gives ``LLMError``. Only httpx exceptions are mapped; any other
exception a transport raises (an eval cassette's ``CassetteMiss``, for
example) passes through unchanged, so a missing recording never reads as "the
model is down".

What this module must never do: import ``pastsearch.net``, read the proxy
environment, follow a redirect, or put a key, a prompt or a response body
into an exception message. Messages read ``model endpoint <profile_id>:
<what happened>``.
"""

from __future__ import annotations

import copy
import json
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from pastsearch import __version__
from pastsearch.ai.profile import Problem, Profile, check_fit

__all__ = [
    "LLM",
    "EmptyToolCalls",
    "LLMError",
    "LLMRateLimited",
    "LLMTimeout",
    "LLMUnavailable",
    "ProfileRefused",
    "Reply",
    "ToolCall",
]

_ROLES = frozenset({"system", "user", "assistant", "tool"})
_RESERVED_BODY_KEYS = frozenset({"model", "messages", "stream"})
_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"


# ------------------------------------------------------------------ errors


class LLMError(Exception):
    """A model request failed, or its answer could not be used. Envelope kind "internal"."""

    error_kind = "internal"


class LLMTimeout(LLMError):
    """The model endpoint did not answer in time. Envelope kind "timeout"."""

    error_kind = "timeout"


class LLMRateLimited(LLMError):
    """The model endpoint answered 429. ``retry_after_s`` is its Retry-After in seconds, or None."""

    error_kind = "upstream_rate_limited"

    def __init__(self, message: str, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_s: float | None = retry_after_s


class LLMUnavailable(LLMError):
    """The model endpoint could not be reached, or answered 5xx. Envelope kind "offline"."""

    error_kind = "offline"


class EmptyToolCalls(LLMError):
    """Tools were offered and the model answered with neither a tool call nor text."""

    error_kind = "internal"


class ProfileRefused(ValueError):
    """The profile may not be used in this mode. ``problems`` holds every ``check_fit`` problem."""

    error_kind = "forbidden_mode"

    def __init__(self, message: str, problems: Sequence[Problem] = ()) -> None:
        super().__init__(message)
        self.problems: tuple[Problem, ...] = tuple(problems)


# ------------------------------------------------------------------ replies


@dataclass(frozen=True)
class ToolCall:
    """One tool call from the model: its id, the tool's name and the arguments as a dict."""

    id: str
    name: str
    arguments: dict[str, Any] = field(hash=False)


@dataclass(frozen=True)
class Reply:
    """One chat answer.

    ``content`` is the text with any leading ``<think>`` block removed (None
    when the server sent none). ``parsed`` is the JSON of the content when a
    schema was asked for. ``reasoning`` is the reasoning text, kept apart from
    the content. ``usage`` holds the integer counts the server reported.
    """

    content: str | None
    parsed: Any | None = field(hash=False)
    tool_calls: tuple[ToolCall, ...]
    reasoning: str | None
    finish_reason: str | None
    usage: dict[str, int] = field(hash=False)
    model: str | None

    def as_message(
        self,
        *,
        arguments_as: str = "string",
        echo_reasoning: bool = False,
        reasoning_field: str = "reasoning_content",
    ) -> dict[str, Any]:
        """This reply as the assistant message for the next request.

        Gives ``{"role": "assistant", "content": content or ""}``, plus
        "tool_calls" (each ``{"id", "type": "function", "function": {"name",
        "arguments"}}``, the arguments as ``json.dumps`` text when
        ``arguments_as`` is "string" and as a dict when it is "object") when
        there are any, plus the reasoning under ``reasoning_field`` when
        ``echo_reasoning`` is set and there is reasoning. Raises ValueError for
        an ``arguments_as`` other than "string" or "object", or a
        ``reasoning_field`` that is not non-empty text.
        """
        if arguments_as not in ("string", "object"):
            raise ValueError('arguments_as must be "string" or "object"')
        if not isinstance(reasoning_field, str) or not reasoning_field:
            raise ValueError("reasoning_field must be non-empty text")
        message: dict[str, Any] = {"role": "assistant", "content": self.content or ""}
        if self.tool_calls:
            calls = []
            for call in self.tool_calls:
                arguments: Any = (
                    json.dumps(call.arguments)
                    if arguments_as == "string"
                    else copy.deepcopy(call.arguments)
                )
                calls.append(
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": arguments},
                    }
                )
            message["tool_calls"] = calls
        if echo_reasoning and self.reasoning is not None:
            message[reasoning_field] = self.reasoning
        return message


# ------------------------------------------------------------------ helpers


def _thaw(value: Any) -> Any:
    """A plain JSON-ready copy of a profile value (read-only mappings and tuples become dicts and lists)."""
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_thaw(item) for item in value]
    return value


def _retry_after(value: str | None) -> float | None:
    """Retry-After as seconds; None when absent or not a plain non-negative number."""
    if value is None:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _clean_key(key: str) -> str | None:
    """The key without surrounding spaces, or None when it is empty or not printable ASCII."""
    text = key.strip()
    if not text or any(not (0x21 <= ord(ch) <= 0x7E) for ch in text):
        return None
    return text


# ------------------------------------------------------------------ the client


class LLM:
    """A client for one profile's OpenAI-compatible endpoint (``api_dialect`` "chat_completions").

    Construction raises ``ProfileRefused`` when ``check_fit(profile, mode,
    today=today)`` reports any problem, and ValueError when the profile is not
    a Profile, has no ``endpoint.base_url``, uses another dialect, or names an
    ``api_key_env`` variable that is unset, empty or not printable ASCII
    (``environ``, else ``os.environ``, is read once here). The message names
    the variable, never its value. The HTTP client is built only after every
    check: ``httpx.Client(base_url=base_url.rstrip("/"), transport=transport,
    trust_env=False, follow_redirects=False, timeout=httpx.Timeout(read,
    connect=connect), headers={"User-Agent": "pastsearch/<version>"})``, with
    "Authorization: Bearer <key>" only when a key exists.
    """

    def __init__(
        self,
        profile: Profile,
        *,
        mode: str,
        transport: httpx.BaseTransport | None = None,
        environ: Mapping[str, str] | None = None,
        today: str | None = None,
    ) -> None:
        if not isinstance(profile, Profile):
            raise ValueError("profile must be a Profile")
        problems = check_fit(profile, mode, today=today)
        if problems:
            codes = ", ".join(problem.code for problem in problems)
            raise ProfileRefused(
                f"model endpoint {profile.profile_id}: refused in {mode} mode ({codes})",
                problems,
            )
        endpoint = profile.endpoint
        if endpoint.base_url is None:
            raise ValueError(f"model endpoint {profile.profile_id}: endpoint.base_url is not set")
        if endpoint.api_dialect != "chat_completions":
            raise ValueError(f"api_dialect {endpoint.api_dialect} is not supported in this build")
        if transport is not None and not isinstance(transport, httpx.BaseTransport):
            raise ValueError("transport must be an httpx.BaseTransport")
        headers = {"User-Agent": f"pastsearch/{__version__}"}
        if endpoint.api_key_env is not None:
            source: Mapping[str, str] = os.environ if environ is None else environ
            raw = source.get(endpoint.api_key_env)
            key = _clean_key(raw) if isinstance(raw, str) else None
            if key is None:
                raise ValueError(
                    f"model endpoint {profile.profile_id}: the variable {endpoint.api_key_env} "
                    "named by endpoint.api_key_env is not set, empty, or not printable ASCII"
                )
            headers["Authorization"] = f"Bearer {key}"
        self._profile = profile
        self._label = f"model endpoint {profile.profile_id}"
        self._base_url = endpoint.base_url.rstrip("/")
        self._client = httpx.Client(
            base_url=self._base_url,
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(endpoint.read_timeout_s, connect=endpoint.connect_timeout_s),
            headers=headers,
        )

    # -------------------------------------------------------------- lifecycle

    def close(self) -> None:
        """Close the HTTP client. Calling it twice is harmless."""
        self._client.close()

    def __enter__(self) -> LLM:
        """Use the client in a ``with`` block; it is closed on the way out."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close the client."""
        self.close()

    # -------------------------------------------------------------- transport

    def _post(self, url: str, body: Mapping[str, Any]) -> Any:
        """POST ``body`` as JSON and return the decoded answer, mapping httpx failures to LLM errors.

        The LLM errors are raised outside the ``except`` blocks, so they carry
        no reference to the httpx exception (whose request holds the
        Authorization header) as their cause or context.
        """
        failure: LLMError | None = None
        try:
            response = self._client.post(url, json=body)
        except httpx.TimeoutException:
            failure = LLMTimeout(f"{self._label}: the request timed out")
        except httpx.TransportError as exc:
            failure = LLMUnavailable(
                f"{self._label}: the server could not be reached ({type(exc).__name__})"
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            failure = LLMError(f"{self._label}: the request failed ({type(exc).__name__})")
        if failure is not None:
            raise failure
        status = response.status_code
        if status == 429:
            raise LLMRateLimited(
                f"{self._label}: the server is rate limiting requests (HTTP 429)",
                _retry_after(response.headers.get("Retry-After")),
            )
        if 500 <= status <= 599:
            raise LLMUnavailable(f"{self._label}: the server answered HTTP {status}")
        if not 200 <= status <= 299:
            raise LLMError(f"{self._label}: the server answered HTTP {status}")
        try:
            return response.json()
        except ValueError:
            pass
        raise LLMError(f"{self._label}: the reply was not JSON")

    # -------------------------------------------------------------- chat

    def _messages(self, messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        if isinstance(messages, str | bytes) or not isinstance(messages, Sequence):
            raise ValueError("messages must be a list of message mappings")
        if not messages:
            raise ValueError("messages must not be empty")
        out: list[dict[str, Any]] = []
        for index, message in enumerate(messages):
            if not isinstance(message, Mapping) or not message:
                raise ValueError(f"messages[{index}] must be a non-empty mapping")
            role = message.get("role")
            if not isinstance(role, str) or role not in _ROLES:
                raise ValueError(
                    f"messages[{index}] role must be one of system, user, assistant, tool"
                )
            out.append(dict(message))
        if self._profile.template.system_role_support:
            return out
        return _fold_system(out)

    def _body(
        self,
        messages: list[dict[str, Any]],
        schema: Mapping[str, Any] | None,
        tools: Sequence[Mapping[str, Any]] | None,
        tool_choice: Any,
        max_tokens: int | None,
        extra: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        profile = self._profile
        if max_tokens is not None and (
            isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1
        ):
            raise ValueError("max_tokens must be a whole number of at least 1, or None")
        if schema is not None and not isinstance(schema, Mapping):
            raise ValueError("schema must be a mapping (a JSON Schema) or None")
        if extra is not None:
            if not isinstance(extra, Mapping):
                raise ValueError("extra must be a mapping or None")
            for key in extra:
                if not isinstance(key, str):
                    raise ValueError("extra keys must be text")
                if key in _RESERVED_BODY_KEYS:
                    raise ValueError(f"extra may not set {key}")
        tool_list: list[dict[str, Any]] | None = None
        if tools is not None:
            if isinstance(tools, str | bytes) or not isinstance(tools, Sequence) or not tools:
                raise ValueError("tools must be a non-empty list of tool mappings")
            if profile.tools.mode == "none":
                raise ValueError(
                    f"{self._label}: this profile does not call tools (tools.mode none)"
                )
            tool_list = []
            for index, tool in enumerate(tools):
                if not isinstance(tool, Mapping):
                    raise ValueError(f"tools[{index}] must be a mapping")
                tool_list.append(dict(tool))
        elif tool_choice is not None:
            raise ValueError("tool_choice needs tools")

        body: dict[str, Any] = {"model": profile.served_model_name, "messages": messages}
        limit = max_tokens or profile.context.max_output_tokens
        if limit is not None:
            body["max_tokens"] = limit
        body["stream"] = False
        body.update(_thaw(profile.sampling))
        body.update(_thaw(profile.reasoning.control_values))
        if schema is not None:
            if profile.structured_output == "json_schema":
                body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": "reply", "schema": dict(schema), "strict": True},
                }
            elif profile.structured_output == "grammar":
                # [M] vLLM reads a JSON Schema for guided decoding from "guided_json".
                body["guided_json"] = dict(schema)
        if tool_list is not None:
            body["tools"] = tool_list
            body["parallel_tool_calls"] = profile.tools.parallel_calls
            if tool_choice is not None and profile.tools.tool_choice_supported:
                body["tool_choice"] = tool_choice
        if extra is not None:
            body.update(extra)
        return body

    def chat(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        schema: Mapping[str, Any] | None = None,
        tools: Sequence[Mapping[str, Any]] | None = None,
        tool_choice: Any = None,
        max_tokens: int | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> Reply:
        """Send one chat request (POST "/chat/completions") and return the ``Reply``.

        ``messages`` is a non-empty list of mappings whose role is system,
        user, assistant or tool. When the profile's template has no system
        role, system texts are folded into the first user message as
        ``system text + "\\n\\n" + user text``.

        The body is ``{"model", "messages", "max_tokens", "stream": False}``
        (``max_tokens`` or else ``context.max_output_tokens``, and left out
        when both are None), then the profile's sampling, then
        ``reasoning.control_values``, then the schema and tool keys, then
        ``extra``, each merged over what came before. ``extra`` may not set
        "model", "messages" or "stream". With a ``schema``, a "json_schema"
        profile sends ``response_format`` (strict, named "reply"), a "grammar"
        profile sends ``guided_json``, and a "none" profile sends nothing
        extra; in every case the content is parsed as JSON into
        ``Reply.parsed`` unless the reply holds tool calls or is an empty
        reply the profile accepts, and content that is not JSON raises
        ``LLMError``. ``tools`` needs a profile whose tools.mode is not
        "none"; "parallel_tool_calls" follows the profile, and ``tool_choice``
        is sent only when the profile supports it.

        When tools were given and the reply has no tool call and no text, the
        profile's tools.empty_tool_call_policy decides: "retry_once" sends the
        same request once more and raises ``EmptyToolCalls`` if that is empty
        too, "error" raises at once, and "accept" returns the reply.

        Raises ValueError for bad arguments, ``LLMTimeout``,
        ``LLMUnavailable``, ``LLMRateLimited`` or ``LLMError`` as the module
        docstring says, and lets every exception that is not an httpx
        exception through unchanged.
        """
        prepared = self._messages(messages)
        body = self._body(prepared, schema, tools, tool_choice, max_tokens, extra)
        reply = self._parse_chat(self._post("/chat/completions", body))
        empty_accepted = False
        if tools is not None and _is_empty(reply):
            policy = self._profile.tools.empty_tool_call_policy
            if policy == "error":
                raise EmptyToolCalls(f"{self._label}: the reply held neither a tool call nor text")
            if policy == "retry_once":
                reply = self._parse_chat(self._post("/chat/completions", body))
                if _is_empty(reply):
                    raise EmptyToolCalls(
                        f"{self._label}: the reply held neither a tool call nor text, twice"
                    )
            else:
                empty_accepted = True
        if schema is not None and not reply.tool_calls and not empty_accepted:
            try:
                parsed = json.loads(reply.content) if reply.content is not None else None
            except ValueError:
                parsed = None
                failed = True
            else:
                failed = reply.content is None
            if failed:
                raise LLMError(f"{self._label}: the reply was not valid JSON")
            reply = Reply(
                content=reply.content,
                parsed=parsed,
                tool_calls=reply.tool_calls,
                reasoning=reply.reasoning,
                finish_reason=reply.finish_reason,
                usage=reply.usage,
                model=reply.model,
            )
        return reply

    def _parse_chat(self, data: Any) -> Reply:
        """Read ``choices[0].message`` of a Chat Completions answer into a Reply."""
        label = self._label
        if not isinstance(data, Mapping):
            raise LLMError(f"{label}: the reply was not a JSON object")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
            raise LLMError(f"{label}: the reply held no choices")
        choice = choices[0]
        message = choice.get("message")
        if not isinstance(message, Mapping):
            raise LLMError(f"{label}: the reply held no message")
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            raise LLMError(f"{label}: the reply content was not text")

        tool_calls: list[ToolCall] = []
        raw_calls = message.get("tool_calls")
        if raw_calls is not None:
            if not isinstance(raw_calls, list):
                raise LLMError(f"{label}: the reply's tool_calls was not a list")
            for index, raw in enumerate(raw_calls):
                tool_calls.append(self._tool_call(raw, index))

        field_name = self._profile.reasoning.output_field_name
        if field_name is not None:
            reasoning = message.get(field_name)
        else:
            reasoning = message.get("reasoning_content") or message.get("reasoning")
        if not isinstance(reasoning, str):
            reasoning = None

        if content is not None and content.lstrip().startswith(_THINK_OPEN):
            rest = content.lstrip()[len(_THINK_OPEN) :]
            end = rest.find(_THINK_CLOSE)
            if end == -1:
                thought, after = rest, ""
            else:
                thought, after = rest[:end], rest[end + len(_THINK_CLOSE) :]
            thought = thought.strip()
            if thought:
                reasoning = f"{reasoning}\n{thought}" if reasoning else thought
            content = after.lstrip()

        finish = choice.get("finish_reason")
        usage_raw = data.get("usage")
        usage: dict[str, int] = {}
        if isinstance(usage_raw, Mapping):
            usage = {
                str(key): int(value)
                for key, value in usage_raw.items()
                if isinstance(value, int) and not isinstance(value, bool)
            }
        model = data.get("model")
        return Reply(
            content=content,
            parsed=None,
            tool_calls=tuple(tool_calls),
            reasoning=reasoning,
            finish_reason=finish if isinstance(finish, str) else None,
            usage=usage,
            model=model if isinstance(model, str) else None,
        )

    def _tool_call(self, raw: Any, index: int) -> ToolCall:
        label = self._label
        if not isinstance(raw, Mapping):
            raise LLMError(f"{label}: tool call {index} was not an object")
        function = raw.get("function")
        if not isinstance(function, Mapping):
            raise LLMError(f"{label}: tool call {index} named no function")
        name = function.get("name")
        if not isinstance(name, str) or not name:
            raise LLMError(f"{label}: tool call {index} named no function")
        call_id = raw.get("id")
        if not isinstance(call_id, str) or not call_id:
            call_id = f"call_{index}"
        arguments = function.get("arguments")
        if arguments is None:
            parsed: Any = {}
        elif isinstance(arguments, str):
            try:
                parsed = json.loads(arguments)
            except ValueError:
                raise LLMError(
                    f"{label}: the arguments of tool call {index} were not valid JSON"
                ) from None
        elif isinstance(arguments, Mapping):
            parsed = copy.deepcopy(dict(arguments))
        else:
            parsed = None
        if not isinstance(parsed, dict):
            raise LLMError(f"{label}: the arguments of tool call {index} were not a JSON object")
        return ToolCall(id=call_id, name=name, arguments=parsed)

    def assistant_message(self, reply: Reply) -> dict[str, Any]:
        """``reply.as_message`` with this profile's settings.

        Uses tools.arguments_as, reasoning.must_echo, and
        reasoning.output_field_name (or "reasoning_content"). Anything but a
        Reply raises ValueError.
        """
        if not isinstance(reply, Reply):
            raise ValueError("reply must be a Reply")
        profile = self._profile
        return reply.as_message(
            arguments_as=profile.tools.arguments_as,
            echo_reasoning=profile.reasoning.must_echo,
            reasoning_field=profile.reasoning.output_field_name or "reasoning_content",
        )

    # -------------------------------------------------------------- embeddings and tokens

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """One vector per text, in the order of ``texts`` (POST "/embeddings").

        Sends ``{"model": served_model_name, "input": list(texts)}`` and
        orders the answer's vectors by their "index". Raises ValueError for an
        empty list, a bare string or an item that is not text, and LLMError
        when the answer does not hold exactly one numeric vector per index
        from 0 to ``len(texts) - 1``.
        """
        if isinstance(texts, str | bytes) or not isinstance(texts, Sequence):
            raise ValueError("texts must be a list of text")
        if not texts:
            raise ValueError("texts must not be empty")
        for index, text in enumerate(texts):
            if not isinstance(text, str):
                raise ValueError(f"texts[{index}] must be text")
        data = self._post(
            "/embeddings", {"model": self._profile.served_model_name, "input": list(texts)}
        )
        items = data.get("data") if isinstance(data, Mapping) else None
        if not isinstance(items, list) or len(items) != len(texts):
            raise LLMError(f"{self._label}: the reply did not hold one vector per text")
        vectors: dict[int, list[float]] = {}
        for item in items:
            index = item.get("index") if isinstance(item, Mapping) else None
            vector = item.get("embedding") if isinstance(item, Mapping) else None
            if (
                isinstance(index, bool)
                or not isinstance(index, int)
                or not 0 <= index < len(texts)
                or index in vectors
                or not isinstance(vector, list)
                or any(isinstance(x, bool) or not isinstance(x, int | float) for x in vector)
            ):
                raise LLMError(f"{self._label}: the reply held a vector that could not be used")
            vectors[index] = [float(x) for x in vector]
        return [vectors[index] for index in range(len(texts))]

    def count_tokens(self, text: str) -> int:
        """How many tokens ``text`` takes, by the profile's context.token_count_method.

        "ratio" gives ``math.ceil(len(text) / chars_per_token)`` (0 for "").
        "server" POSTs ``{"model", "prompt": text}`` to the endpoint's
        "/tokenize" route (base_url with a trailing "/v1" removed, sent as an
        absolute URL) and returns ``len(tokens)``, or ``count`` when the reply
        has no token list. Raises ValueError when ``text`` is not text, and
        LLMError when the reply holds neither.
        """
        if not isinstance(text, str):
            raise ValueError("text must be text")
        ctx = self._profile.context
        if ctx.token_count_method == "ratio":
            return math.ceil(len(text) / ctx.chars_per_token)
        root = self._base_url
        if root.endswith("/v1"):
            root = root[: -len("/v1")]
        # [M] vLLM serves POST /tokenize beside /v1 and answers {"count", "tokens", ...}.
        data = self._post(
            f"{root}/tokenize", {"model": self._profile.served_model_name, "prompt": text}
        )
        if isinstance(data, Mapping):
            tokens = data.get("tokens")
            if isinstance(tokens, list):
                return len(tokens)
            count = data.get("count")
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                return count
        raise LLMError(f"{self._label}: the tokenize reply held no token count")


def _is_empty(reply: Reply) -> bool:
    """True when a reply holds no tool call and no text."""
    return not reply.tool_calls and not (reply.content or "").strip()


def _fold_system(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold every system message into the first user message, for templates with no system role.

    The system texts, joined by a blank line, go before the user text with a
    blank line between. With no user message, the folded text becomes a user
    message where the first system message stood. Non-text content in a
    message that must be folded raises ValueError.
    """
    systems = [m for m in messages if m["role"] == "system"]
    if not systems:
        return messages
    texts = []
    for message in systems:
        content = message.get("content")
        if not isinstance(content, str):
            raise ValueError("a system message must hold text to be folded into a user message")
        texts.append(content)
    system_text = "\n\n".join(texts)
    out: list[dict[str, Any]] = []
    folded = False
    has_user = any(m["role"] == "user" for m in messages)
    for message in messages:
        if message["role"] == "system":
            if not has_user and not folded:
                out.append({"role": "user", "content": system_text})
                folded = True
            continue
        if message["role"] == "user" and not folded:
            content = message.get("content")
            if not isinstance(content, str):
                raise ValueError("a user message must hold text to take a folded system message")
            out.append({**message, "content": f"{system_text}\n\n{content}"})
            folded = True
            continue
        out.append(message)
    return out
