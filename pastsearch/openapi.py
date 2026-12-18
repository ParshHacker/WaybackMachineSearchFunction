"""The OpenAPI 3.1 document of the HTTP API, generated from the tool registry.

Every tool route is described from the same ``ToolSpec`` the HTTP API, the MCP
server and the documentation use, so the document cannot drift from what the
server accepts: the POST body schema of a tool is its parameter schema, and
its GET parameters are that schema's properties, in order. The fixed routes
(health, this document, the exclusion ledger's version and the two
OpenAI-compatible routes) are written out here.

``build_openapi`` returns a fresh, plain, JSON-serialisable dict each call.
The MCP endpoint and the files of the companion page are not part of the
document.

This module sends no request, reads no file and imports no web framework.
"""

from __future__ import annotations

import copy
import types
from collections.abc import Mapping
from typing import Any

from pastsearch import __version__, envelope
from pastsearch.tools import FETCH_STEPS, ToolRegistry, ToolSpec

__all__ = [
    "COMPONENT_SCHEMAS",
    "FIXED_PATHS",
    "OPENAPI_VERSION",
    "build_openapi",
]

OPENAPI_VERSION = "3.1.0"
FIXED_PATHS: tuple[str, ...] = (
    "/healthz",
    "/v1/openapi.json",
    "/v1/tombstones/version",
    "/v1/models",
    "/v1/chat/completions",
)

# These tuples repeat values of modules this file does not import (the import table of the
# serving layer keeps it to tools and envelope); tests/test_openapi.py holds each one equal to
# the code's own tuple.
_MODES: tuple[str, ...] = ("shared", "local")
_LANE_STATUSES: tuple[str, ...] = (
    "searched",
    "skipped_offline",
    "skipped_budget",
    "skipped_cap",
    "not_enabled",
    "not_ingested",
    "timeout",
    "error",
    "upstream_cooldown",
    "rate_limited",
)
# What a lane or a fetch step can do before anything is asked (the coverage tool), as distinct
# from _LANE_STATUSES, which say what happened to a lane in one answer.
_PLAN_STATUSES: tuple[str, ...] = ("ready", "not_enabled", "not_ingested")
_DATE_BASES: tuple[str, ...] = ("dateline", "capture", "bookmark", "unknown")
_PERIOD_LABELS: tuple[str, ...] = ("P1", "P2", "E", "P3", "B", "L", "U")
_VOICE_KINDS: tuple[str, ...] = ("personal", "organisation", "media", "unknown")
_TRAIL_KINDS: tuple[str, ...] = ("outlink", "blogroll", "same_voice", "co_tagged")
_CHAT_ROLES: tuple[str, ...] = ("system", "developer", "user", "assistant", "tool")
_MAX_CHAT_MESSAGES = 200

_SUMMARY = "Ask the web's past by topic: dated pointers to archived pages."
_DESCRIPTION = (
    "pastsearch answers questions about a past period with pointers to archived pages: each "
    "result carries its capture time, the date the page gives itself, a period label and a "
    "Wayback Machine link. Every /v1 tool route returns the same envelope (ok, data, error, "
    "coverage, warnings, request, api, version), and the HTTP status of an error follows "
    "error.kind. A server runs in shared mode or in local mode: shared mode returns pointers "
    "and short quotes only and never fetches the live web, and local mode is for the operator's "
    "own machine. A token is optional unless the server requires one; send it as a bearer "
    "token. The same tools are served to AI clients over the Model Context Protocol at /mcp, "
    "and a companion page for people is served at /. Coverage is part of every answer: it "
    "lists each source searched or skipped and why, and an empty answer means not found in the "
    "sources searched, never that something did not exist."
)
_BEARER_DESCRIPTION = (
    "A token the operator issued (pastsearch token create), or the operator's own token. "
    "Optional unless the server requires one."
)
_SUCCESS_DESCRIPTION = "Success: the envelope, with data as below."
_ERROR_DESCRIPTION = (
    "Error: the envelope with ok false. The HTTP status follows error.kind: 400 bad_request, "
    "401 unauthorized, 403 forbidden_mode, 404 not_found, 429 rate_limited, "
    "upstream_rate_limited, cap_exceeded or budget_exhausted, 451 excluded, 500 internal, 503 "
    "offline or archive_busy, 504 timeout."
)
_RETRY_AFTER_DESCRIPTION = "Seconds to wait, sent when error.retry_after_s is set."
_STREAM_DESCRIPTION = "Server-sent events: chat.completion.chunk objects, then [DONE]."
_MODES_BOTH = "Modes: shared and local."
_MODES_ONE = "{mode} mode only. In {other} mode this route answers 403 forbidden_mode."

