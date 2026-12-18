"""Tests of pastsearch/openapi.py: the OpenAPI document of the HTTP API.

The document is generated from the tool registry, so these tests hold it to the registry
(operations, parameters, bodies) and to the code's own tuples (error kinds, statuses,
labels). The tests at the end check that the document tells the truth about the data: every
envelope a tool returns, from the stand-ins and from the real functions over a temporary
store, fits the schema the document gives for that tool's route.

The comparison of the document with the live routes is in tests/test_api.py.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

import pastsearch
from pastsearch import (
    config,
    coverage,
    dating,
    envelope,
    lanes,
    models,
    openapi,
    tools,
    trails,
    voice,
)
from pastsearch.answer_extractive import Answer, Quote
from pastsearch.fetch import FETCH_STEPS
from tests.test_tools import Real
from tests.trackc_standins import Plan, Rig, make_rig

URL = "https://www.example.com/zebra-2005.html"
HTTP_VERBS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")


@pytest.fixture
def document() -> dict[str, Any]:
    return openapi.build_openapi()


def operations(document: Mapping[str, Any]) -> Iterator[tuple[str, str, dict[str, Any]]]:
    """(path, verb, operation) for every operation of the document."""
    for path, item in document["paths"].items():
        for verb, operation in item.items():
            assert verb in HTTP_VERBS, f"{path} has the unknown key {verb}"
            yield path, verb, operation


def refs(value: Any) -> Iterator[str]:
    """Every ``$ref`` anywhere under ``value``."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            if key == "$ref":
                yield item
            else:
                yield from refs(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from refs(item)


# -------------------------------------------- a checker for the schema subset


def _is(value: Any, name: str) -> bool:
    if name == "string":
        return isinstance(value, str)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "array":
        return isinstance(value, list)
    if name == "object":
        return isinstance(value, dict)
    if name == "null":
        return value is None
    raise AssertionError(f"the document uses the unknown type {name!r}")


KEYWORDS = {
    "$ref",
    "allOf",
    "anyOf",
    "type",
    "enum",
    "const",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "minItems",
    "maxItems",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "pattern",
    "uniqueItems",
    "default",
    "description",
}


def problems(
    value: Any, schema: Mapping[str, Any], document: Mapping[str, Any], at: str
) -> list[str]:
    """Why ``value`` does not fit ``schema`` (the keywords the document uses); [] when it fits."""
    unknown = set(schema) - KEYWORDS
    assert not unknown, f"the checker does not know {sorted(unknown)} at {at}"
    found: list[str] = []
    if "$ref" in schema:
        prefix = "#/components/schemas/"
        assert schema["$ref"].startswith(prefix)
        target = document["components"]["schemas"][schema["$ref"][len(prefix) :]]
        return problems(value, target, document, at)
    for part in schema.get("allOf", ()):
        found += problems(value, part, document, at)
    if "anyOf" in schema and all(problems(value, part, document, at) for part in schema["anyOf"]):
        found.append(f"{at}: fits none of the alternatives")
    if "type" in schema:
        names = [schema["type"]] if isinstance(schema["type"], str) else list(schema["type"])
        if not any(_is(value, name) for name in names):
            return [*found, f"{at}: {type(value).__name__} is not {' or '.join(names)}"]
    if "enum" in schema and value not in schema["enum"]:
        found.append(f"{at}: {value!r} is not one of {schema['enum']}")
    if "const" in schema and value != schema["const"]:
        found.append(f"{at}: {value!r} is not {schema['const']!r}")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for key in schema.get("required", ()):
            if key not in value:
                found.append(f"{at}: lacks {key}")
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            if key in properties:
                found += problems(item, properties[key], document, f"{at}.{key}")
            elif extra is False:
                found.append(f"{at}: has the unlisted key {key}")
            elif isinstance(extra, Mapping):
                found += problems(item, extra, document, f"{at}.{key}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get(
            "maxItems", len(value)
        ):
            found.append(f"{at}: has {len(value)} items")
        if "items" in schema:
            for index, item in enumerate(value):
                found += problems(item, schema["items"], document, f"{at}[{index}]")
    return found


def success_schema(document: Mapping[str, Any], name: str) -> dict[str, Any]:
    """The schema the document gives for a tool route's 200 answer."""
    operation = document["paths"][f"/v1/{name}"]["post"]
    return operation["responses"]["200"]["content"]["application/json"]["schema"]


def error_schema(document: Mapping[str, Any], name: str) -> dict[str, Any]:
    operation = document["paths"][f"/v1/{name}"]["post"]
    return operation["responses"]["default"]["content"]["application/json"]["schema"]


def test_the_checker_itself_can_fail(document: dict[str, Any]) -> None:
    good = envelope.ok({"answer_id": "a", "query": "q", "hits": []})
    schema = success_schema(document, "search")
    assert problems(good, schema, document, "env") == []
    assert problems({**good, "surprise": 1}, schema, document, "env") == [
        "env: has the unlisted key surprise"
    ]
    assert problems({**good, "api": "v2"}, schema, document, "env") == ["env.api: 'v2' is not 'v1'"]
    assert problems({**good, "data": {"query": "q", "hits": [7]}}, schema, document, "env") == [
        "env.data: lacks answer_id",
        "env.data.hits[0]: int is not object",
    ]
    assert problems({**good, "ok": 1}, schema, document, "env") == ["env.ok: int is not boolean"]
    bad_error = {**envelope.error("not_found", "x"), "error": {"kind": "zebra", "message": "x"}}
    assert problems(bad_error, error_schema(document, "search"), document, "env") == [
        "env.error: fits none of the alternatives"
    ]


# ------------------------------------------------------------ the document


def test_the_document_is_plain_json_and_two_builds_are_equal(document: dict[str, Any]) -> None:
    text = json.dumps(document, allow_nan=False)
    assert json.loads(text) == document
    again = openapi.build_openapi()
    assert again == document and again is not document
    # A fresh dict each call: changing one build changes neither the next nor the constants.
    again["paths"]["/v1/search"]["get"]["summary"] = "changed"
    again["components"]["schemas"]["Envelope"]["properties"]["ok"]["type"] = "string"
    assert openapi.build_openapi() == document
    assert openapi.COMPONENT_SCHEMAS["Envelope"]["properties"]["ok"] == {"type": "boolean"}
    assert openapi.build_openapi(tools.ToolRegistry()) == document


def test_the_top_level_of_the_document(document: dict[str, Any]) -> None:
    assert list(document) == ["openapi", "info", "servers", "security", "paths", "components"]
    assert document["openapi"] == openapi.OPENAPI_VERSION == "3.1.0"
    info = document["info"]
    assert info["title"] == "pastsearch"
    assert info["version"] == pastsearch.__version__
    assert info["summary"] == "Ask the web's past by topic: dated pointers to archived pages."
    assert info["license"] == {"name": "Apache-2.0", "identifier": "Apache-2.0"}
    for word in ("envelope", "shared mode", "local mode", "token", "/mcp", "companion"):
        assert word in info["description"]
    assert document["servers"] == [{"url": "/"}]
    assert document["security"] == [{}, {"bearer": []}]
    scheme = document["components"]["securitySchemes"]["bearer"]
    assert (scheme["type"], scheme["scheme"]) == ("http", "bearer")
    assert "pastsearch token create" in scheme["description"]
    assert document["components"]["schemas"] == openapi.COMPONENT_SCHEMAS


def test_every_ref_resolves_and_every_component_is_used(document: dict[str, Any]) -> None:
    schemas = document["components"]["schemas"]
    named = set(refs(document))
    assert named, "the document has no reference at all"
    prefix = "#/components/schemas/"
    for ref in named:
        assert ref.startswith(prefix) and ref[len(prefix) :] in schemas, ref
    # ChatCompletionChunk is described for clients that read the stream; nothing refers to it.
    unused = set(schemas) - {ref[len(prefix) :] for ref in named}
    assert unused == {"ChatCompletionChunk"}
    for spec in tools.default_specs():
        (ref,) = refs(spec.data_schema)
        assert ref[len(prefix) :] in schemas


def test_operation_ids_are_unique(document: dict[str, Any]) -> None:
    ids = [operation["operationId"] for _, _, operation in operations(document)]
    assert len(ids) == len(set(ids))
    assert {"healthz", "openapi", "tombstones_version", "list_models", "chat_completions"} <= set(
        ids
    )


def test_the_paths_are_the_tools_and_the_fixed_routes(document: dict[str, Any]) -> None:
    assert openapi.FIXED_PATHS == (
        "/healthz",
        "/v1/openapi.json",
        "/v1/tombstones/version",
        "/v1/models",
        "/v1/chat/completions",
    )
    expected = {f"/v1/{name}" for name in tools.TOOL_NAMES} | set(openapi.FIXED_PATHS)
    assert set(document["paths"]) == expected
    assert "/mcp" not in document["paths"] and "/" not in document["paths"]


@pytest.mark.parametrize("name", tools.TOOL_NAMES)
def test_each_tool_has_exactly_the_operations_its_methods_name(
    document: dict[str, Any], name: str
) -> None:
    spec = tools.ToolRegistry().spec(name)
    item = document["paths"][f"/v1/{name}"]
    assert sorted(item) == sorted(method.lower() for method in spec.http_methods)
    post = item["post"]
    assert post["operationId"] == f"{name}_post"
    assert post["summary"] == spec.title and post["tags"] == ["tools"]
    assert post["description"].startswith(spec.description + "\n\n")
    assert post["requestBody"] == {
        "required": bool(spec.parameters["required"]),
        "content": {"application/json": {"schema": spec.parameters}},
    }
    if "GET" in spec.http_methods:
        get = item["get"]
        assert get["operationId"] == name
        assert (get["summary"], get["description"], get["tags"]) == (
            post["summary"],
            post["description"],
            post["tags"],
        )
        assert get["responses"] == post["responses"]
    success = post["responses"]["200"]["content"]["application/json"]["schema"]
    assert success == {
        "allOf": [
            {"$ref": "#/components/schemas/Envelope"},
            {"type": "object", "properties": {"data": spec.data_schema}},
        ]
    }
    failure = post["responses"]["default"]
    assert failure["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/Envelope"
    }
    assert failure["headers"]["Retry-After"]["schema"] == {"type": "integer"}


def test_verify_answer_is_post_only_and_the_rest_take_get(document: dict[str, Any]) -> None:
    assert list(document["paths"]["/v1/verify_answer"]) == ["post"]
    for name in tools.TOOL_NAMES:
        if name != "verify_answer":
            assert set(document["paths"][f"/v1/{name}"]) == {"get", "post"}
    assert document["paths"]["/v1/coverage"]["post"]["requestBody"]["required"] is False
    assert document["paths"]["/v1/fetch"]["post"]["requestBody"]["required"] is True


@pytest.mark.parametrize("name", [n for n in tools.TOOL_NAMES if n != "verify_answer"])
def test_get_parameters_are_the_properties_of_the_schema(
    document: dict[str, Any], name: str
) -> None:
    spec = tools.ToolRegistry().spec(name)
    properties = spec.parameters["properties"]
    required = spec.parameters["required"]
    parameters = document["paths"][f"/v1/{name}"]["get"]["parameters"]
    assert [parameter["name"] for parameter in parameters] == list(properties)
    for parameter in parameters:
        prop = properties[parameter["name"]]
        assert parameter["in"] == "query"
        assert parameter["required"] is (parameter["name"] in required)
        assert parameter["description"] == prop["description"]
        schema = parameter["schema"]
        assert "description" not in schema
        declared = prop["type"] if isinstance(prop["type"], list) else [prop["type"]]
        kept = [item for item in declared if item != "null"]
        assert schema["type"] == (kept[0] if len(kept) == 1 else kept)
        assert "null" not in str(schema["type"])
        rest = {key: value for key, value in prop.items() if key not in ("description", "type")}
        assert {key: value for key, value in schema.items() if key != "type"} == rest
        if schema["type"] == "array":
            assert parameter["style"] == "form" and parameter["explode"] is False
        else:
            assert "style" not in parameter and "explode" not in parameter


def test_the_one_array_parameter_is_sent_as_a_comma_list(document: dict[str, Any]) -> None:
    arrays = [
        (path, parameter["name"])
        for path, verb, operation in operations(document)
        for parameter in operation.get("parameters", ())
        if parameter["schema"].get("type") == "array"
    ]
    assert arrays == [("/v1/search_past", "lanes")]
    # The form a query takes is the form from_query reads.
    args = tools.ToolRegistry().from_query(
        "search_past", [("query", "zebra"), ("date_from", "2005"), ("lanes", "local,arquivo")]
    )
    assert args["lanes"] == ["local", "arquivo"]


def test_the_document_says_which_modes_serve_a_tool(document: dict[str, Any]) -> None:
    local_only = "Local mode only. In shared mode this route answers 403 forbidden_mode."
    for verb in ("get", "post"):
        description = document["paths"]["/v1/host_as_of"][verb]["description"]
        assert description.endswith("\n\n" + local_only)
    for name in tools.TOOL_NAMES:
        if name != "host_as_of":
            description = document["paths"][f"/v1/{name}"]["post"]["description"]
            assert description.endswith("\n\nModes: shared and local.")
            assert "forbidden_mode" not in description


def test_a_registry_of_other_tools_gives_their_paths_only() -> None:
    specs = [spec for spec in tools.default_specs() if spec.name in ("search", "verify_answer")]
    document = openapi.build_openapi(tools.ToolRegistry(specs))
    assert set(document["paths"]) == {"/v1/search", "/v1/verify_answer", *openapi.FIXED_PATHS}
    with pytest.raises(ValueError):
        openapi.build_openapi("search")  # type: ignore[arg-type]


def test_the_fixed_routes(document: dict[str, Any]) -> None:
    paths = document["paths"]
    health = paths["/healthz"]["get"]
    assert health["operationId"] == "healthz" and health["security"] == []
    data = health["responses"]["200"]["content"]["application/json"]["schema"]["allOf"][1]
    assert data["properties"]["data"]["properties"] == {"status": {"const": "ok"}}
    assert problems(envelope.ok({"status": "ok"}), {"allOf": [data]}, document, "env") == []
    assert problems(envelope.ok({"status": "down"}), {"allOf": [data]}, document, "env")
    own = paths["/v1/openapi.json"]["get"]
    assert own["operationId"] == "openapi" and own["security"] == []
    assert own["responses"]["200"]["content"]["application/json"]["schema"] == {"type": "object"}
    ledger = paths["/v1/tombstones/version"]["get"]
    assert ledger["operationId"] == "tombstones_version" and "security" not in ledger
    version = ledger["responses"]["200"]["content"]["application/json"]["schema"]
    assert version["allOf"][1]["properties"]["data"]["properties"] == {
        "version": {"type": "string"},
        "freshness": {"type": "object"},
    }
    models_route = paths["/v1/models"]["get"]
    assert models_route["operationId"] == "list_models"
    assert list(refs(models_route["responses"]["200"])) == ["#/components/schemas/ModelList"]
    assert list(refs(models_route["responses"]["default"])) == ["#/components/schemas/OpenAIError"]
    chat = paths["/v1/chat/completions"]
    assert list(chat) == ["post"]
    assert chat["post"]["operationId"] == "chat_completions"
    assert list(refs(chat["post"]["requestBody"])) == ["#/components/schemas/ChatCompletionRequest"]
    content = chat["post"]["responses"]["200"]["content"]
    assert list(refs(content["application/json"])) == ["#/components/schemas/ChatCompletion"]
    assert content["text/event-stream"]["schema"] == {
        "type": "string",
        "description": "Server-sent events: chat.completion.chunk objects, then [DONE].",
    }
    assert list(refs(chat["post"]["responses"]["default"])) == ["#/components/schemas/OpenAIError"]


def test_the_enumerations_are_the_codes_own_tuples() -> None:
    schemas = openapi.COMPONENT_SCHEMAS
    assert schemas["Error"]["properties"]["kind"]["enum"] == list(envelope.ERROR_KINDS)
    assert schemas["Envelope"]["properties"]["api"] == {"const": envelope.API_VERSION}
    lane_entry = schemas["Coverage"]["properties"]["lanes"]["additionalProperties"]
    assert lane_entry["properties"]["status"]["enum"] == list(coverage.LANE_STATUSES)
    assert schemas["Page"]["properties"]["date_basis"]["enum"] == list(models.DATE_BASES)
    assert schemas["Quote"]["properties"]["date_basis"]["enum"] == list(models.DATE_BASES)
    assert schemas["Hit"]["properties"]["label"]["enum"] == list(dating.PERIOD_ORDER)
    assert schemas["Quote"]["properties"]["label"]["enum"] == list(dating.PERIOD_ORDER)
    assert schemas["FetchData"]["properties"]["label"]["enum"] == list(dating.PERIOD_ORDER)
    assert schemas["Voice"]["properties"]["kind"]["enum"] == list(voice.VOICE_KINDS)
    assert schemas["Trail"]["properties"]["kind"]["enum"] == list(trails.TRAIL_KINDS)
    assert schemas["Answer"]["properties"]["mode"]["enum"] == list(config.MODES)
    assert schemas["FetchData"]["properties"]["fetched_via"]["enum"] == list(FETCH_STEPS)
    assert tools.FETCH_STEPS == FETCH_STEPS
    data = schemas["CoverageData"]["properties"]
    assert data["mode"]["enum"] == list(config.MODES)
    # What a lane or a fetch step can do is a plan status ("ready" among them), not the status
    # a lane has in one answer.
    assert data["lanes"]["items"]["properties"]["status"]["enum"] == list(lanes.PLAN_STATUSES)
    assert data["fetch_steps"]["items"]["properties"]["status"]["enum"] == list(lanes.PLAN_STATUSES)
    assert tools.LANE_NAMES == tuple(lanes.LANE_CLASSES)


def test_the_component_schemas_list_the_fields_of_the_real_records() -> None:
    schemas = openapi.COMPONENT_SCHEMAS
    page = models.Page(url=URL, host="")
    hit = models.Hit(page=page, lane="local")
    assert list(schemas["Page"]["properties"]) == list(page.to_dict())
    assert set(schemas["Hit"]["properties"]) == set(hit.to_dict())
    assert list(schemas["Coverage"]["properties"]) == list(coverage.Coverage().to_dict())
    assert list(schemas["Envelope"]["properties"]) == list(envelope.ok(None))
    assert schemas["Envelope"]["additionalProperties"] is False
    assert schemas["Error"]["additionalProperties"] is False
    assert list(schemas["Error"]["properties"]) == list(envelope.error("internal", "x")["error"])
    assert list(schemas["Quote"]["properties"]) == [f.name for f in dataclasses.fields(Quote)]
    assert list(schemas["Answer"]["properties"]) == [f.name for f in dataclasses.fields(Answer)]
    for name in (
        "SearchPastData",
        "SearchData",
        "FetchData",
        "HistoryData",
        "HostAsOfData",
        "TimelineData",
        "TrailsData",
        "AnswerPastData",
        "VerifyData",
        "CoverageData",
        "ChatCompletionRequest",
        "ChatCompletion",
        "ChatCompletionChunk",
        "ModelList",
        "OpenAIError",
        "Window",
        "Voice",
        "Bucket",
        "DeadPage",
        "ArchivedCopy",
        "Version",
        "CdxRow",
        "Trail",
        "Report",
    ):
        assert schemas[name]["type"] == "object", name
    with pytest.raises(TypeError):
        openapi.COMPONENT_SCHEMAS["Extra"] = {}  # type: ignore[index]


# ------------------------------------- the document against what tools return


def _fits(document: Mapping[str, Any], name: str, outcome: tools.CallOutcome) -> dict[str, Any]:
    env = outcome.envelope
    assert env["ok"], env["error"]
    assert problems(env, success_schema(document, name), document, name) == []
    return env["data"]


def _stand_in_calls(rig: Rig, mode: str) -> Iterator[tuple[str, tools.CallOutcome]]:
    def run(name: str, args: dict[str, Any]) -> tools.CallOutcome:
        return asyncio.run(rig.runner.call(name, args, mode=mode, deadline_s=10))

    window = {"date_from": "2005", "date_to": "2005"}
    found = run("search_past", {"query": "zebra crossings", **window})
    yield "search_past", found
    ids = {
        "answer_id": found.envelope["data"]["answer_id"],
        "hit_id": found.envelope["data"]["hits"][0]["hit_id"],
    }
    yield "search", run("search", {"query": "zebra crossings"})
    yield "fetch", run("fetch", {"url": URL, "when": "2005"})
    yield "history", run("history", {"url": URL})
    yield "history", run("history", {**ids, **window})
    if mode == "local":
        yield "host_as_of", run("host_as_of", {"host": "www.example.com", **window})
    yield "timeline", run("timeline", {"query": "zebra crossings", **window})
    yield "trails", run("trails", ids)
    answered = run("answer_past", {"question": "zebra crossings", **window})
    yield "answer_past", answered
    yield "verify_answer", run("verify_answer", {"answer": answered.envelope["data"]["answer"]})
    yield "coverage", run("coverage", {})


@pytest.mark.parametrize("mode", ["shared", "local"])
def test_every_stand_in_answer_fits_the_schema_of_its_route(
    tmp_path: Path, document: dict[str, Any], mode: str
) -> None:
    examples = [{"query": "zebra crossings", "date_from": "2005", "date_to": None}]
    rig = make_rig(
        tmp_path,
        mode=mode,
        plan=Plan(network=False),
        notice="The pages here are invented.",
        examples=examples,
    )
    try:
        seen = []
        for name, outcome in _stand_in_calls(rig, mode):
            _fits(document, name, outcome)
            seen.append(name)
        assert set(seen) == set(rig.registry.names(mode))
        refused = asyncio.run(
            rig.runner.call("fetch", {"url": "nowhere"}, mode=mode, deadline_s=10)
        )
        assert not refused.envelope["ok"]
        assert problems(refused.envelope, error_schema(document, "fetch"), document, "fetch") == []
    finally:
        rig.close()


def test_a_wrong_answer_does_not_fit(tmp_path: Path, document: dict[str, Any]) -> None:
    rig = make_rig(tmp_path, plan=Plan(network=False))
    try:
        outcome = asyncio.run(
            rig.runner.call("search", {"query": "zebra"}, mode="shared", deadline_s=10)
        )
        env = copy.deepcopy(outcome.envelope)
        schema = success_schema(document, "search")
        assert problems(env, schema, document, "search") == []
        env["data"]["hits"][0]["label"] = "P9"
        del env["data"]["hits"][1]["hit_id"]
        env["coverage"]["lanes"]["local"]["status"] = "ready"
        found = problems(env, schema, document, "search")
        assert len(found) == 3
        assert any("P9" in line for line in found) and any("lacks hit_id" in line for line in found)
        # Another tool's data does not fit either.
        assert problems(env, success_schema(document, "fetch"), document, "fetch")
    finally:
        rig.close()


@pytest.fixture
def real_rigs(tmp_path: Path) -> Iterator[dict[str, Real]]:
    made: dict[str, Real] = {}
    try:
        for mode in ("shared", "local"):
            home = tmp_path / mode
            home.mkdir()
            made[mode] = Real(home, mode)
        yield made
    finally:
        for rig in made.values():
            rig.close()


def test_every_real_answer_fits_the_schema_of_its_route(
    real_rigs: dict[str, Real], document: dict[str, Any]
) -> None:
    window = {"date_from": "2005", "date_to": "2005"}
    for mode, rig in real_rigs.items():
        found = _fits(
            document, "search_past", rig.call("search_past", {"query": "zebra crossings", **window})
        )
        assert len(found["hits"]) == 3
        hit = next(hit for hit in found["hits"] if hit["url"] == URL)
        ids = {"answer_id": found["answer_id"], "hit_id": hit["hit_id"]}
        assert _fits(document, "search", rig.call("search", {"query": "zebra crossings"}))["hits"]
        fetched = _fits(
            document, "fetch", rig.call("fetch", {"url": URL, "when": "20050601000000"})
        )
        assert (fetched["text"] == "") is (mode == "shared")
        assert _fits(document, "history", rig.call("history", {"url": URL}))["versions"]
        assert _fits(document, "history", rig.call("history", ids))["versions"]
        if mode == "local":
            listed = rig.call("host_as_of", {"host": "www.example.com", **window})
            assert _fits(document, "host_as_of", listed)["captures"]
        counted = rig.call("timeline", {"query": "zebra crossings", **window})
        assert _fits(document, "timeline", counted)["buckets"]
        assert _fits(document, "trails", rig.call("trails", ids))["trails"]
        answered = _fits(
            document,
            "answer_past",
            rig.call("answer_past", {"question": "zebra crossings", **window}),
        )
        assert answered["answer"]["period"]
        checked = rig.call("verify_answer", {"answer": answered["answer"]})
        assert _fits(document, "verify_answer", checked)["report"]["ok"] is True
        told = _fits(document, "coverage", rig.call("coverage", {}))
        assert told["sources"] and told["lanes"]
        missing = rig.call("trails", {**ids, "hit_id": "h" + "c" * 16})
        assert not missing.envelope["ok"]
        assert (
            problems(missing.envelope, error_schema(document, "trails"), document, "trails") == []
        )
        assert rig.server.calls == 0
