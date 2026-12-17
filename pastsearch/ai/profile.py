"""Model profiles: the model as a swappable slot, read from YAML and checked against the mode.

A profile (profile_version 1) names one model the operator runs or rents and
says everything pastsearch needs to use it: where its endpoint is, how big its
window is and how much of it the evidence may fill, how it calls tools and
reasons, how its citations are checked, what it costs and how it scored. The
pipeline code stays the same from a 16 GB card to a paid endpoint; only the
profile changes.

``parse_profile`` checks a mapping (from ``yaml.safe_load``) key by key and
builds a frozen ``Profile``. Every key has a type and a default (section 11.1
of the Track B contract); an unknown key, a wrong type or value, a missing
required key, or anything that looks like a secret raises ``ValueError``
naming the dotted path (``endpoint.base_url``, ``engine.launch_args[2]``).
Values are never echoed in those messages, so a mistyped key cannot leak
through an error. Secrets come only from the environment variable named by
``endpoint.api_key_env``; no profile file may hold one.

``check_fit`` says whether a profile may be used in a mode ("shared" or
"local") and returns ``Problem`` values in ``PROBLEM_CODES`` order.
``load_all`` reads a folder of profiles and checks the links between them
(fallbacks, verifiers, cycles, and that a local profile never falls back to a
remote one). ``resolve_fallback`` walks a profile's fallback chain to the first
usable profile, or None, which means the extractive answer.

What this module must never do: read the environment, open a network
connection, import ``pastsearch.net``, or put a value from a profile into an
error message. Reading files happens only in ``load_profile`` and
``load_all``.
"""

from __future__ import annotations

import datetime
import ipaddress
import math
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

import yaml

from pastsearch import mode as _mode

__all__ = [
    "PACKAGED_PROFILES",
    "PREFIX_RESERVE_TOKENS",
    "PROBLEM_CODES",
    "PROFILE_VERSION",
    "Cache",
    "Citation",
    "Context",
    "Endpoint",
    "Engine",
    "EvalScores",
    "Licence",
    "MeasuredSpeed",
    "Policy",
    "Price",
    "Problem",
    "Profile",
    "Reasoning",
    "Remote",
    "Template",
    "Tools",
    "Weights",
    "check_fit",
    "dump_profile",
    "is_local_host",
    "load_all",
    "load_profile",
    "parse_profile",
    "resolve_fallback",
]

PROFILE_VERSION: int = 1
"""The only profile_version this build reads."""

PREFIX_RESERVE_TOKENS: int = 2048
"""Tokens kept free in every window for the static system prompt and the question."""

PACKAGED_PROFILES: Path = Path(__file__).parent / "profiles"
"""The folder of example profiles shipped with the package (``load_all(None)`` reads it)."""

PROBLEM_CODES: tuple[str, ...] = (
    "remote_in_shared_mode",
    "remote_not_opted_in",
    "remote_terms_unchecked",
    "remote_retention",
    "remote_endpoint_insecure",
    "local_endpoint_not_local",
    "window_too_small",
    "compaction_above_window",
    "measured_context_too_small",
    "evidence_only_required",
    "endpoint_retired",
)
"""Every code ``check_fit`` can report, in the order it reports them."""


# ------------------------------------------------------------------ dataclasses


@dataclass(frozen=True)
class Weights:
    """Where the weights come from: repository, revision, quantization, size, and trust checks."""

    repo: str | None = None
    revision: str | None = None
    quantization: str | None = None
    size_bytes: int | None = None
    publisher_verified: bool = False
    requires_trust_remote_code: bool = False


@dataclass(frozen=True)
class Licence:
    """The licence of the weights (never of the archived pages) and what it obliges."""

    id: str | None = None
    obligations: tuple[str, ...] = ()


@dataclass(frozen=True)
class Endpoint:
    """The model server: base URL, request dialect, the variable holding the key, time-outs."""

    base_url: str | None = None
    api_dialect: str = "chat_completions"
    api_key_env: str | None = None
    retirement_date: str | None = None
    connect_timeout_s: float = 5.0
    read_timeout_s: float = 120.0


@dataclass(frozen=True)
class Engine:
    """The serving engine, its version and launch arguments, and the memory it needs."""

    name: str | None = None
    version: str | None = None
    offload_plan: str | None = None
    launch_args: tuple[str, ...] = ()
    vram_required_bytes: int | None = None
    ram_required_bytes: int | None = None


@dataclass(frozen=True)
class Context:
    """Window sizes (advertised, configured, measured) and the budgets carved out of them."""

    window_advertised: int | None = None
    window_configured: int | None = None
    effective_measured: int | None = None
    measured_on: str | None = None
    evidence_budget_tokens: int | None = None
    max_passages: int = 40
    passage_token_limit: int = 800
    compaction_trigger_tokens: int | None = None
    max_output_tokens: int | None = None
    reasoning_reserve_tokens: int = 0
    token_count_method: str = "ratio"
    chars_per_token: float = 3.5


@dataclass(frozen=True)
class Template:
    """The chat template: where it comes from, whether it has a system role, stop strings."""

    source: str | None = None
    system_role_support: bool = True
    stop_sequences: tuple[str, ...] = ()


@dataclass(frozen=True)
class Tools:
    """How the model calls tools, and the limits on the search loop."""

    mode: str = "none"
    parser: str | None = None
    strict: bool = False
    parallel_calls: bool = False
    tool_choice_supported: bool = False
    empty_tool_call_policy: str = "retry_once"
    max_tool_rounds: int = 4
    max_searches: int = 3
    arguments_as: str = "string"