# ------------------------------------------------------------ schema helpers

_STRING: dict[str, Any] = {"type": "string"}
_INTEGER: dict[str, Any] = {"type": "integer"}
_NUMBER: dict[str, Any] = {"type": "number"}
_BOOLEAN: dict[str, Any] = {"type": "boolean"}
_OBJECT: dict[str, Any] = {"type": "object"}
_STRING_OR_NULL: dict[str, Any] = {"type": ["string", "null"]}
_INTEGER_OR_NULL: dict[str, Any] = {"type": ["integer", "null"]}
_NUMBER_OR_NULL: dict[str, Any] = {"type": ["number", "null"]}
_OBJECT_OR_NULL: dict[str, Any] = {"type": ["object", "null"]}
_NULL: dict[str, Any] = {"type": "null"}


def _ref(name: str) -> dict[str, Any]:
    return {"$ref": f"#/components/schemas/{name}"}


def _or_null(schema: Mapping[str, Any]) -> dict[str, Any]:
    return {"anyOf": [dict(schema), {"type": "null"}]}


def _enum(values: tuple[str, ...]) -> dict[str, Any]:
    return {"type": "string", "enum": list(values)}


def _list(items: Mapping[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": dict(items)}


def _obj(
    properties: Mapping[str, Mapping[str, Any]],
    *,
    required: tuple[str, ...] | None = None,
    additional: bool = True,
    description: str | None = None,
) -> dict[str, Any]:
    """An object schema listing ``properties``. ``required`` None means every property."""
    schema: dict[str, Any] = {"type": "object"}
    if description is not None:
        schema["description"] = description
    schema["properties"] = {name: copy.deepcopy(dict(prop)) for name, prop in properties.items()}
    schema["required"] = list(properties) if required is None else list(required)
    schema["additionalProperties"] = additional
    return schema


# ------------------------------------------------------- component schemas

_PAGE_PROPERTIES: dict[str, dict[str, Any]] = {
    "url": _STRING,
    "host": _STRING,
    "title": _STRING_OR_NULL,
    "snippet": _STRING_OR_NULL,
    "source": _STRING,
    "capture_ts": _STRING_OR_NULL,
    "dateline": _STRING_OR_NULL,
    "date_basis": _enum(_DATE_BASES),
    "replay_url": _STRING_OR_NULL,
    "digest": _STRING_OR_NULL,
    "n_users": _INTEGER_OR_NULL,
    "relevance": _NUMBER_OR_NULL,
    "lanes": _list(_STRING),
}
_HIT_PROPERTIES: dict[str, dict[str, Any]] = {
    **_PAGE_PROPERTIES,
    "lane": _STRING,
    "score": _NUMBER,
    "evidence_date": _STRING_OR_NULL,
    "evidence_basis": _STRING_OR_NULL,
    "evidence_count": _INTEGER,
    "label": _enum(_PERIOD_LABELS),
    "voice": _STRING,
    "hit_id": _STRING,
    "extra": _OBJECT,
}
_QUOTE_PROPERTIES: dict[str, dict[str, Any]] = {
    "n": _INTEGER,
    "hit_id": _STRING,
    "page_id": _INTEGER_OR_NULL,
    "url": _STRING,
    "text": _STRING_OR_NULL,
    "start": _INTEGER_OR_NULL,
    "end": _INTEGER_OR_NULL,
    "label": _enum(_PERIOD_LABELS),
    "voice": _STRING,
    "voice_basis": _STRING,
    "dateline": _STRING_OR_NULL,
    "capture_ts": _STRING_OR_NULL,
    "date_basis": _enum(_DATE_BASES),
    "replay_url": _STRING_OR_NULL,
    "note": _STRING,
}
_LANE_ENTRY = _obj(
    {
        "status": _enum(_LANE_STATUSES),
        "reason": _STRING,
        "hits": _INTEGER_OR_NULL,
        "ms": _INTEGER_OR_NULL,
        "window": _OBJECT_OR_NULL,
        "retry_after_s": _INTEGER_OR_NULL,
    }
)
_STATUS_LINE = _obj({"name": _STRING, "status": _enum(_PLAN_STATUSES), "reason": _STRING})
_USAGE = _obj({"prompt_tokens": _INTEGER, "completion_tokens": _INTEGER, "total_tokens": _INTEGER})
_CHAT_CONTENT: dict[str, Any] = {
    "anyOf": [
        {"type": "string"},
        {"type": "null"},
        _list(_obj({"type": {"const": "text"}, "text": _STRING})),
    ]
}


def _component_schemas() -> dict[str, dict[str, Any]]:
    schemas: dict[str, dict[str, Any]] = {}
    schemas["Envelope"] = _obj(
        {
            "ok": _BOOLEAN,
            "data": {},
            "error": _or_null(_ref("Error")),
            "coverage": _or_null(_ref("Coverage")),
            "warnings": _list(_STRING),
            "request": _OBJECT_OR_NULL,
            "api": {"const": envelope.API_VERSION},
            "version": _STRING,
        },
        additional=False,
        description=(
            "What every tool route returns. data is set on success and error on failure; "
            "coverage says which sources were searched or skipped and why."
        ),
    )
    schemas["Error"] = _obj(
        {
            "kind": _enum(tuple(envelope.ERROR_KINDS)),
            "message": _STRING,
            "retry_after_s": _INTEGER_OR_NULL,
        },
        additional=False,
        description="Why a request failed. Programs read kind; message is for people.",
    )
    schemas["Coverage"] = _obj(
        {
            "lanes": {"type": "object", "additionalProperties": _LANE_ENTRY},
            "hits": _INTEGER,
            "window": _or_null(_ref("Window")),
            "remote": _OBJECT_OR_NULL,
            "exclusions": _OBJECT_OR_NULL,
            "evidence_thin": _BOOLEAN,
            "notes": _list(_obj({"kind": _STRING, "text": _STRING})),
            "calls": _list(_OBJECT),
        },
        description="Each source searched or skipped, with the reason, for one answer.",
    )
    schemas["Window"] = _obj({"from": _STRING_OR_NULL, "to": _STRING_OR_NULL})
    schemas["Page"] = _obj(_PAGE_PROPERTIES, description="A pointer to one archived page.")
    schemas["Hit"] = _obj(
        _HIT_PROPERTIES, description="One search result: a page, its lane and its period label."
    )
    schemas["Voice"] = _obj(
        {"voice": _STRING, "kind": _enum(_VOICE_KINDS), "hits": _INTEGER, "labels": _OBJECT}
    )
    schemas["Bucket"] = _obj({"start": _STRING, "total": _INTEGER, "counts": _OBJECT})
    schemas["DeadPage"] = _obj({"url": _STRING, "status": {}, "reason": _STRING_OR_NULL})
    schemas["ArchivedCopy"] = _obj(
        {"url": _STRING, "capture_ts": _STRING_OR_NULL, "replay_url": _STRING_OR_NULL}
    )
    schemas["Version"] = _obj(
        {
            "digest": _STRING_OR_NULL,
            "first_ts": _STRING,
            "last_ts": _STRING,
            "captures": _INTEGER,
            "statuscode": _STRING_OR_NULL,
            "length": _INTEGER_OR_NULL,
            "replay_url": _STRING,
        }
    )
    schemas["CdxRow"] = _obj(
        {
            "urlkey": _STRING,
            "timestamp": _STRING,
            "original": _STRING,
            "mimetype": _STRING_OR_NULL,
            "statuscode": _STRING_OR_NULL,
            "digest": _STRING_OR_NULL,
            "length": _INTEGER_OR_NULL,
            "capture_ts": _STRING,
        }
    )
    schemas["Trail"] = _obj(
        {
            "kind": _enum(_TRAIL_KINDS),
            "url": _STRING,
            "hit_id": _STRING_OR_NULL,
            "note": _STRING,
        }
    )
    schemas["Quote"] = _obj(
        _QUOTE_PROPERTIES, description="One citation: exact text of a stored capture."
    )
    schemas["Answer"] = _obj(
        {
            "question": _STRING,
            "window": _ref("Window"),
            "mode": _enum(_MODES),
            "opening": _STRING_OR_NULL,
            "period": _list(_ref("Quote")),
            "later_copies": _list(_ref("Quote")),
            "notes": _list(_STRING),
            "coverage": _ref("Coverage"),
        }
    )
    schemas["Report"] = _obj(
        {
            "ok": _BOOLEAN,
            "errors": _list(_obj({"rule": _STRING, "n": _INTEGER_OR_NULL, "message": _STRING})),
            "dropped": _list(_INTEGER),
        }
    )
    # One data shape per tool.
    schemas["SearchPastData"] = _obj(
        {
            "answer_id": _STRING,
            "query": _STRING,
            "window": _ref("Window"),
            "hits": _list(_ref("Hit")),
            "voices": _list(_ref("Voice")),
            "timeline": _list(_ref("Bucket")),
            "dead_pages": _list(_ref("DeadPage")),
            "archived_of_dead": _list(_ref("ArchivedCopy")),
        }
    )
    schemas["SearchData"] = _obj(
        {"answer_id": _STRING, "query": _STRING, "hits": _list(_ref("Hit"))}
    )
    schemas["FetchData"] = _obj(
        {
            "page": _ref("Page"),
            "text": _STRING,
            "fetched_via": _enum(FETCH_STEPS),
            "truncated": _BOOLEAN,
            "label": _enum(_PERIOD_LABELS),
            "notes": _list(_STRING),
            "page_id": _INTEGER_OR_NULL,
        }
    )
    schemas["HistoryData"] = _obj(
        {"url": _STRING, "window": _ref("Window"), "versions": _list(_ref("Version"))}
    )
    schemas["HostAsOfData"] = _obj(
        {
            "host": _STRING,
            "window": _ref("Window"),
            "captures": _list(_ref("CdxRow")),
            "complete": _BOOLEAN,
        }
    )
    schemas["TimelineData"] = _obj(
        {
            "query": _STRING,
            "window": _ref("Window"),
            "grain": _enum(("year", "month")),
            "buckets": _list(_ref("Bucket")),
        }
    )
    schemas["TrailsData"] = _obj(
        {"answer_id": _STRING, "hit_id": _STRING, "trails": _list(_ref("Trail"))}
    )
    schemas["AnswerPastData"] = _obj(
        {"answer": _ref("Answer"), "text": _STRING, "validation": _ref("Report")}
    )
    schemas["VerifyData"] = _obj({"report": _ref("Report")})
    schemas["CoverageData"] = _obj(
        {
            "mode": _enum(_MODES),
            "capabilities": {"type": "object", "additionalProperties": _BOOLEAN},
            "lanes": _list(
                _obj(
                    {
                        "name": _STRING,
                        "status": _enum(_PLAN_STATUSES),
                        "reason": _STRING,
                        "remote": {"type": ["boolean", "null"]},
                    }
                )
            ),
            "fetch_steps": _list(_STATUS_LINE),
            "sources": _list(
                _obj(
                    {
                        "id": _STRING,
                        "name": _STRING,
                        "licence": _STRING,
                        "licence_url": _STRING_OR_NULL,
                        "redistributable": _STRING,
                        "commercial_ok": _STRING,
                        "serve_shared": _BOOLEAN,
                        "terms_checked_on": _STRING_OR_NULL,
                    }
                )
            ),
            "budgets": _obj(
                {
                    "per_answer_cap": _INTEGER,
                    "wayback_requests_left_today": _INTEGER,
                    "cdx_rows_left_today": _INTEGER,
                    "fetches_left_today": _INTEGER,
                    "lane_requests_left_today": _OBJECT,
                    "holds": _OBJECT,
                    "offline": _BOOLEAN,
                }
            ),
            "exclusions": _obj({"version": _STRING, "freshness": _OBJECT}),
            "questions_kept_days": _INTEGER,
            "tools": _list(_STRING),
            "notice": _STRING_OR_NULL,
            "examples": _list(
                _obj(
                    {
                        "query": _STRING_OR_NULL,
                        "date_from": _STRING_OR_NULL,
                        "date_to": _STRING_OR_NULL,
                    }
                )
            ),
        }
    )
    # The OpenAI-compatible routes.
    schemas["ChatCompletionRequest"] = _obj(
        {
            "model": _STRING,
            "messages": {
                "type": "array",
                "minItems": 1,
                "maxItems": _MAX_CHAT_MESSAGES,
                "items": _obj(
                    {"role": _enum(_CHAT_ROLES), "content": _CHAT_CONTENT}, required=("role",)
                ),
            },
            "stream": {"type": ["boolean", "null"]},
            "stream_options": _or_null(
                _obj({"include_usage": _BOOLEAN}, required=(), additional=False)
            ),
            "pastsearch": _or_null(
                _obj(
                    {
                        "date_from": _STRING_OR_NULL,
                        "date_to": _STRING_OR_NULL,
                        "limit": _INTEGER,
                    },
                    required=(),
                    additional=False,
                    description=(
                        "The period of the question and the most stored pages to quote from, "
                        "as the answer_past tool takes them. The question text is never read "
                        "for dates."
                    ),
                )
            ),
        },
        required=("model", "messages"),
        description=(
            "A chat request in the OpenAI form. The last message must come from the user and "
            "is the question. Sampling settings are accepted and ignored."
        ),
    )
    schemas["ChatCompletion"] = _obj(
        {
            "id": _STRING,
            "object": {"const": "chat.completion"},
            "created": _INTEGER,
            "model": _STRING,
            "choices": _list(
                _obj(
                    {
                        "index": _INTEGER,
                        "message": _obj({"role": {"const": "assistant"}, "content": _STRING}),
                        "logprobs": _NULL,
                        "finish_reason": _STRING,
                    }
                )
            ),
            "usage": _USAGE,
            "x_pastsearch": _ref("Envelope"),
        }
    )
    schemas["ChatCompletionChunk"] = _obj(
        {
            "id": _STRING,
            "object": {"const": "chat.completion.chunk"},
            "created": _INTEGER,
            "model": _STRING,
            "choices": _list(
                _obj(
                    {
                        "index": _INTEGER,
                        "delta": _obj({"role": _STRING, "content": _STRING}, required=()),
                        "logprobs": _NULL,
                        "finish_reason": _STRING_OR_NULL,
                    }
                )
            ),
            "usage": _USAGE,
            "x_pastsearch": _ref("Envelope"),
        },
        required=("id", "object", "created", "model", "choices"),
    )
    schemas["ModelList"] = _obj(
        {
            "object": {"const": "list"},
            "data": _list(
                _obj(
                    {
                        "id": _STRING,
                        "object": {"const": "model"},
                        "created": _INTEGER,
                        "owned_by": _STRING,
                    }
                )
            ),
        }
    )
    schemas["OpenAIError"] = _obj(
        {
            "error": _obj({"message": _STRING, "type": _STRING, "param": _NULL, "code": _STRING}),
            "x_pastsearch": _ref("Envelope"),
        }
    )
    return schemas


COMPONENT_SCHEMAS: Mapping[str, Mapping[str, Any]] = types.MappingProxyType(_component_schemas())


# ------------------------------------------------------------------ the paths


def _json(schema: Mapping[str, Any]) -> dict[str, Any]:
    return {"application/json": {"schema": copy.deepcopy(dict(schema))}}


def _envelope_with(data_schema: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "allOf": [
            _ref("Envelope"),
            {"type": "object", "properties": {"data": copy.deepcopy(dict(data_schema))}},
        ]
    }


def _error_response() -> dict[str, Any]:
    return {
        "description": _ERROR_DESCRIPTION,
        "headers": {
            "Retry-After": {
                "description": _RETRY_AFTER_DESCRIPTION,
                "schema": {"type": "integer"},
            }
        },
        "content": _json(_ref("Envelope")),
    }


def _envelope_responses(data_schema: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "200": {
            "description": _SUCCESS_DESCRIPTION,
            "content": _json(_envelope_with(data_schema)),
        },
        "default": _error_response(),
    }


def _modes_line(spec: ToolSpec) -> str:
    if spec.modes >= set(_MODES):
        return _MODES_BOTH
    only = next(mode for mode in _MODES if mode in spec.modes)
    other = next(mode for mode in _MODES if mode != only)
    return _MODES_ONE.format(mode=only.capitalize(), other=other)


def _query_parameter(name: str, prop: Mapping[str, Any], required: bool) -> dict[str, Any]:
    schema = copy.deepcopy({key: value for key, value in prop.items() if key != "description"})
    declared = schema.get("type")
    if isinstance(declared, list):
        kept = [item for item in declared if item != "null"]
        schema["type"] = kept[0] if len(kept) == 1 else kept
    parameter: dict[str, Any] = {
        "name": name,
        "in": "query",
        "required": required,
        "description": prop.get("description", ""),
        "schema": schema,
    }
    if schema.get("type") == "array":
        parameter["style"] = "form"
        parameter["explode"] = False
    return parameter


def _tool_path(spec: ToolSpec) -> dict[str, Any]:
    parameters = spec.parameters
    required = list(parameters.get("required", ()))
    description = f"{spec.description}\n\n{_modes_line(spec)}"
    item: dict[str, Any] = {}
    if "GET" in spec.http_methods:
        item["get"] = {
            "operationId": spec.name,
            "summary": spec.title,
            "description": description,
            "tags": ["tools"],
            "parameters": [
                _query_parameter(name, prop, name in required)
                for name, prop in parameters["properties"].items()
            ],
            "responses": _envelope_responses(spec.data_schema),
        }
    if "POST" in spec.http_methods:
        item["post"] = {
            "operationId": f"{spec.name}_post",
            "summary": spec.title,
            "description": description,
            "tags": ["tools"],
            "requestBody": {
                "required": bool(required),
                "content": _json(parameters),
            },
            "responses": _envelope_responses(spec.data_schema),
        }
    return item


def _openai_error_response() -> dict[str, Any]:
    return {
        "description": (
            "Error in the OpenAI form; x_pastsearch carries the envelope. The HTTP status "
            "follows the envelope's error.kind."
        ),
        "headers": {
            "Retry-After": {
                "description": _RETRY_AFTER_DESCRIPTION,
                "schema": {"type": "integer"},
            }
        },
        "content": _json(_ref("OpenAIError")),
    }


def _fixed_paths() -> dict[str, dict[str, Any]]:
    return {
        "/healthz": {
            "get": {
                "operationId": "healthz",
                "summary": "Whether the server is up",
                "description": "Answers without a token and makes no request to any archive.",
                "tags": ["service"],
                "security": [],
                "responses": {
                    "200": {
                        "description": _SUCCESS_DESCRIPTION,
                        "content": _json(
                            _envelope_with(
                                {
                                    "type": "object",
                                    "properties": {"status": {"const": "ok"}},
                                    "required": ["status"],
                                }
                            )
                        ),
                    }
                },
            }
        },
        "/v1/openapi.json": {
            "get": {
                "operationId": "openapi",
                "summary": "This document",
                "description": "The OpenAPI 3.1 description of this HTTP API.",
                "tags": ["service"],
                "security": [],
                "responses": {
                    "200": {
                        "description": "The OpenAPI document.",
                        "content": _json({"type": "object"}),
                    }
                },
            }
        },
        "/v1/tombstones/version": {
            "get": {
                "operationId": "tombstones_version",
                "summary": "The exclusion ledger's version",
                "description": (
                    "The version of the exclusion ledger and how fresh it is, so that a copy "
                    "of this install's answers can be checked against later exclusions."
                ),
                "tags": ["service"],
                "responses": _envelope_responses(
                    {
                        "type": "object",
                        "properties": {"version": {"type": "string"}, "freshness": _OBJECT},
                        "required": ["version", "freshness"],
                    }
                ),
            }
        },
        "/v1/models": {
            "get": {
                "operationId": "list_models",
                "summary": "The models of the OpenAI-compatible endpoint",
                "description": "The model ids this server answers chat requests for, in its mode.",
                "tags": ["openai"],
                "responses": {
                    "200": {
                        "description": "The list of models.",
                        "content": _json(_ref("ModelList")),
                    },
                    "default": _openai_error_response(),
                },
            }
        },
        "/v1/chat/completions": {
            "post": {
                "operationId": "chat_completions",
                "summary": "Answer a question in the OpenAI chat form",
                "description": (
                    "Answers the last user message from the period given in the pastsearch "
                    "field, with exact quotes and their links. The answer is complete before "
                    "the first byte is sent; with stream true it is sent as server-sent events."
                ),
                "tags": ["openai"],
                "requestBody": {
                    "required": True,
                    "content": _json(_ref("ChatCompletionRequest")),
                },
                "responses": {
                    "200": {
                        "description": "The answer, whole or as a stream.",
                        "content": {
                            **_json(_ref("ChatCompletion")),
                            "text/event-stream": {
                                "schema": {"type": "string", "description": _STREAM_DESCRIPTION}
                            },
                        },
                    },
                    "default": _openai_error_response(),
                },
            }
        },
    }


def build_openapi(registry: ToolRegistry | None = None) -> dict[str, Any]:
    """The OpenAPI 3.1 document of the HTTP API (not ``/mcp``, not the companion files).

    A fresh dict each call, made of plain JSON types; the same registry gives an equal
    document. ``registry`` None means ``ToolRegistry()``, the ten tools. Raises ``ValueError``
    when ``registry`` is neither None nor a ``ToolRegistry``.
    """
    if registry is None:
        registry = ToolRegistry()
    if not isinstance(registry, ToolRegistry):
        raise ValueError("registry must be a ToolRegistry or None")
    paths: dict[str, Any] = {}
    fixed = _fixed_paths()
    for path in ("/healthz", "/v1/openapi.json"):
        paths[path] = fixed[path]
    for name in registry.names():
        paths[f"/v1/{name}"] = _tool_path(registry.spec(name))
    for path in FIXED_PATHS:
        paths.setdefault(path, fixed[path])
    return {
        "openapi": OPENAPI_VERSION,
        "info": {
            "title": "pastsearch",
            "version": __version__,
            "summary": _SUMMARY,
            "description": _DESCRIPTION,
            "license": {"name": "Apache-2.0", "identifier": "Apache-2.0"},
        },
        "servers": [{"url": "/"}],
        "security": [{}, {"bearer": []}],
        "paths": paths,
        "components": {
            "schemas": copy.deepcopy(dict(COMPONENT_SCHEMAS)),
            "securitySchemes": {
                "bearer": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": _BEARER_DESCRIPTION,
                }
            },
        },
    }