@dataclass(frozen=True)
class Reasoning:
    """Reasoning settings: always on, echoed back, request controls, and the reply field."""

    always_on: bool = False
    must_echo: bool = False
    control_values: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({}), hash=False
    )
    output_field_name: str | None = None


@dataclass(frozen=True)
class Cache:
    """Prompt-cache facts: kind, how to enable it, whether it was verified, prefix layout."""

    kind: str | None = None
    prefix_match_unit: str | None = None
    enable_flags: tuple[str, ...] = ()
    prefix_cache_verified: bool = False
    warmup: bool = False
    static_prefix_layout: bool = True


@dataclass(frozen=True)
class Citation:
    """How the model cites, and how citations are checked."""

    mode: str = "ids"
    exact_quote_check: bool = True
    verifier_profile_id: str | None = None
    max_unsupported_rate: float | None = None
    abstain_rule: str | None = None


@dataclass(frozen=True)
class Policy:
    """Whether answers may use anything but the evidence."""

    answer_from_evidence_only: bool = True
    prior_knowledge_policy: str = "forbid"


@dataclass(frozen=True)
class Remote:
    """The operator's opt-in and the provider's terms, for a remote endpoint."""

    allow_remote_evidence: bool = False
    provider: str | None = None
    provider_terms_checked_on: str | None = None
    provider_no_retention: bool = False


@dataclass(frozen=True)
class MeasuredSpeed:
    """Speeds measured on the operator's hardware (a description, never a machine name)."""

    prefill_tok_s_8k: float | None = None
    prefill_tok_s_32k: float | None = None
    prefill_tok_s_128k: float | None = None
    decode_tok_s: float | None = None
    time_to_first_token_s: float | None = None
    hardware: str | None = None
    date: str | None = None


@dataclass(frozen=True)
class Price:
    """Price per million tokens (the YAML group ``price_per_million``), with its source and day."""

    input: float | None = None
    cached_input: float | None = None
    output: float | None = None
    source: str | None = None
    date: str | None = None


@dataclass(frozen=True)
class EvalScores:
    """Scores from the gold set, each a fraction from 0 to 1, and the day of the run."""

    answer_accuracy: float | None = None
    citation_precision: float | None = None
    citation_recall: float | None = None
    unsupported_rate: float | None = None
    date_fidelity: float | None = None
    run_date: str | None = None


@dataclass(frozen=True)
class Profile:
    """One model profile. Build it with ``parse_profile`` or ``load_profile``, not by hand.

    Fields follow the YAML keys of profile_version 1 exactly; a group of keys
    (``endpoint.base_url``) is a group dataclass (``profile.endpoint.base_url``).
    Lists are tuples, mappings are read-only, and dates are "YYYY-MM-DD" text.
    """

    profile_version: int
    profile_id: str
    role: str
    family: str
    served_model_name: str
    location: str
    modalities: tuple[str, ...]
    known_quirks: tuple[str, ...]
    fallback_profile_id: str | None
    weights: Weights
    licence: Licence
    endpoint: Endpoint
    engine: Engine
    context: Context
    template: Template
    tools: Tools
    reasoning: Reasoning
    structured_output: str
    cache: Cache
    sampling: Mapping[str, float] = field(hash=False)
    citation: Citation
    policy: Policy
    remote: Remote
    measured_speed: MeasuredSpeed
    price_per_million: Price
    eval_scores: EvalScores

    def to_dict(self) -> dict[str, Any]:
        """The YAML shape of this profile with every key present: plain dicts, lists and text.

        ``parse_profile(profile.to_dict())`` gives an equal profile.
        """
        out: dict[str, Any] = {}
        for item in fields(self):
            value = getattr(self, item.name)
            if item.name in _GROUPS:
                out[item.name] = {
                    sub.name: _thaw(getattr(value, sub.name)) for sub in fields(value)
                }
            else:
                out[item.name] = _thaw(value)
        return out


@dataclass(frozen=True)
class Problem:
    """One reason a profile may not be used in a mode: a code from ``PROBLEM_CODES`` and a message.

    A code outside ``PROBLEM_CODES`` raises ValueError.
    """

    code: str
    message: str

    def __post_init__(self) -> None:
        if self.code not in PROBLEM_CODES:
            raise ValueError(f"unknown problem code {self.code!r}")


# ------------------------------------------------------------------ the key table

_ROLES = ("librarian", "verifier", "embedder")
_LOCATIONS = ("local", "remote")
_DIALECTS = ("chat_completions", "responses", "anthropic_messages")
_STRUCTURED = ("json_schema", "grammar", "none")
_SAMPLING_KEYS = frozenset(
    {
        "temperature",
        "top_p",
        "top_k",
        "min_p",
        "presence_penalty",
        "frequency_penalty",
        "repetition_penalty",
        "seed",
    }
)
# Keys a request body owns; control_values may not replace them.
_RESERVED_BODY_KEYS = frozenset({"model", "messages", "stream"})

_PROFILE_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_ENV_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]*")
_DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# A launch or enable flag that would put a key on a command line, and so in this file.
_KEY_FLAG_RE = re.compile(r"--?api[-_]key(=.*)?", re.IGNORECASE | re.DOTALL)

_SECRET_NAMES = frozenset({"api_key", "key", "token", "secret", "password", "authorization"})
_SECRET_SUFFIXES = ("_secret", "_token", "_password", "_key")


@dataclass(frozen=True)
class _Spec:
    """How one key is read: its kind, default, whether it is required or may be null, and limits."""

    kind: str
    default: Any = None
    required: bool = False
    nullable: bool = False
    minimum: float | None = None
    above: float | None = None
    maximum: float | None = None
    choices: tuple[str, ...] = ()
    pattern: re.Pattern[str] | None = None


def _opt_int(minimum: int = 0) -> _Spec:
    return _Spec("int", nullable=True, minimum=minimum)


def _opt_str() -> _Spec:
    return _Spec("str", nullable=True)


def _opt_rate() -> _Spec:
    return _Spec("float", nullable=True, minimum=0.0, maximum=1.0)


def _opt_amount() -> _Spec:
    return _Spec("float", nullable=True, minimum=0.0)


def _flag(default: bool) -> _Spec:
    return _Spec("bool", default=default)


def _opt_date() -> _Spec:
    return _Spec("date", nullable=True)


_TOP: dict[str, _Spec] = {
    "profile_version": _Spec("int", required=True),
    "profile_id": _Spec("str", required=True, pattern=_PROFILE_ID_RE),
    "role": _Spec("enum", default="librarian", choices=_ROLES),
    "family": _Spec("text", required=True),
    "served_model_name": _Spec("text", required=True),
    "location": _Spec("enum", required=True, choices=_LOCATIONS),
    "modalities": _Spec("strlist", default=("text",)),
    "known_quirks": _Spec("strlist", default=()),
    "fallback_profile_id": _Spec("str", nullable=True, pattern=_PROFILE_ID_RE),
    "structured_output": _Spec("enum", default="none", choices=_STRUCTURED),
    "sampling": _Spec("sampling"),
}

_GROUPS: dict[str, tuple[type[Any], dict[str, _Spec]]] = {
    "weights": (
        Weights,
        {
            "repo": _opt_str(),
            "revision": _opt_str(),
            "quantization": _opt_str(),
            "size_bytes": _opt_int(0),
            "publisher_verified": _flag(False),
            "requires_trust_remote_code": _flag(False),
        },
    ),
    "licence": (Licence, {"id": _opt_str(), "obligations": _Spec("strlist", default=())}),
    "endpoint": (
        Endpoint,
        {
            "base_url": _Spec("url", nullable=True),
            "api_dialect": _Spec("enum", default="chat_completions", choices=_DIALECTS),
            "api_key_env": _Spec("str", nullable=True, pattern=_ENV_NAME_RE),
            "retirement_date": _opt_date(),
            "connect_timeout_s": _Spec("float", default=5.0, above=0.0),
            "read_timeout_s": _Spec("float", default=120.0, above=0.0),
        },
    ),
    "engine": (
        Engine,
        {
            "name": _opt_str(),
            "version": _opt_str(),
            "offload_plan": _opt_str(),
            "launch_args": _Spec("flaglist", default=()),
            "vram_required_bytes": _opt_int(0),
            "ram_required_bytes": _opt_int(0),
        },
    ),
    "context": (
        Context,
        {
            "window_advertised": _opt_int(1),
            "window_configured": _opt_int(1),
            "effective_measured": _opt_int(1),
            "measured_on": _opt_date(),
            "evidence_budget_tokens": _opt_int(1),
            "max_passages": _Spec("int", default=40, minimum=1),
            "passage_token_limit": _Spec("int", default=800, minimum=1),
            "compaction_trigger_tokens": _opt_int(1),
            "max_output_tokens": _opt_int(1),
            "reasoning_reserve_tokens": _Spec("int", default=0, minimum=0),
            "token_count_method": _Spec("enum", default="ratio", choices=("ratio", "server")),
            "chars_per_token": _Spec("float", default=3.5, above=0.0),
        },
    ),
    "template": (
        Template,
        {
            "source": _opt_str(),
            "system_role_support": _flag(True),
            "stop_sequences": _Spec("strlist", default=()),
        },
    ),
    "tools": (
        Tools,
        {
            "mode": _Spec(
                "enum", default="none", choices=("native", "named_parser", "generic_json", "none")
            ),
            "parser": _opt_str(),
            "strict": _flag(False),
            "parallel_calls": _flag(False),
            "tool_choice_supported": _flag(False),
            "empty_tool_call_policy": _Spec(
                "enum", default="retry_once", choices=("retry_once", "error", "accept")
            ),
            "max_tool_rounds": _Spec("int", default=4, minimum=1),
            "max_searches": _Spec("int", default=3, minimum=1),
            "arguments_as": _Spec("enum", default="string", choices=("string", "object")),
        },
    ),
    "reasoning": (
        Reasoning,
        {
            "always_on": _flag(False),
            "must_echo": _flag(False),
            "control_values": _Spec("mapping"),
            "output_field_name": _opt_str(),
        },
    ),
    "cache": (
        Cache,
        {
            "kind": _opt_str(),
            "prefix_match_unit": _opt_str(),
            "enable_flags": _Spec("flaglist", default=()),
            "prefix_cache_verified": _flag(False),
            "warmup": _flag(False),
            "static_prefix_layout": _flag(True),
        },
    ),
    "citation": (
        Citation,
        {
            "mode": _Spec("enum", default="ids", choices=("ids", "quote_first", "native")),
            "exact_quote_check": _flag(True),
            "verifier_profile_id": _Spec("str", nullable=True, pattern=_PROFILE_ID_RE),
            "max_unsupported_rate": _opt_rate(),
            "abstain_rule": _opt_str(),
        },
    ),
    "policy": (
        Policy,
        {
            "answer_from_evidence_only": _flag(True),
            "prior_knowledge_policy": _Spec("enum", default="forbid", choices=("forbid", "flag")),
        },
    ),
    "remote": (
        Remote,
        {
            "allow_remote_evidence": _flag(False),
            "provider": _opt_str(),
            "provider_terms_checked_on": _opt_date(),
            "provider_no_retention": _flag(False),
        },
    ),
    "measured_speed": (
        MeasuredSpeed,
        {
            "prefill_tok_s_8k": _opt_amount(),
            "prefill_tok_s_32k": _opt_amount(),
            "prefill_tok_s_128k": _opt_amount(),
            "decode_tok_s": _opt_amount(),
            "time_to_first_token_s": _opt_amount(),
            "hardware": _opt_str(),
            "date": _opt_date(),
        },
    ),
    "price_per_million": (
        Price,
        {
            "input": _opt_amount(),
            "cached_input": _opt_amount(),
            "output": _opt_amount(),
            "source": _opt_str(),
            "date": _opt_date(),
        },
    ),
    "eval_scores": (
        EvalScores,
        {
            "answer_accuracy": _opt_rate(),
            "citation_precision": _opt_rate(),
            "citation_recall": _opt_rate(),
            "unsupported_rate": _opt_rate(),
            "date_fidelity": _opt_rate(),
            "run_date": _opt_date(),
        },
    ),
}


def _table_keys() -> frozenset[str]:
    """Every key name of the 11.1 table; none is a secret (``chars_per_token`` ends in _token)."""
    names = set(_TOP) | set(_GROUPS)
    for _cls, specs in _GROUPS.values():
        names.update(specs)
    return frozenset(names)


_KNOWN_KEYS = _table_keys()


# ------------------------------------------------------------------ freezing


def _freeze(value: Any) -> Any:
    """A read-only copy: mappings become MappingProxyType, lists and tuples become tuples."""
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list | tuple):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    """The plain copy of a frozen value: dicts, lists and scalars that YAML and JSON can write."""
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_thaw(item) for item in value]
    return value


# ------------------------------------------------------------------ reading values


class _Refused(ValueError):
    """A refused value; parse_profile adds the ``where`` prefix."""


def _is_secret_name(name: str) -> bool:
    """True for a key named like a secret (api_key, token, ..., or ending _key, _token, ...).

    The table's own keys (``api_key_env``, ``chars_per_token``) are not secrets.
    """
    lowered = name.lower()
    if name in _KNOWN_KEYS:
        return False
    return lowered in _SECRET_NAMES or lowered.endswith(_SECRET_SUFFIXES)


def _is_secret_value(value: str) -> bool:
    text = value.lstrip()
    return text.startswith("sk-") or text.lower().startswith("bearer ")


def _scan_secrets(value: Any, path: str) -> None:
    """Refuse a key-like key or a key-like string anywhere under ``value``."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise _Refused(f"{path or 'the profile'} has a key that is not text")
            child = f"{path}.{key}" if path else key
            if _is_secret_name(key):
                raise _Refused(
                    f"{child}: a profile may not hold a secret; name the environment "
                    "variable that holds it in endpoint.api_key_env"
                )
            _scan_secrets(item, child)
    elif isinstance(value, list | tuple):
        for index, item in enumerate(value):
            _scan_secrets(item, f"{path}[{index}]")
    elif isinstance(value, str) and _is_secret_value(value):
        raise _Refused(
            f"{path}: a value that looks like a key or a bearer token is refused; "
            "secrets come only from the variable named by endpoint.api_key_env"
        )


def _type_name(value: Any) -> str:
    return "null" if value is None else type(value).__name__


def _read_int(value: Any, spec: _Spec, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Refused(f"{path} must be a whole number, got {_type_name(value)}")
    if spec.minimum is not None and value < spec.minimum:
        raise _Refused(f"{path} must be at least {int(spec.minimum)}")
    return int(value)


def _read_float(value: Any, spec: _Spec, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _Refused(f"{path} must be a number, got {_type_name(value)}")
    number = float(value)
    if not math.isfinite(number):
        raise _Refused(f"{path} must be a finite number")
    if spec.above is not None and not number > spec.above:
        raise _Refused(f"{path} must be greater than {spec.above:g}")
    if spec.minimum is not None and number < spec.minimum:
        raise _Refused(f"{path} must be at least {spec.minimum:g}")
    if spec.maximum is not None and number > spec.maximum:
        raise _Refused(f"{path} must be at most {spec.maximum:g}")
    return number


def _read_str(value: Any, spec: _Spec, path: str) -> str:
    if not isinstance(value, str) or not value:
        raise _Refused(f"{path} must be non-empty text, got {_type_name(value)}")
    if spec.kind == "text" and not value.strip():
        raise _Refused(f"{path} must not be blank")
    if spec.pattern is not None and spec.pattern.fullmatch(value) is None:
        raise _Refused(f"{path} must match {spec.pattern.pattern}")
    return str(value)


def _read_enum(value: Any, spec: _Spec, path: str) -> str:
    if not isinstance(value, str) or value not in spec.choices:
        raise _Refused(f"{path} must be one of {', '.join(spec.choices)}")
    return str(value)


def _read_day(value: Any, path: str) -> str:
    """A YAML date or "YYYY-MM-DD" text, as "YYYY-MM-DD"; a date with a time is refused."""
    if isinstance(value, datetime.datetime):
        raise _Refused(f"{path} must be a day (YYYY-MM-DD), not a time")
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, str) and _DAY_RE.fullmatch(value) is not None:
        try:
            return datetime.date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    raise _Refused(f"{path} must be a day written YYYY-MM-DD")


def _read_strlist(value: Any, spec: _Spec, path: str) -> tuple[str, ...]:
    if not isinstance(value, list | tuple):
        raise _Refused(f"{path} must be a list of text, got {_type_name(value)}")
    items: list[str] = []
    for index, item in enumerate(value):
        where = f"{path}[{index}]"
        if not isinstance(item, str) or not item:
            raise _Refused(f"{where} must be non-empty text, got {_type_name(item)}")
        if spec.kind == "flaglist" and _KEY_FLAG_RE.fullmatch(item.strip()) is not None:
            raise _Refused(
                f"{where}: a key on a command line would sit in this file; "
                "give the server its key outside the profile"
            )
        items.append(str(item))
    return tuple(items)


def _read_url(value: Any, path: str) -> str:
    """An absolute http or https URL with a host and no user info, query or fragment."""
    if not isinstance(value, str) or not value:
        raise _Refused(f"{path} must be an http or https URL, got {_type_name(value)}")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise _Refused(f"{path} must not contain spaces or control characters")
    try:
        parts = urlsplit(value)
        port_ok = parts.port is None or 0 < parts.port
    except ValueError:
        raise _Refused(f"{path} is not a valid URL") from None
    if parts.scheme not in ("http", "https"):
        raise _Refused(f"{path} must be an absolute http or https URL")
    if "@" in parts.netloc:
        raise _Refused(f"{path} may not carry user info (put the key in endpoint.api_key_env)")
    if not parts.hostname:
        raise _Refused(f"{path} must name a host")
    if not port_ok:
        raise _Refused(f"{path} has a port that is not valid")
    if "?" in value:
        raise _Refused(f"{path} may not carry a query")
    if "#" in value:
        raise _Refused(f"{path} may not carry a fragment")
    return str(value)


def _read_json_like(value: Any, path: str) -> Any:
    """A value that can go into a JSON request body: text, numbers, booleans, null, lists, maps."""
    if value is None or isinstance(value, bool | str):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _Refused(f"{path} must be a finite number")
        return value
    if isinstance(value, list | tuple):
        return [_read_json_like(item, f"{path}[{index}]") for index, item in enumerate(value)]
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise _Refused(f"{path} has a key that is not text")
            out[key] = _read_json_like(item, f"{path}.{key}")
        return out
    raise _Refused(f"{path} must be plain JSON data, got {_type_name(value)}")


def _read_control_values(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _Refused(f"{path} must be a mapping, got {_type_name(value)}")
    plain = _read_json_like(value, path)
    for key in plain:
        if key in _RESERVED_BODY_KEYS:
            raise _Refused(f"{path}.{key}: the request's own key {key} may not be replaced")
    return _freeze(plain)


def _read_sampling(value: Any, path: str) -> Mapping[str, float]:
    if not isinstance(value, Mapping):
        raise _Refused(f"{path} must be a mapping, got {_type_name(value)}")
    out: dict[str, float] = {}
    for key, item in value.items():
        if not isinstance(key, str) or key not in _SAMPLING_KEYS:
            raise _Refused(
                f"{path}.{key}: unknown key (allowed: {', '.join(sorted(_SAMPLING_KEYS))})"
            )
        where = f"{path}.{key}"
        if isinstance(item, bool) or not isinstance(item, int | float):
            raise _Refused(f"{where} must be a number, got {_type_name(item)}")
        if isinstance(item, float) and not math.isfinite(item):
            raise _Refused(f"{where} must be a finite number")
        out[key] = item
    return MappingProxyType(out)


def _read_value(value: Any, spec: _Spec, path: str) -> Any:
    if value is None:
        if spec.nullable:
            return None
        if spec.kind == "sampling":
            raise _Refused(f"{path} must be a mapping, got null")
        raise _Refused(f"{path} may not be null")
    kind = spec.kind
    if kind == "int":
        return _read_int(value, spec, path)
    if kind == "float":
        return _read_float(value, spec, path)
    if kind == "bool":
        if not isinstance(value, bool):
            raise _Refused(f"{path} must be true or false, got {_type_name(value)}")
        return value
    if kind in ("str", "text"):
        return _read_str(value, spec, path)
    if kind == "enum":
        return _read_enum(value, spec, path)
    if kind == "date":
        return _read_day(value, path)
    if kind in ("strlist", "flaglist"):
        return _read_strlist(value, spec, path)
    if kind == "url":
        return _read_url(value, path)
    if kind == "mapping":
        return _read_control_values(value, path)
    if kind == "sampling":
        return _read_sampling(value, path)
    raise AssertionError(f"unknown spec kind {kind}")  # pragma: no cover


def _default(spec: _Spec) -> Any:
    if spec.kind == "mapping" or spec.kind == "sampling":
        return MappingProxyType({})
    return spec.default


def _read_block(raw: Mapping[Any, Any], specs: Mapping[str, _Spec], prefix: str) -> dict[str, Any]:
    """Read the keys of one level (the top or a group); refuse an unknown or missing key."""
    for key in raw:
        if not isinstance(key, str):
            raise _Refused(f"{prefix or 'the profile'} has a key that is not text")
        if key not in specs and (prefix or key not in _GROUPS):
            raise _Refused(f"{prefix}{key}: unknown key")
    values: dict[str, Any] = {}
    for name, spec in specs.items():
        path = f"{prefix}{name}"
        if name in raw:
            values[name] = _read_value(raw[name], spec, path)
        elif spec.required:
            raise _Refused(f"{path}: required key is missing")
        else:
            values[name] = _default(spec)
    return values


def _require_for_role(profile: Profile) -> None:
    """The keys a role cannot work without (section 11.1, "Required by role")."""
    role = profile.role
    needed: list[tuple[str, Any]]
    if role == "librarian":
        needed = [
            ("endpoint.base_url", profile.endpoint.base_url),
            ("context.window_configured", profile.context.window_configured),
            ("context.evidence_budget_tokens", profile.context.evidence_budget_tokens),
            ("context.max_output_tokens", profile.context.max_output_tokens),
        ]
    elif role == "verifier" and profile.engine.name == "minicheck":
        needed = [("weights.repo", profile.weights.repo)]
    elif role == "verifier":
        needed = [
            ("endpoint.base_url", profile.endpoint.base_url),
            ("context.window_configured", profile.context.window_configured),
            ("context.max_output_tokens", profile.context.max_output_tokens),
        ]
    else:
        needed = [("endpoint.base_url", profile.endpoint.base_url)]
    for path, value in needed:
        if value is None:
            raise _Refused(f"{path}: required when role is {role}")


# ------------------------------------------------------------------ public functions


def parse_profile(data: Mapping[str, Any], *, where: str = "<profile>") -> Profile:
    """Check ``data`` (a mapping as ``yaml.safe_load`` gives it) and build a ``Profile``.

    Every key, its type and its default follow section 11.1 of the Track B
    contract. Raises ValueError, starting with ``where`` and naming the dotted
    path, for: data that is not a mapping; an unknown key at any depth (keys
    inside ``reasoning.control_values`` are free, but may not be ``model``,
    ``messages`` or ``stream``); a wrong type or value (a bool is never taken
    for a number, numbers must be finite, counts and amounts may not be
    negative, scores and rates lie from 0 to 1, and a launch or enable flag may
    not carry an API key); a missing required key, including the keys a role
    requires; a ``profile_version`` other than 1; an ``endpoint.base_url`` that
    is not an absolute http or https URL with a host, or that carries user
    info, a query or a fragment; any key named api_key, key, token, secret,
    password or authorization, or ending in _secret, _token, _password or _key
    (the table's own keys, ``api_key_env`` and ``chars_per_token``, excepted),
    at any depth; any text value starting with
    "sk-" or "Bearer ". The messages never contain a value from ``data``.

    Dates are YAML dates or "YYYY-MM-DD" text and are kept as "YYYY-MM-DD".
    Integers given for float keys become floats. Lists become tuples and
    mappings become read-only.
    """
    if not isinstance(where, str):
        raise ValueError("where must be text")
    try:
        if not isinstance(data, Mapping):
            raise _Refused(f"a profile must be a mapping, got {_type_name(data)}")
        _scan_secrets(data, "")
        version = data.get("profile_version")
        if isinstance(version, int) and not isinstance(version, bool) and version != 1:
            # Checked first: a file of another version is expected to hold other keys.
            raise _Refused(f"profile_version must be {PROFILE_VERSION}")
        top = _read_block(data, _TOP, "")
        groups: dict[str, Any] = {}
        for name, (cls, specs) in _GROUPS.items():
            raw = data.get(name, {})
            if not isinstance(raw, Mapping):
                raise _Refused(f"{name} must be a mapping, got {_type_name(raw)}")
            groups[name] = cls(**_read_block(raw, specs, f"{name}."))
        if top["profile_version"] != PROFILE_VERSION:
            raise _Refused(f"profile_version must be {PROFILE_VERSION}")
        profile = Profile(**top, **groups)
        _require_for_role(profile)
    except _Refused as exc:
        raise ValueError(f"{where}: {exc}") from None
    return profile


def _refuse_remote_path(path: str | os.PathLike[str], what: str) -> Path:
    if not isinstance(path, str | os.PathLike):
        raise ValueError(f"{what} must be a path, got {_type_name(path)}")
    text = os.fspath(path)
    if not isinstance(text, str):
        raise ValueError(f"{what} must be a text path")
    if "://" in text:
        raise ValueError(f"remote inputs are refused: {text[:80]}")
    return Path(text)


def load_profile(path: str | os.PathLike[str]) -> Profile:
    """Read one profile file (UTF-8 YAML, read with ``yaml.safe_load``) and ``parse_profile`` it.

    Error messages name the file by its name only, never its folder. Raises
    ValueError for a path holding "://", a file that cannot be read, text that
    is not UTF-8 or not YAML, and every refusal of ``parse_profile``.
    """
    file = _refuse_remote_path(path, "path")
    name = file.name
    try:
        raw = file.read_bytes()
    except OSError:
        raise ValueError(f"{name}: the profile file could not be read") from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{name}: a profile file must be UTF-8 text") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        place = f" (line {mark.line + 1}, column {mark.column + 1})" if mark is not None else ""
        raise ValueError(f"{name}: not valid YAML{place}") from None
    return parse_profile(data, where=name)


def dump_profile(profile: Profile) -> str:
    """The YAML text of ``profile``: ``yaml.safe_dump(profile.to_dict(), sort_keys=True, allow_unicode=True)``.

    Loading the text back gives an equal profile. Anything but a Profile
    raises ValueError.
    """
    if not isinstance(profile, Profile):
        raise ValueError(f"expected a Profile, got {_type_name(profile)}")
    return yaml.safe_dump(profile.to_dict(), sort_keys=True, allow_unicode=True)


def _chain(start: Profile, profiles: Mapping[str, Profile]) -> tuple[list[Profile], bool]:
    """The profiles reached by following fallbacks from ``start`` (itself excluded), and whether a cycle stopped the walk.

    An id that names no profile ends the walk without a cycle.
    """
    seen = {start.profile_id}
    reached: list[Profile] = []
    next_id = start.fallback_profile_id
    while next_id is not None:
        if next_id in seen:
            return reached, True
        seen.add(next_id)
        nxt = profiles.get(next_id)
        if nxt is None:
            return reached, False
        reached.append(nxt)
        next_id = nxt.fallback_profile_id
    return reached, False


def load_all(directory: str | os.PathLike[str] | None = None) -> dict[str, Profile]:
    """Every profile in ``directory`` (None: ``PACKAGED_PROFILES``), by profile_id, in file name order.

    Reads the files ending in ".yaml" or ".yml" in sorted name order. Raises
    ValueError for a path holding "://" or a folder that does not exist, for
    any file ``load_profile`` refuses, and, in one message naming the
    profiles, for: a profile_id that differs from its file's stem (the name
    without ".yaml" or ".yml"); a duplicate profile_id; a fallback_profile_id
    or citation.verifier_profile_id that names no loaded profile; a fallback
    cycle; a local profile whose fallback chain reaches a remote profile.
    """
    folder = PACKAGED_PROFILES if directory is None else _refuse_remote_path(directory, "directory")
    if not folder.is_dir():
        raise ValueError(f"profile folder {folder.name or folder.as_posix()} does not exist")
    files = sorted(
        (p for p in folder.iterdir() if p.is_file() and p.suffix in (".yaml", ".yml")),
        key=lambda p: p.name,
    )
    problems: list[str] = []
    profiles: dict[str, Profile] = {}
    for file in files:
        profile = load_profile(file)
        if profile.profile_id != file.stem:
            problems.append(
                f"{file.name}: profile_id {profile.profile_id} differs from the file name"
            )
        if profile.profile_id in profiles:
            problems.append(f"{file.name}: profile_id {profile.profile_id} is a duplicate")
            continue
        profiles[profile.profile_id] = profile
    cycles: set[frozenset[str]] = set()
    for profile in profiles.values():
        pid = profile.profile_id
        fallback = profile.fallback_profile_id
        if fallback is not None and fallback not in profiles:
            problems.append(f"{pid}: fallback_profile_id {fallback} names no loaded profile")
        verifier = profile.citation.verifier_profile_id
        if verifier is not None and verifier not in profiles:
            problems.append(
                f"{pid}: citation.verifier_profile_id {verifier} names no loaded profile"
            )
        reached, cycle = _chain(profile, profiles)
        if cycle:
            members = frozenset([pid, *(p.profile_id for p in reached)])
            if members not in cycles:
                cycles.add(members)
                problems.append(f"fallback cycle through {', '.join(sorted(members))}")
        if profile.location == "local":
            remote = [p.profile_id for p in reached if p.location == "remote"]
            if remote:
                problems.append(
                    f"{pid}: a local profile falls back to the remote profile {remote[0]}"
                )
    if problems:
        raise ValueError("; ".join(problems))
    return profiles


def is_local_host(host: str) -> bool:
    """True when ``host`` names this machine or the operator's own network.

    True for "localhost" and names ending in ".localhost", ".local", ".lan",
    ".internal" or ".home.arpa"; for single-label names (no dot); and for IP
    literals that ``ipaddress`` calls loopback, private or link-local (IPv6
    may come in brackets, and an IPv4-mapped IPv6 address is read as its IPv4
    address). Case and one trailing dot are ignored. Everything else is False,
    including the empty string and a name with characters no host name has.
    Anything but text raises ValueError.
    """
    if not isinstance(host, str):
        raise ValueError(f"host must be text, got {_type_name(host)}")
    name = host.strip().lower()
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    if name.endswith("."):
        name = name[:-1]
    if not name:
        return False
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        address = None
    if address is not None:
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        return bool(address.is_loopback or address.is_private or address.is_link_local)
    if re.fullmatch(r"[a-z0-9_-]+(\.[a-z0-9_-]+)*", name) is None:
        return False
    if name == "localhost" or name.endswith((".localhost", ".local", ".lan", ".internal")):
        return True
    if name.endswith(".home.arpa"):
        return True
    return "." not in name


def _check_today(today: str | None) -> None:
    if today is None:
        return
    if not isinstance(today, str) or _DAY_RE.fullmatch(today) is None:
        raise ValueError("today must be a day written YYYY-MM-DD")
    try:
        datetime.date.fromisoformat(today)
    except ValueError:
        raise ValueError("today must be a day written YYYY-MM-DD") from None


def _check_profile(profile: Any) -> Profile:
    if not isinstance(profile, Profile):
        raise ValueError(f"expected a Profile, got {_type_name(profile)}")
    return profile


def check_fit(profile: Profile, mode: str, *, today: str | None = None) -> list[Problem]:
    """Why ``profile`` may not be used in ``mode``; an empty list when it may.

    Problems come in ``PROBLEM_CODES`` order:

    - remote_in_shared_mode: a remote profile in a mode that allows no remote model;
    - remote_not_opted_in: remote, and remote.allow_remote_evidence is false;
    - remote_terms_unchecked: remote, and remote.provider_terms_checked_on is null;
    - remote_retention: remote, and remote.provider_no_retention is false;
    - remote_endpoint_insecure: remote, and endpoint.base_url is set and not https;
    - local_endpoint_not_local: local, and the base_url host is not ``is_local_host``;
    - window_too_small: a librarian whose window_configured is less than
      evidence_budget_tokens + reasoning_reserve_tokens + max_output_tokens +
      ``PREFIX_RESERVE_TOKENS``;
    - compaction_above_window: compaction_trigger_tokens > window_configured;
    - measured_context_too_small: effective_measured < evidence_budget_tokens +
      ``PREFIX_RESERVE_TOKENS``;
    - evidence_only_required: shared mode and policy.answer_from_evidence_only false;
    - endpoint_retired: ``today`` given and endpoint.retirement_date on or before it.

    A comparison fires only when every number it names is set: a null operand
    never produces a problem and never raises. An unknown mode, a ``today``
    that is not "YYYY-MM-DD", or a ``profile`` that is not a Profile raise
    ValueError.
    """
    _check_profile(profile)
    caps = _mode.capabilities(mode)
    _check_today(today)
    problems: list[Problem] = []
    remote = profile.location == "remote"
    ctx = profile.context
    base_url = profile.endpoint.base_url
    parts = urlsplit(base_url) if base_url is not None else None

    if remote and not caps.remote_models:
        problems.append(
            Problem("remote_in_shared_mode", f"a remote model is not allowed in {mode} mode")
        )
    if remote and not profile.remote.allow_remote_evidence:
        problems.append(
            Problem(
                "remote_not_opted_in",
                "the operator has not opted in to sending evidence to a remote model "
                "(remote.allow_remote_evidence)",
            )
        )
    if remote and profile.remote.provider_terms_checked_on is None:
        problems.append(
            Problem(
                "remote_terms_unchecked",
                "the provider's terms were never checked (remote.provider_terms_checked_on)",
            )
        )
    if remote and not profile.remote.provider_no_retention:
        problems.append(
            Problem(
                "remote_retention",
                "the provider does not promise to keep nothing it is sent "
                "(remote.provider_no_retention)",
            )
        )
    if remote and parts is not None and parts.scheme != "https":
        problems.append(
            Problem("remote_endpoint_insecure", "a remote endpoint must be reached over https")
        )
    if not remote and parts is not None and not is_local_host(parts.hostname or ""):
        problems.append(
            Problem(
                "local_endpoint_not_local",
                "a local profile's endpoint must be on this machine or the operator's network",
            )
        )
    budget = ctx.evidence_budget_tokens
    window = ctx.window_configured
    if (
        profile.role == "librarian"
        and window is not None
        and budget is not None
        and ctx.max_output_tokens is not None
    ):
        need = budget + ctx.reasoning_reserve_tokens + ctx.max_output_tokens + PREFIX_RESERVE_TOKENS
        if window < need:
            problems.append(
                Problem(
                    "window_too_small",
                    f"context.window_configured {window} is less than evidence, reasoning, "
                    f"output and prefix reserves together ({need})",
                )
            )
    if ctx.compaction_trigger_tokens is not None and window is not None:
        if ctx.compaction_trigger_tokens > window:
            problems.append(
                Problem(
                    "compaction_above_window",
                    f"context.compaction_trigger_tokens {ctx.compaction_trigger_tokens} is "
                    f"above context.window_configured {window}",
                )
            )
    if ctx.effective_measured is not None and budget is not None:
        need = budget + PREFIX_RESERVE_TOKENS
        if ctx.effective_measured < need:
            problems.append(
                Problem(
                    "measured_context_too_small",
                    f"context.effective_measured {ctx.effective_measured} is less than the "
                    f"evidence budget plus the prefix reserve ({need})",
                )
            )
    if mode == _mode.SHARED and not profile.policy.answer_from_evidence_only:
        problems.append(
            Problem(
                "evidence_only_required",
                "shared mode requires policy.answer_from_evidence_only",
            )
        )
    retired = profile.endpoint.retirement_date
    if today is not None and retired is not None and retired <= today:
        problems.append(Problem("endpoint_retired", f"the endpoint was retired on {retired}"))
    return problems


def resolve_fallback(
    profile: Profile,
    profiles: Mapping[str, Profile],
    mode: str,
    *,
    is_up: Callable[[Profile], bool] | None = None,
    today: str | None = None,
) -> Profile | None:
    """The first usable profile down ``profile``'s fallback chain, or None for the extractive answer.

    Follows fallback_profile_id from the profile's own fallback onward
    (``profile`` itself is never returned). Remote profiles are skipped when
    ``profile`` is local, and the walk goes on through their own fallbacks.
    The answer is the first profile with no ``check_fit`` problem in ``mode``
    (``today`` passed through) for which ``is_up``, when given, returns true.
    The walk stops at a profile seen before, so a cycle ends it. Raises
    ValueError for a fallback id that names no profile in ``profiles``, an
    unknown mode, a bad ``today``, or a ``profile`` that is not a Profile.
    """
    _check_profile(profile)
    _mode.capabilities(mode)
    _check_today(today)
    if not isinstance(profiles, Mapping):
        raise ValueError("profiles must be a mapping of profile_id to Profile")
    start_local = profile.location == "local"
    seen = {profile.profile_id}
    next_id = profile.fallback_profile_id
    while next_id is not None:
        if next_id in seen:
            return None
        seen.add(next_id)
        candidate = profiles.get(next_id)
        if candidate is None:
            raise ValueError(f"fallback_profile_id {next_id} names no profile")
        _check_profile(candidate)
        skip = start_local and candidate.location == "remote"
        if not skip and not check_fit(candidate, mode, today=today):
            if is_up is None or is_up(candidate):
                return candidate
        next_id = candidate.fallback_profile_id
    return None
