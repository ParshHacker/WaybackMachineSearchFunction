"""Tests of pastsearch/tools.py: the registry, the validator, the runner and the guards.

Most tests bind the stand-ins of tests/trackc_standins.py, so they can say exactly what
a retrieval function was called with. The tests at the end bind the real functions over
a temporary store whose transport fails the test on any request.
"""

from __future__ import annotations

import ast
import asyncio
import contextvars
import dataclasses
import inspect
import logging
import math
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest

from pastsearch import config, envelope, net, tools, util
from pastsearch.coverage import LANE_STATUSES, Coverage
from pastsearch.models import Page
from tests import trackc_standins as standins
from tests.trackc_standins import Plan, Rig, make_app, make_rig

ROOT = Path(__file__).resolve().parents[1]
URL = "https://www.example.com/zebra-2005.html"
SECRET_TEXT = "zebra crossings 1999"
ENVELOPE_KEYS = ["ok", "data", "error", "coverage", "warnings", "request", "api", "version"]
BUILD2_MODULES = (
    "search",
    "fetch",
    "timeline",
    "trails",
    "answer_extractive",
    "citecheck",
    "wayback",
    "lanes",
    "rank",
    "commoncrawl",
    "bulk_ingest",
)
TRACKC_MODULES = (
    "tools",
    "openapi",
    "httpsec",
    "api",
    "mcp_server",
    "openai_compat",
    "companion",
    "mock",
    "serve",
    "client",
)
BANNED_IMPORTS = ("pydantic", "mcp", "anyio", "sse_starlette", "jsonschema")


# -------------------------------------------------------------------- helpers


@pytest.fixture
def make(tmp_path: Path) -> Iterator[Callable[..., Rig]]:
    """A factory of rigs, each under its own folder of tmp_path; all closed after the test."""
    rigs: list[Rig] = []

    def build(**kwargs: Any) -> Rig:
        home = tmp_path / f"rig{len(rigs)}"
        home.mkdir()
        rig = make_rig(home, **kwargs)
        rigs.append(rig)
        return rig

    yield build
    for rig in rigs:
        if rig.standins.plan.block is not None:
            rig.standins.plan.block.set()
        rig.close()


def run(rig: Rig, name: str, args: Any, *, mode: str | None = None, **kwargs: Any) -> Any:
    """One ``runner.call`` to its end; the mode defaults to the rig's configured mode."""
    kwargs.setdefault("deadline_s", 10.0)
    return asyncio.run(
        rig.runner.call(name, args, mode=mode if mode is not None else rig.app.cfg.mode, **kwargs)
    )


def data_of(outcome: tools.CallOutcome) -> dict[str, Any]:
    assert outcome.envelope["ok"], outcome.envelope["error"]
    return outcome.envelope["data"]


def error_of(outcome: tools.CallOutcome) -> dict[str, Any]:
    assert not outcome.envelope["ok"], outcome.envelope["data"]
    return outcome.envelope["error"]


def calls_of(rig: Rig, name: str) -> list[standins.Call]:
    return [call for call in rig.standins.calls if call.name == name]


def tool_calls(rig: Rig) -> list[str]:
    """Recorded calls that touch retrieval (the budget is opened for every call that runs)."""
    return [name for name in rig.standins.names() if name != "ensure_budget"]


def searched(rig: Rig, mode: str | None = None) -> tuple[str, str]:
    """A ``search_past`` answer id and its first hit id."""
    data = data_of(
        run(rig, "search_past", {"query": "zebra crossings", "date_from": "2005"}, mode=mode)
    )
    return data["answer_id"], data["hits"][0]["hit_id"]


def spec_with(**changes: Any) -> tools.ToolSpec:
    return dataclasses.replace(tools.default_specs()[1], **changes)


# ------------------------------------------------------- specs and registry


def test_the_ten_specs_come_in_the_order_of_tool_names() -> None:
    specs = tools.default_specs()
    assert tuple(spec.name for spec in specs) == tools.TOOL_NAMES
    assert len(tools.TOOL_NAMES) == 10
    assert tools.default_specs() is not specs and tools.default_specs() == specs


def test_names_by_mode() -> None:
    registry = tools.ToolRegistry()
    assert registry.names() == tools.TOOL_NAMES
    assert registry.names("local") == tools.TOOL_NAMES
    assert registry.names("shared") == tuple(n for n in tools.TOOL_NAMES if n != "host_as_of")
    with pytest.raises(ValueError, match="mode must be one of"):
        registry.names("open")


def test_spec_of_an_unknown_tool_is_a_value_error() -> None:
    registry = tools.ToolRegistry()
    assert registry.spec("fetch").name == "fetch"
    for name in ("zebra", "", None, 7):
        with pytest.raises(ValueError, match="^unknown tool$"):
            registry.spec(name)  # type: ignore[arg-type]


def test_a_registry_refuses_two_tools_with_one_name_and_other_objects() -> None:
    first = tools.default_specs()[0]
    with pytest.raises(ValueError, match="two tools are named search_past"):
        tools.ToolRegistry([first, first])
    with pytest.raises(ValueError, match="ToolSpec"):
        tools.ToolRegistry(["search"])  # type: ignore[list-item]
    assert tools.ToolRegistry([first]).names() == ("search_past",)


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "zebra"},
        {"parameters": {"type": "array", "additionalProperties": False, "properties": {}}},
        {"parameters": {"type": "object", "additionalProperties": True, "properties": {}}},
        {"parameters": {"type": "object", "properties": {}}},
        {"modes": frozenset()},
        {"modes": frozenset({"shared", "open"})},
        {"http_methods": ("GET",)},
        {"http_methods": ("POST", "GET")},
        {"at_least_one": ("colour",)},
        {"one_group_of": (("query",), ("colour",))},
        {"date_params": ("colour",)},
        {"url_params": ("colour",)},
        {"remote": 1},
    ],
)
def test_toolspec_refuses_each_bad_field(changes: dict[str, Any]) -> None:
    assert spec_with().name == "search"
    with pytest.raises(ValueError):
        spec_with(**changes)


def test_description_for_adds_the_note_of_the_mode() -> None:
    registry = tools.ToolRegistry()
    fetch = registry.spec("fetch")
    assert fetch.description_for("shared") == f"{fetch.description} {fetch.mode_notes['shared']}"
    assert fetch.description_for("local").endswith("fetched from the live web.")
    search = registry.spec("search")
    assert search.description_for("shared") == search.description
    answer = registry.spec("answer_past")
    assert answer.description_for("local") == answer.description
    with pytest.raises(ValueError):
        fetch.description_for("open")


def test_the_registry_says_which_tools_are_remote_and_how_they_are_called() -> None:
    registry = tools.ToolRegistry()
    remote = tuple(name for name in registry.names() if registry.spec(name).remote)
    assert remote == tools.REMOTE_TOOLS == ("search_past", "fetch", "history", "host_as_of")
    post_only = [n for n in registry.names() if registry.spec(n).http_methods == ("POST",)]
    assert post_only == ["verify_answer"]
    assert registry.spec("host_as_of").modes == frozenset({"local"})
    assert registry.spec("fetch").url_params == ("url",)
    assert registry.spec("history").url_params == ("url",)
    assert all(registry.spec(name).read_only for name in registry.names())
    for name in registry.names():
        ref = registry.spec(name).data_schema["$ref"]
        assert ref.startswith("#/components/schemas/") and ref.endswith("Data")


def test_the_constants_of_the_contract() -> None:
    assert tools.LANE_NAMES == ("local", "delicious", "arquivo", "hn")
    assert tools.FETCH_STEPS == ("live", "wayback", "commoncrawl", "local")
    assert tools.ANSWERER_THREADS == 8 and tools.MAX_VERIFY_QUOTES == 100
    assert tools.MAX_QUEUE == 1000 and tools.MAX_DEADLINE_S == 3600.0
    assert tools.TAG_KEYS == ("demo_fault",)
    from pastsearch import fetch, lanes

    assert tuple(lanes.LANE_CLASSES) == tools.LANE_NAMES
    assert tuple(fetch.FETCH_STEPS) == tools.FETCH_STEPS


SAMPLE_ARGS: dict[str, dict[str, Any]] = {
    "search_past": {"query": "zebra crossings", "date_from": "2005", "lanes": ["local"]},
    "search": {"query": "zebra"},
    "fetch": {"url": URL, "when": "2005-06"},
    "history": {"url": URL},
    "host_as_of": {"host": "www.example.com", "date_to": "2005"},
    "timeline": {"query": "zebra"},
    "trails": {"answer_id": "a" + "b" * 26, "hit_id": "h" + "c" * 16},
    "answer_past": {"question": "zebra crossings"},
    "verify_answer": {"answer": {"period": []}},
    "coverage": {},
}


@pytest.mark.parametrize("name", tools.TOOL_NAMES)
def test_validating_twice_changes_nothing(name: str) -> None:
    registry = tools.ToolRegistry()
    once = registry.validate(name, SAMPLE_ARGS[name])
    properties = registry.spec(name).parameters["properties"]
    assert list(once) == list(properties)
    assert registry.validate(name, once) == once
    for key, prop in properties.items():
        assert "default" in prop or "null" in prop["type"] or key in SAMPLE_ARGS[name], key


def test_every_property_is_described_and_no_description_names_a_place() -> None:
    import re

    host = re.compile(r"\b[a-z0-9-]+\.(com|org|net|pt|io)\b")
    for spec in tools.default_specs():
        texts = [spec.title, spec.description, *spec.mode_notes.values()]
        for text in texts:
            assert "—" not in text and "://" not in text and "www." not in text
            assert host.search(text) is None, text
        for key, prop in spec.parameters["properties"].items():
            assert isinstance(prop.get("description"), str) and prop["description"], key
            assert "—" not in prop["description"] and "://" not in prop["description"]
        assert set(spec.mode_notes) <= set(config.MODES)


def test_schemas_do_not_share_their_pieces() -> None:
    registry = tools.ToolRegistry()
    first = registry.spec("search_past").parameters["properties"]["query"]
    second = registry.spec("search").parameters["properties"]["query"]
    assert first == second and first is not second


# ---------------------------------------------------------------- validate

AID = "a" + "b" * 26
HID = "h" + "c" * 16


@pytest.mark.parametrize(
    ("name", "args", "message"),
    [
        ("search", ["zebra"], "the arguments must be a JSON object"),
        ("search", "zebra", "the arguments must be a JSON object"),
        ("search", {1: "x"}, "the arguments must be a JSON object"),
        ("search", {"query": "x", "colour": 1}, "unknown parameter colour"),
        ("search", {"query": "x", SECRET_TEXT: 1}, "unknown parameter"),
        ("search", {"query": "x", "a" * 41: 1}, "unknown parameter"),
        ("search", {}, "query is required"),
        ("search", None, "query is required"),
        ("search", {"query": None}, "query must be text"),
        ("search", {"query": 7}, "query must be text"),
        ("search_past", {"query": "x", "date_from": 2005}, "date_from must be text or null"),
        ("search", {"query": "x", "limit": True}, "limit must be a whole number"),
        ("search", {"query": "x", "limit": "5"}, "limit must be a whole number"),
        ("search", {"query": "x", "limit": 5.0}, "limit must be a whole number"),
        ("search", {"query": "x", "limit": None}, "limit must be a whole number"),
        (
            "search_past",
            {"query": "x", "date_from": "2005", "lanes": "local"},
            "lanes must be a list or null",
        ),
        ("verify_answer", {"answer": [1]}, "answer must be an object"),
        ("search", {"query": "   "}, "query must not be blank"),
        ("search", {"query": ""}, "query must not be blank"),
        ("search", {"query": "x" * 501}, "query must be 1 to 500 characters long"),
        (
            "search_past",
            {"query": "x", "date_from": "200"},
            "date_from must be 4 to 20 characters long",
        ),
        ("search_past", {"query": "x", "date_from": "2005-1"}, "date_from has the wrong form"),
        ("search_past", {"query": "x", "date_from": "2005\n"}, "date_from has the wrong form"),
        ("fetch", {"url": "ftp://www.example.com/x"}, "url has the wrong form"),
        ("fetch", {"url": "https://www.example.com/a b"}, "url has the wrong form"),
        ("trails", {"answer_id": "a" * 65, "hit_id": HID}, "answer_id has the wrong form"),
        ("trails", {"answer_id": AID, "hit_id": "h" + "1" * 16}, "hit_id has the wrong form"),
        (
            "host_as_of",
            {"host": "www.example.com/x", "date_from": "2005"},
            "host has the wrong form",
        ),
        (
            "search_past",
            {"query": "x", "date_from": "2005", "rank_mode": "loose"},
            "rank_mode must be one of gated, brief",
        ),
        ("search", {"query": "x", "limit": 0}, "limit must be from 1 to 100"),
        ("search", {"query": "x", "limit": 101}, "limit must be from 1 to 100"),
        (
            "search_past",
            {"query": "x", "date_from": "2005", "lanes": []},
            "lanes must list 1 to 4 items",
        ),
        (
            "search_past",
            {"query": "x", "date_from": "2005", "lanes": ["local", "hn", "local"]},
            "lanes must not list an item twice",
        ),
        (
            "search_past",
            {"query": "x", "date_from": "2005", "lanes": ["zebra"]},
            "lanes item must be one of local, delicious, arquivo, hn",
        ),
        (
            "search_past",
            {"query": "x", "date_from": "2005", "lanes": [1]},
            "lanes item must be text",
        ),
        ("search_past", {"query": "x"}, "give at least one of date_from and date_to"),
        (
            "host_as_of",
            {"host": "www.example.com", "date_from": None},
            "give at least one of date_from and date_to",
        ),
        ("history", {}, "give url, or answer_id with hit_id, but not both"),
        ("history", {"answer_id": AID}, "give url, or answer_id with hit_id, but not both"),
        (
            "history",
            {"url": URL, "hit_id": HID},
            "give url, or answer_id with hit_id, but not both",
        ),
        (
            "history",
            {"url": URL, "answer_id": AID, "hit_id": HID},
            "give url, or answer_id with hit_id, but not both",
        ),
        ("search_past", {"query": "x", "date_from": "2005-13"}, "date_from is not a readable date"),
        ("fetch", {"url": URL, "when": "2005-02-31"}, "when is not a readable date"),
        ("timeline", {"query": "x", "date_to": "20051399"}, "date_to is not a readable date"),
        (
            "search_past",
            {"query": "x", "date_from": "2006", "date_to": "2005"},
            "date_from is after date_to",
        ),
    ],
)
def test_validate_refuses_with_a_fixed_message(name: str, args: Any, message: str) -> None:
    with pytest.raises(ValueError) as caught:
        tools.ToolRegistry().validate(name, args)
    assert str(caught.value) == message


def test_validate_fills_defaults_and_returns_a_new_dict() -> None:
    registry = tools.ToolRegistry()
    given = {"query": "zebra crossings", "date_to": "2005"}
    clean = registry.validate("search_past", given)
    assert clean == {
        "query": "zebra crossings",
        "date_from": None,
        "date_to": "2005",
        "limit": 30,
        "lanes": None,
        "rank_mode": "gated",
    }
    assert clean is not given and given == {"query": "zebra crossings", "date_to": "2005"}
    assert registry.validate("fetch", {"url": URL}) == {
        "url": URL,
        "when": None,
        "max_chars": 20000,
    }
    assert registry.validate("coverage", None) == {}
    assert registry.validate("history", {"answer_id": AID, "hit_id": HID})["url"] is None
    with pytest.raises(ValueError, match="^unknown tool$"):
        registry.validate("zebra", {})


def test_validate_accepts_null_for_a_nullable_parameter_and_a_same_year_window() -> None:
    registry = tools.ToolRegistry()
    clean = registry.validate(
        "search_past", {"query": "x", "date_from": None, "date_to": "2005", "lanes": None}
    )
    assert clean["date_from"] is None and clean["lanes"] is None
    same = registry.validate(
        "search_past", {"query": "x", "date_from": "2005-12", "date_to": "2005"}
    )
    assert (same["date_from"], same["date_to"]) == ("2005-12", "2005")
    listed = registry.validate(
        "search_past", {"query": "x", "date_from": "2005", "lanes": ("local", "arquivo")}
    )
    assert listed["lanes"] == ["local", "arquivo"]


def test_a_pattern_with_no_length_limit_never_runs_over_long_text() -> None:
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["query"],
        "properties": {"query": {"type": "string", "pattern": "^x*$", "description": "x"}},
    }
    registry = tools.ToolRegistry([spec_with(parameters=schema)])
    assert registry.validate("search", {"query": "x" * 64}) == {"query": "x" * 64}
    with pytest.raises(ValueError, match="^query has the wrong form$"):
        registry.validate("search", {"query": "x" * 65})


def test_no_message_repeats_what_the_caller_sent() -> None:
    registry = tools.ToolRegistry()
    attempts: list[tuple[str, Any]] = [
        ("search", {"query": "x", SECRET_TEXT: 1}),
        ("search", {"query": "x", "limit": SECRET_TEXT}),
        ("search_past", {"query": "x", "date_from": SECRET_TEXT}),
        ("search_past", {"query": "x", "date_from": "2005", "rank_mode": SECRET_TEXT}),
        ("search_past", {"query": "x", "date_from": "2005", "lanes": [SECRET_TEXT]}),
        ("fetch", {"url": SECRET_TEXT}),
        ("trails", {"answer_id": SECRET_TEXT, "hit_id": HID}),
        ("verify_answer", {"answer": SECRET_TEXT}),
        ("host_as_of", {"host": SECRET_TEXT, "date_from": "2005"}),
        ("search", {"query": SECRET_TEXT * 40}),
    ]
    for name, args in attempts:
        with pytest.raises(ValueError) as caught:
            registry.validate(name, args)
        assert "zebra" not in str(caught.value) and "1999" not in str(caught.value), name
    for name, pairs in (
        ("search", [("query", "x"), (SECRET_TEXT, "1")]),
        ("search", [(SECRET_TEXT, "1"), (SECRET_TEXT, "2")]),
        ("search", [("query", "x"), ("limit", SECRET_TEXT)]),
    ):
        with pytest.raises(ValueError) as caught:
            registry.from_query(name, pairs)
        assert "zebra" not in str(caught.value) and "1999" not in str(caught.value)


# -------------------------------------------------------------- from_query


def test_from_query_types_the_text_it_is_given() -> None:
    registry = tools.ToolRegistry()
    clean = registry.from_query(
        "search_past",
        [
            ("query", "zebra crossings"),
            ("date_from", ""),
            ("date_to", "2005"),
            ("limit", "5"),
            ("lanes", "local, arquivo"),
        ],
    )
    assert clean == {
        "query": "zebra crossings",
        "date_from": None,
        "date_to": "2005",
        "limit": 5,
        "lanes": ["local", "arquivo"],
        "rank_mode": "gated",
    }
    assert registry.from_query("coverage", []) == {}
    # A year that is all digits stays text: only integer parameters are converted.
    assert registry.from_query("fetch", [("url", URL), ("when", "2005")])["when"] == "2005"


@pytest.mark.parametrize(
    ("name", "pairs", "message"),
    [
        ("verify_answer", [("answer", "{}")], "this tool takes POST with a JSON body"),
        ("search", [("query", "a"), ("query", "b")], "parameter query is given more than once"),
        ("search", [("no such", "a"), ("no such", "b")], "a parameter is given more than once"),
        ("search", [("query", "a"), ("colour", "b")], "unknown parameter colour"),
        ("search", [("query", "a"), ("no such", "b")], "unknown parameter"),
        ("search", [("query", "a"), ("limit", "five")], "limit must be a whole number"),
        ("search", [("query", "a"), ("limit", "5.0")], "limit must be a whole number"),
        ("search", [("query", "a"), ("limit", "1234567890")], "limit must be a whole number"),
        ("search", [("query", "a"), ("limit", "500")], "limit must be from 1 to 100"),
        (
            "search_past",
            [("query", "a"), ("date_from", "2005"), ("lanes", "local,,hn")],
            "lanes has an empty item",
        ),
        (
            "search_past",
            [("query", "a"), ("date_from", "")],
            "give at least one of date_from and date_to",
        ),
        ("search", [("query", "")], "query is required"),
    ],
)
def test_from_query_refuses_with_a_fixed_message(
    name: str, pairs: list[tuple[str, str]], message: str
) -> None:
    with pytest.raises(ValueError) as caught:
        tools.ToolRegistry().from_query(name, pairs)
    assert str(caught.value) == message


# -------------------------------------------------------- the real binding


def test_the_binding_loads_no_retrieval_module_until_a_field_is_called() -> None:
    code = "\n".join(
        [
            "import importlib, sys",
            "import pastsearch.tools as tools",
            f"names = {['pastsearch.' + name for name in BUILD2_MODULES]!r}",
            "tools = importlib.reload(tools)",
            "binding = tools.build2_retrieval()",
            "print('loaded', [name for name in names if name in sys.modules])",
            "binding.window_of('2005', None)",
            "print('after', 'pastsearch.lanes' in sys.modules)",
        ]
    )
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert "loaded []" in lines
    # The control: calling one field does load its module, so the check above can fail.
    assert "after True" in lines


def _parameters(function: Callable[..., Any]) -> list[tuple[str, Any, Any]]:
    signature = inspect.signature(function)
    return [(p.name, p.kind, p.default) for p in signature.parameters.values()]


def test_each_binding_has_the_signature_of_the_real_function() -> None:
    from pastsearch import answer_extractive, citecheck, fetch, lanes, search, timeline, trails

    binding = tools.build2_retrieval()
    assert binding == tools.BUILD2
    real = {
        "search_past": search.search_past,
        "search": search.search,
        "fetch": fetch.fetch,
        "timeline": timeline.timeline,
        "trails": trails.trails,
        "extractive_answer": answer_extractive.extractive_answer,
        "validate": citecheck.validate,
        "ensure_budget": net.ensure_budget,
        "window_of": lanes.Window.of,
    }
    stand_in = standins.Standins().retrieval()
    for name, function in real.items():
        assert _parameters(getattr(binding, name)) == _parameters(function), name
        assert _parameters(getattr(stand_in, name)) == _parameters(function), name
    assert [field.name for field in dataclasses.fields(tools.Retrieval)] == [
        "search_past",
        "search",
        "fetch",
        "timeline",
        "trails",
        "extractive_answer",
        "validate",
        "ensure_budget",
        "wayback_of",
        "answers_of",
        "lanes_of",
        "window_of",
    ]
    assert not hasattr(binding, "live_check")


# ------------------------------------------------------------ the AST guard


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _nodes(tree: ast.AST) -> Iterator[tuple[ast.AST, tuple[str, ...], bool]]:
    """(node, the names of the functions it is inside, whether it is under TYPE_CHECKING)."""

    def visit(
        node: ast.AST, functions: tuple[str, ...], typing_only: bool
    ) -> Iterator[tuple[ast.AST, tuple[str, ...], bool]]:
        yield node, functions, typing_only
        inner = functions
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            inner = (*functions, node.name)
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            for child in node.body:
                yield from visit(child, inner, True)
            for child in node.orelse:
                yield from visit(child, inner, typing_only)
            return
        for child in ast.iter_child_nodes(node):
            yield from visit(child, inner, typing_only)

    yield from visit(tree, (), False)


def _trackc_trees(root: Path) -> Iterator[tuple[str, ast.Module]]:
    """(module name, parsed module) for each serving-layer module found under ``root``."""
    for name in TRACKC_MODULES:
        path = root / "pastsearch" / f"{name}.py"
        if path.is_file():
            yield name, ast.parse(path.read_text(encoding="utf-8"))


def _imported(node: ast.AST) -> list[str]:
    """The dotted names one import statement brings in, with relative imports resolved."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        base = node.module or ""
        if node.level:
            base = "pastsearch" + (f".{base}" if base else "")
        return [f"{base}.{alias.name}" for alias in node.names]
    return []


def _names_build2(dotted: str) -> bool:
    parts = dotted.split(".")
    return (len(parts) >= 2 and parts[0] == "pastsearch" and parts[1] in BUILD2_MODULES) or (
        dotted == "pastsearch.net.ensure_budget"
    )


def _is_named(node: ast.expr, name: str) -> bool:
    return (isinstance(node, ast.Name) and node.id == name) or (
        isinstance(node, ast.Attribute) and node.attr == name
    )


def _build2_mentions(root: Path) -> list[str]:
    """Each place that names a retrieval module or name outside a function body of tools.py."""
    found: list[str] = []
    for module, tree in _trackc_trees(root):
        for node, functions, _ in _nodes(tree):
            what = None
            if any(_names_build2(dotted) for dotted in _imported(node)):
                what = "imports a retrieval module"
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if _names_build2(node.value) and " " not in node.value:
                    what = "names a retrieval module as text"
            elif isinstance(node, ast.Attribute):
                if node.attr in BUILD2_MODULES and _is_named(node.value, "pastsearch"):
                    what = "names a retrieval module"
                elif node.attr == "ensure_budget" and _is_named(node.value, "net"):
                    what = "names net.ensure_budget"
                elif node.attr in ("wayback", "lanes") and _is_named(node.value, "app"):
                    what = f"names app.{node.attr}"
                elif node.attr == "answers" and _is_named(node.value, "store"):
                    what = "names store.answers"
            if what is not None and (module != "tools" or not functions):
                found.append(f"{module}.py:{getattr(node, 'lineno', 0)}: {what}")
    return found


def _uncapped_uses(root: Path) -> list[str]:
    found: list[str] = []
    for module, tree in _trackc_trees(root):
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "uncapped":
                found.append(f"{module}.py:{node.value.lineno}: uncapped= keyword")
            elif isinstance(node, ast.Constant) and node.value == "uncapped":
                found.append(f"{module}.py:{node.lineno}: the text 'uncapped'")
    return found


def _fetch_flag_uses(root: Path) -> tuple[list[str], int]:
    """(each call that sets ``worker`` or a fetch's ``question`` where it may not, the number
    of allowed pass-through calls seen)."""
    found: list[str] = []
    allowed = 0
    for module, tree in _trackc_trees(root):
        for node, functions, _ in _nodes(tree):
            if not isinstance(node, ast.Call):
                continue
            # Any callee whose own name holds "fetch" counts (fetch, _fetch, retrieval.fetch,
            # fetch_page, ...), so a renamed alias of the fetch does not slip past the guard.
            callee = getattr(node.func, "attr", getattr(node.func, "id", ""))
            is_fetch = "fetch" in str(callee).lower()
            for keyword in node.keywords:
                if keyword.arg is None and is_fetch:
                    found.append(f"{module}.py:{node.lineno}: a fetch call with ** arguments")
                    continue
                if keyword.arg not in ("worker", "question"):
                    continue
                if keyword.arg == "question" and not is_fetch:
                    continue
                if isinstance(keyword.value, ast.Constant) and keyword.value.value is True:
                    found.append(f"{module}.py:{node.lineno}: passes {keyword.arg}=True")
                    continue
                passes_on = isinstance(keyword.value, ast.Name) and keyword.value.id == keyword.arg
                if module == "tools" and functions[-1:] == ("_fetch",) and passes_on:
                    allowed += 1
                else:
                    found.append(f"{module}.py:{node.lineno}: sets {keyword.arg}=")
    return found, allowed


def _httpx_imports(root: Path) -> list[str]:
    found: list[str] = []
    for module, tree in _trackc_trees(root):
        if module == "client":
            continue
        for node, _, typing_only in _nodes(tree):
            if typing_only:
                continue
            if any(dotted.split(".")[0] == "httpx" for dotted in _imported(node)):
                found.append(f"{module}.py:{getattr(node, 'lineno', 0)}: imports httpx")
    return found


def _net_builders(root: Path) -> list[str]:
    found: list[str] = []
    for module, tree in _trackc_trees(root):
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _is_named(node.func, "Net"):
                found.append(f"{module}.py:{node.lineno}: builds a Net")
    return found


def _banned_imports(root: Path) -> list[str]:
    found: list[str] = []
    for module, tree in _trackc_trees(root):
        for node, _, _ in _nodes(tree):
            for dotted in _imported(node):
                if dotted.split(".")[0] in BANNED_IMPORTS:
                    found.append(f"{module}.py:{getattr(node, 'lineno', 0)}: imports {dotted}")
    return found


def _plant(root: Path, module: str, text: str) -> Path:
    path = root / "pastsearch" / f"{module}.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return root


def test_the_guard_reads_the_serving_layer_modules() -> None:
    seen = [name for name, _ in _trackc_trees(ROOT)]
    assert "tools" in seen and "openapi" in seen
    assert set(seen) <= set(TRACKC_MODULES)


def test_only_tools_names_retrieval_and_only_inside_functions() -> None:
    assert _build2_mentions(ROOT) == []


@pytest.mark.parametrize(
    ("module", "planted"),
    [
        ("api", "from pastsearch.search import search_past\n"),
        ("api", "import pastsearch.fetch\n"),
        ("serve", "from pastsearch import wayback\n"),
        ("mock", "from .lanes import Window\n"),
        ("api", "def f():\n    from pastsearch.citecheck import validate\n    return validate\n"),
        ("tools", "from pastsearch.trails import trails\n"),
        ("tools", "import pastsearch\nx = pastsearch.rank\n"),
        ("api", "from pastsearch.net import ensure_budget\n"),
        ("api", "from pastsearch import net\n\ndef f():\n    return net.ensure_budget(1)\n"),
        ("api", "import importlib\nm = importlib.import_module('pastsearch.timeline')\n"),
        ("api", "def f(app):\n    return app.wayback\n"),
        ("api", "def f(self):\n    return self.app.lanes('shared')\n"),
        ("api", "def f(app):\n    return app.store.answers\n"),
    ],
)
def test_the_retrieval_guard_catches_a_planted_file(
    tmp_path: Path, module: str, planted: str
) -> None:
    assert len(_build2_mentions(_plant(tmp_path, module, planted))) == 1


def test_the_retrieval_guard_lets_through_what_tools_does(tmp_path: Path) -> None:
    allowed = (
        "def f(app, retrieval):\n"
        "    from pastsearch.search import search\n"
        "    from pastsearch.net import ensure_budget\n"
        "    return search, ensure_budget, app.wayback, app.lanes, app.store.answers\n"
    )
    assert _build2_mentions(_plant(tmp_path, "tools", allowed)) == []
    other = "def f(retrieval, app):\n    return retrieval.ensure_budget(1), retrieval.lanes_of(app, 'shared')\n"
    assert _build2_mentions(_plant(tmp_path, "api", other)) == []


def test_no_serving_module_passes_uncapped() -> None:
    assert _uncapped_uses(ROOT) == []


@pytest.mark.parametrize(
    "planted",
    ["def f(net):\n    return net.get('x', uncapped=True)\n", "FLAG = 'uncapped'\n"],
)
def test_the_uncapped_guard_catches_a_planted_file(tmp_path: Path, planted: str) -> None:
    assert len(_uncapped_uses(_plant(tmp_path, "serve", planted))) == 1


def test_only_the_pass_through_wrapper_names_worker_and_question() -> None:
    found, allowed = _fetch_flag_uses(ROOT)
    assert found == []
    # The wrapper passes both on, so the guard really reads the one place they are named.
    assert allowed == 2


@pytest.mark.parametrize(
    ("module", "planted"),
    [
        ("api", "def f(r, app, u):\n    return r.fetch(app, u, worker=True)\n"),
        ("api", "def f(r, app, u, worker):\n    return r.fetch(app, u, worker=worker)\n"),
        ("api", "def f(r, app, u, q):\n    return r.fetch(app, u, question=q)\n"),
        ("mcp_server", "def f(fetch, app, u):\n    return fetch(app, u, question='x')\n"),
        ("api", "def f(r, app, u, extra):\n    return r.fetch(app, u, **extra)\n"),
        ("api", "def f(run):\n    return run(worker=False)\n"),
        ("tools", "def other(fetch, app, u, worker):\n    return fetch(app, u, worker=worker)\n"),
        (
            "tools",
            "def _fetch(fetch, app, u, worker):\n    return fetch(app, u, worker=not worker)\n",
        ),
        ("tools", "def _fetch(fetch, app, u):\n    return fetch(app, u, question='stored')\n"),
    ],
)
def test_the_worker_and_question_guard_catches_a_planted_file(
    tmp_path: Path, module: str, planted: str
) -> None:
    found, allowed = _fetch_flag_uses(_plant(tmp_path, module, planted))
    assert len(found) == 1 and allowed == 0


def test_the_worker_and_question_guard_lets_through_what_is_allowed(tmp_path: Path) -> None:
    wrapper = (
        "def _fetch(app, url, *, question=None, worker=False):\n"
        "    from pastsearch.fetch import fetch\n"
        "    return fetch(app, url, question=question, worker=worker)\n"
    )
    assert _fetch_flag_uses(_plant(tmp_path, "tools", wrapper)) == ([], 2)
    # A keyword named question on something that is not a fetch (a tool argument, a field of
    # a request) stores nothing and is not the fetch's parameter.
    other = "def f(call, Request, q):\n    return call('answer_past', question=q), Request(question=q)\n"
    assert _fetch_flag_uses(_plant(tmp_path / "other", "client", other)) == ([], 0)


def test_only_the_client_imports_httpx() -> None:
    assert _httpx_imports(ROOT) == []


def test_the_httpx_guard_catches_a_planted_file_and_allows_type_checking(tmp_path: Path) -> None:
    assert len(_httpx_imports(_plant(tmp_path, "api", "import httpx\n"))) == 1
    assert (
        len(_httpx_imports(_plant(tmp_path, "api", "def f():\n    from httpx import get\n"))) == 1
    )
    typed = "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import httpx\n"
    assert _httpx_imports(_plant(tmp_path, "api", typed)) == []
    assert _httpx_imports(_plant(tmp_path / "second", "client", "import httpx\n")) == []


def test_no_serving_module_builds_a_net() -> None:
    assert _net_builders(ROOT) == []


@pytest.mark.parametrize(
    "planted", ["x = Net(None)\n", "import pastsearch\nx = pastsearch.net.Net(None)\n"]
)
def test_the_net_guard_catches_a_planted_file(tmp_path: Path, planted: str) -> None:
    assert len(_net_builders(_plant(tmp_path, "serve", planted))) == 1


def test_no_serving_module_imports_an_undeclared_package() -> None:
    assert _banned_imports(ROOT) == []


@pytest.mark.parametrize(
    "planted",
    [
        "import pydantic\n",
        "from mcp.types import Tool\n",
        "import anyio.abc\n",
        "def f():\n    import sse_starlette\n",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import jsonschema\n",
    ],
)
def test_the_undeclared_package_guard_catches_a_planted_file(tmp_path: Path, planted: str) -> None:
    assert len(_banned_imports(_plant(tmp_path, "mcp_server", planted))) == 1
    assert (
        _banned_imports(_plant(tmp_path / "ok", "mcp_server", "import fastmcp\nimport mcplike\n"))
        == []
    )


def test_tools_imports_nothing_from_outside_the_standard_library_and_pastsearch() -> None:
    tree = ast.parse((ROOT / "pastsearch" / "tools.py").read_text(encoding="utf-8"))
    tops = set()
    for node, _, typing_only in _nodes(tree):
        if not typing_only:
            tops.update(dotted.split(".")[0] for dotted in _imported(node))
    assert tops - set(sys.stdlib_module_names) == {"pastsearch"}


# ------------------------------------------ what each tool calls, and returns


@pytest.mark.parametrize("mode", ["shared", "local"])
def test_search_past_gets_its_arguments_by_position(make: Callable[..., Rig], mode: str) -> None:
    rig = make(mode=mode, respond=standins.open_responder())
    outcome = run(
        rig,
        "search_past",
        {
            "query": "zebra crossings",
            "date_from": "2005",
            "limit": 7,
            "lanes": ["local"],
            "rank_mode": "brief",
        },
    )
    (call,) = calls_of(rig, "search_past")
    assert call.args == (rig.app, "zebra crossings", "2005", None, 7, ["local"], mode)
    assert call.kwargs == {"rank_mode": "brief"}
    data = data_of(outcome)
    assert list(outcome.envelope) == ENVELOPE_KEYS
    assert list(data) == [
        "answer_id",
        "query",
        "window",
        "hits",
        "voices",
        "timeline",
        "dead_pages",
        "archived_of_dead",
    ]
    assert outcome.results == len(data["hits"]) == (3 if mode == "shared" else 4)
    assert outcome.upstream_requests == 0
    assert outcome.envelope["coverage"]["exclusions"]["version"] == rig.app.exclusions.version()


def test_search_gets_its_arguments_by_position(make: Callable[..., Rig]) -> None:
    rig = make()
    outcome = run(rig, "search", {"query": "zebra"})
    (call,) = calls_of(rig, "search")
    assert call.args == (rig.app, "zebra", 20, "shared") and call.kwargs == {}
    assert list(data_of(outcome)) == ["answer_id", "query", "hits"]
    assert (outcome.results, outcome.upstream_requests) == (3, 0)
    assert rig.server.calls == 0


@pytest.mark.parametrize("mode", ["shared", "local"])
def test_fetch_gets_the_mode_and_a_coverage_and_nothing_else(
    make: Callable[..., Rig], mode: str
) -> None:
    rig = make(mode=mode, respond=standins.open_responder())
    outcome = run(rig, "fetch", {"url": URL, "when": "2005", "max_chars": 9})
    (call,) = calls_of(rig, "fetch")
    assert call.args == (rig.app, URL, "2005", 9)
    assert set(call.kwargs) == {"mode", "coverage"}
    assert call.kwargs["mode"] == mode and isinstance(call.kwargs["coverage"], Coverage)
    data = data_of(outcome)
    assert list(data) == ["page", "text", "fetched_via", "truncated", "label", "notes", "page_id"]
    assert data["text"] == ("" if mode == "shared" else "The new z")
    assert (outcome.results, outcome.upstream_requests) == (1, 1)
    assert outcome.envelope["request"] == {
        "tool": "fetch",
        "url": URL,
        "when": "2005",
        "max_chars": 9,
        "mode": mode,
    }
    assert outcome.envelope["coverage"]["window"] == {"from": "2005", "to": "2005"}
    assert outcome.envelope["coverage"]["lanes"]["wayback"]["status"] == "searched"


def test_the_mode_a_tool_gets_is_the_mode_of_the_call_not_of_the_configuration(
    make: Callable[..., Rig],
) -> None:
    rig = make(mode="shared", respond=standins.open_responder())
    assert rig.app.cfg.mode == "shared"
    data = data_of(run(rig, "fetch", {"url": URL}, mode="local"))
    assert calls_of(rig, "fetch")[0].kwargs["mode"] == "local"
    assert data["text"] != ""
    data_of(run(rig, "search", {"query": "zebra"}, mode="local"))
    assert calls_of(rig, "search")[0].args[3] == "local"
    data_of(run(rig, "timeline", {"query": "zebra"}, mode="local"))
    assert calls_of(rig, "timeline")[0].kwargs["mode"] == "local"


def test_history_by_address(make: Callable[..., Rig]) -> None:
    rig = make()
    outcome = run(rig, "history", {"url": URL, "date_from": "2005", "limit": 50})
    assert calls_of(rig, "answers_of") == []
    (window,) = calls_of(rig, "window_of")
    assert window.args == ("2005", None) and window.kwargs == {}
    (opened,) = calls_of(rig, "wayback_of")
    assert opened.args == (rig.app,)
    (call,) = calls_of(rig, "wayback.history")
    assert call.args == (URL, "2005", None, 50) and call.kwargs == {}
    data = data_of(outcome)
    assert list(data) == ["url", "window", "versions"]
    assert data["url"] == URL and data["window"] == {"from": "2005-01-01", "to": None}
    assert outcome.results == len(data["versions"]) == 2
    assert outcome.upstream_requests == 1 and rig.server.hosts() == ["web.archive.org"]
    assert outcome.envelope["coverage"]["lanes"]["wayback"]["hits"] == 2
    assert outcome.envelope["request"]["tool"] == "history"


def test_history_by_answer_and_hit(make: Callable[..., Rig]) -> None:
    rig = make()
    answer_id, hit_id = searched(rig)
    outcome = run(rig, "history", {"answer_id": answer_id, "hit_id": hit_id})
    (asked,) = calls_of(rig, "answers_of")
    assert asked.args == (rig.app,)
    (call,) = calls_of(rig, "wayback.history")
    assert call.args == (URL, None, None, 200)
    assert data_of(outcome)["url"] == URL
    assert outcome.envelope["coverage"]["window"] is None
    missing = run(rig, "history", {"answer_id": AID, "hit_id": hit_id})
    assert error_of(missing) == {
        "kind": "not_found",
        "message": "that hit is not part of a current answer",
        "retry_after_s": None,
    }
    assert len(calls_of(rig, "wayback.history")) == 1


def test_history_reads_a_replay_link_as_the_address_inside_it(make: Callable[..., Rig]) -> None:
    rig = make()
    link = f"https://web.archive.org/web/20050601000000/{URL}"
    data = data_of(run(rig, "history", {"url": link}))
    assert data["url"] == URL
    assert calls_of(rig, "wayback.history")[0].args[0] == URL


@pytest.mark.parametrize(
    ("address", "kind", "message"),
    [
        ("http://10.1.2.3/x", "forbidden_mode", tools.PRIVATE_MESSAGE),
        ("http://www.example.com/a/../b", "bad_request", tools.UNSAFE_MESSAGE),
    ],
)
def test_history_checks_an_address_it_found_by_id(
    make: Callable[..., Rig], address: str, kind: str, message: str
) -> None:
    first = standins.default_hits()[0]
    page = dataclasses.replace(first.page, url=address, replay_url=None)
    hit = dataclasses.replace(
        first, page=page, hit_id=standins.hit_id_for(address, page.capture_ts)
    )
    rig = make(plan=Plan(hits=[hit]))
    answer_id = data_of(run(rig, "search", {"query": "zebra"}))["answer_id"]
    outcome = run(rig, "history", {"answer_id": answer_id, "hit_id": hit.hit_id})
    error = error_of(outcome)
    assert (error["kind"], error["message"]) == (kind, message)
    assert calls_of(rig, "wayback.history") == [] and rig.server.calls == 0


def test_host_as_of_requires_a_window_and_says_whether_the_list_is_complete(
    make: Callable[..., Rig],
) -> None:
    rig = make(mode="local", respond=standins.open_responder())
    outcome = run(rig, "host_as_of", {"host": "www.example.com", "date_from": "2005"})
    (window,) = calls_of(rig, "window_of")
    assert window.args == ("2005", None) and window.kwargs == {"require": True}
    (call,) = calls_of(rig, "wayback.host_captures")
    assert call.args == ("www.example.com", "2005", None, 500) and call.kwargs == {}
    data = data_of(outcome)
    assert list(data) == ["host", "window", "captures", "complete"]
    assert data["complete"] is True and outcome.results == 3 and outcome.upstream_requests == 1
    assert "capture_ts" in data["captures"][0]
    cut = data_of(
        run(rig, "host_as_of", {"host": "www.example.com", "date_to": "2005", "max_pages": 2})
    )
    assert cut["complete"] is False and len(cut["captures"]) == 2


def test_timeline_gets_the_app_the_mode_and_the_limit_by_keyword(make: Callable[..., Rig]) -> None:
    rig = make()
    outcome = run(
        rig,
        "timeline",
        {"query": "zebra", "date_from": "2005", "date_to": "2005", "grain": "month"},
    )
    (call,) = calls_of(rig, "timeline")
    assert call.args == ("zebra", "2005", "2005", "month")
    assert call.kwargs == {"app": rig.app, "mode": "shared", "limit": 500}
    data = data_of(outcome)
    assert list(data) == ["query", "window", "grain", "buckets"]
    assert data["window"] == {"from": "2005-01-01", "to": "2005-12-31"}
    assert outcome.results == 1 and outcome.upstream_requests == 0
    assert outcome.envelope["coverage"]["lanes"]["local"]["hits"] == 3
    assert rig.server.calls == 0


def test_trails_gets_the_mode_and_the_limit_by_keyword(make: Callable[..., Rig]) -> None:
    rig = make()
    answer_id, hit_id = searched(rig)
    outcome = run(rig, "trails", {"answer_id": answer_id, "hit_id": hit_id, "limit": 5})
    (call,) = calls_of(rig, "trails")
    assert call.args == (rig.app, answer_id, hit_id)
    assert call.kwargs == {"mode": "shared", "limit": 5}
    data = data_of(outcome)
    assert list(data) == ["answer_id", "hit_id", "trails"]
    assert list(data["trails"][0]) == ["kind", "url", "hit_id", "note"]
    assert outcome.results == 1
    unknown = error_of(run(rig, "trails", {"answer_id": AID, "hit_id": hit_id}))
    assert (unknown["kind"], unknown["message"]) == ("bad_request", "unknown or expired answer id")


def test_answer_past_checks_its_own_answer_before_it_returns_it(make: Callable[..., Rig]) -> None:
    rig = make()
    outcome = run(
        rig, "answer_past", {"question": "zebra crossings", "date_from": "2005", "limit": 9}
    )
    (asked,) = calls_of(rig, "extractive_answer")
    assert asked.args == (rig.app, "zebra crossings", "2005", None, "shared")
    assert asked.kwargs == {"limit": 9}
    (checked,) = calls_of(rig, "validate")
    assert isinstance(checked.args[0], standins.StandinAnswer)
    assert checked.args[1:] == (rig.app, "shared") and checked.kwargs == {}
    data = data_of(outcome)
    assert list(data) == ["answer", "text", "validation"]
    assert data["text"].startswith("Period evidence\n[1] ")
    assert data["validation"] == {"ok": True, "errors": [], "dropped": []}
    assert outcome.envelope["warnings"] == []
    assert outcome.results == 3 and outcome.upstream_requests == 0
    # The stand-in's coverage has no exclusions record; finish adds the ledger's.
    assert outcome.envelope["coverage"]["exclusions"]["version"] == rig.app.exclusions.version()
    assert rig.server.calls == 0


def test_answer_past_without_a_period_takes_everything_up_to_this_year(
    make: Callable[..., Rig],
) -> None:
    rig = make()
    outcome = run(rig, "answer_past", {"question": "zebra crossings"})
    (asked,) = calls_of(rig, "extractive_answer")
    assert asked.args[2:4] == (None, "2026")
    data_of(outcome)
    assert outcome.envelope["warnings"] == [
        "no period was given, so the period is everything up to the end of 2026"
    ]
    assert outcome.envelope["request"]["date_to"] == "2026"
    assert outcome.envelope["request"]["question"] == "zebra crossings"


def test_answer_past_withholds_an_answer_that_fails_its_own_check(
    make: Callable[..., Rig], caplog: pytest.LogCaptureFixture
) -> None:
    rig = make(plan=Plan(report_ok=False))
    with caplog.at_level(logging.DEBUG):
        outcome = run(rig, "answer_past", {"question": "zebra crossings quartz", "date_to": "2005"})
    error = error_of(outcome)
    assert (error["kind"], error["message"]) == ("internal", tools.WITHHELD_MESSAGE)
    assert outcome.results == 0 and outcome.envelope["data"] is None
    assert "not_exact" in caplog.text and "quartz" not in caplog.text


def test_verify_answer_passes_the_answer_on_and_never_echoes_it(make: Callable[..., Rig]) -> None:
    rig = make()
    answer = data_of(run(rig, "answer_past", {"question": "zebra crossings", "date_to": "2005"}))[
        "answer"
    ]
    outcome = run(rig, "verify_answer", {"answer": answer})
    checked = calls_of(rig, "validate")[-1]
    assert checked.args == (answer, rig.app, "shared")
    assert data_of(outcome) == {"report": {"ok": True, "errors": [], "dropped": []}}
    assert outcome.envelope["request"] == {"tool": "verify_answer", "mode": "shared"}
    assert outcome.results == 0
    unreadable = error_of(run(rig, "verify_answer", {"answer": {"question": "x"}}))
    assert unreadable["kind"] == "bad_request"


@pytest.mark.parametrize("mode", ["shared", "local"])
def test_coverage_says_what_this_install_can_search(make: Callable[..., Rig], mode: str) -> None:
    example = {"query": "zebra crossings", "date_from": "2005", "date_to": None}
    rig = make(
        mode=mode,
        respond=standins.open_responder(),
        notice="This is a demonstration.",
        examples=[example],
        asks_retention_days=0,
    )
    outcome = run(rig, "coverage", {})
    (asked,) = calls_of(rig, "lanes_of")
    assert asked.args == (rig.app, mode)
    data = data_of(outcome)
    assert list(data) == [
        "mode",
        "capabilities",
        "lanes",
        "fetch_steps",
        "sources",
        "budgets",
        "exclusions",
        "questions_kept_days",
        "tools",
        "notice",
        "examples",
    ]
    assert data["mode"] == mode
    assert data["capabilities"]["full_text"] is (mode == "local")
    assert [lane["name"] for lane in data["lanes"]] == list(tools.LANE_NAMES)
    assert [lane["remote"] for lane in data["lanes"]] == [
        False,
        False if mode == "local" else None,
        True,
        None,
    ]
    assert [step["name"] for step in data["fetch_steps"]] == list(tools.FETCH_STEPS)
    assert data["fetch_steps"][0] == (
        {"name": "live", "status": "ready", "reason": ""}
        if mode == "local"
        else {"name": "live", "status": "not_enabled", "reason": "local mode only"}
    )
    assert data["fetch_steps"][2]["status"] == "ready"
    assert [source["id"] for source in data["sources"]] == sorted(rig.app.sources)
    assert list(data["budgets"]) == [
        "per_answer_cap",
        "wayback_requests_left_today",
        "cdx_rows_left_today",
        "fetches_left_today",
        "lane_requests_left_today",
        "holds",
        "offline",
    ]
    assert data["budgets"]["per_answer_cap"] == 6 and data["budgets"]["offline"] is False
    assert data["exclusions"]["version"] == rig.app.exclusions.version()
    assert data["questions_kept_days"] == 0
    assert data["tools"] == list(rig.registry.names(mode))
    assert data["notice"] == "This is a demonstration." and data["examples"] == [example]
    assert outcome.envelope["request"] == {"tool": "coverage", "mode": mode}
    assert (outcome.results, outcome.upstream_requests, rig.server.calls) == (0, 0, 0)


def test_coverage_reports_a_fetch_step_that_is_turned_off(make: Callable[..., Rig]) -> None:
    rig = make(enable_commoncrawl=False)
    data = data_of(run(rig, "coverage", {}))
    assert data["fetch_steps"][2] == {
        "name": "commoncrawl",
        "status": "not_enabled",
        "reason": "turned off in the configuration",
    }
    assert data["questions_kept_days"] == 30 and data["notice"] is None and data["examples"] == []


# ------------------------------------------------- failures inside a tool


def test_a_failure_pastsearch_raises_on_purpose_becomes_its_own_error(
    make: Callable[..., Rig],
) -> None:
    rig = make()
    for exc, kind, retry in (
        (standins.StandinBudgetExhausted(), "budget_exhausted", 43200),
        (standins.StandinExcluded(), "excluded", None),
        (standins.StandinNotArchived(), "not_found", None),
        (ValueError("when is not a readable date"), "bad_request", None),
    ):
        rig.standins.plan.fail = {"fetch": exc}
        outcome = run(rig, "fetch", {"url": URL})
        error = error_of(outcome)
        assert (error["kind"], error["retry_after_s"]) == (kind, retry)
        assert error["message"] == str(exc)
        assert outcome.results == 0 and outcome.envelope["coverage"] is not None
        assert outcome.envelope["request"]["url"] == URL


def test_an_unexpected_failure_is_internal_and_its_text_goes_nowhere(
    make: Callable[..., Rig], caplog: pytest.LogCaptureFixture
) -> None:
    rig = make(plan=Plan(fail={"fetch": RuntimeError(f"broken while reading {SECRET_TEXT}")}))
    with caplog.at_level(logging.DEBUG):
        outcome = run(rig, "fetch", {"url": URL})
    error = error_of(outcome)
    assert error["kind"] == "internal" and "zebra" not in error["message"]
    assert outcome.envelope["request"] == {"tool": "fetch", "mode": "shared"}
    assert "pastsearch: tool fetch failed with RuntimeError" in caplog.text
    assert "zebra" not in caplog.text and "example.com" not in caplog.text


def test_a_wayback_failure_is_recorded_in_the_coverage(make: Callable[..., Rig]) -> None:
    rig = make(plan=Plan(fail={"wayback.history": standins.StandinBudgetExhausted()}))
    outcome = run(rig, "history", {"url": URL})
    assert error_of(outcome)["kind"] == "budget_exhausted"
    lane = outcome.envelope["coverage"]["lanes"]["wayback"]
    assert lane["status"] in LANE_STATUSES and lane["status"] != "searched"
    rig.standins.plan.fail = {"wayback.history": RuntimeError("broken")}
    assert error_of(run(rig, "history", {"url": URL}))["kind"] == "internal"


def test_a_search_that_fails_returns_the_envelope_the_function_built(
    make: Callable[..., Rig],
) -> None:
    rig = make(plan=Plan(fail={"search_past": standins.StandinBudgetExhausted()}))
    outcome = run(rig, "search_past", {"query": "zebra", "date_from": "2005"})
    assert error_of(outcome)["kind"] == "budget_exhausted" and outcome.results == 0


def test_recorded_returns_the_result_or_the_error_and_lets_other_failures_through() -> None:
    cov = Coverage()
    assert tools.recorded(cov, "wayback", lambda: [1, 2, 3]) == ([1, 2, 3], None)
    assert cov.to_dict()["lanes"]["wayback"]["hits"] == 3
    failure = standins.StandinNotArchived()

    def fail() -> list[int]:
        raise failure

    other = Coverage()
    assert tools.recorded(other, "wayback", fail) == (None, failure)
    assert other.to_dict()["lanes"]["wayback"]["status"] != "searched"

    def broken() -> list[int]:
        raise KeyError("x")

    with pytest.raises(KeyError):
        tools.recorded(Coverage(), "wayback", broken)


def test_echo_and_tool_coverage(make: Callable[..., Rig]) -> None:
    assert tools.echo("fetch", {"url": URL}, "shared") == {
        "tool": "fetch",
        "url": URL,
        "mode": "shared",
    }
    rig = make()
    context = tools.ToolContext(rig.app, rig.runner.retrieval, "shared", rig.registry, None, ())
    record = tools.tool_coverage(context).to_dict()
    assert record["exclusions"]["version"] == rig.app.exclusions.version()
    assert record["lanes"] == {}


# ----------------------------------------------------------------- refusals


def test_an_unknown_tool_is_refused_without_its_name(make: Callable[..., Rig]) -> None:
    rig = make()
    outcome = run(rig, SECRET_TEXT, {})
    error = error_of(outcome)
    assert (error["kind"], error["message"]) == ("bad_request", "unknown tool")
    assert outcome.envelope["request"] == {"tool": SECRET_TEXT, "mode": "shared"}
    long_name = run(rig, "z" * 41, {})
    assert long_name.envelope["request"] == {"tool": None, "mode": "shared"}
    assert rig.standins.calls == [] and (outcome.results, outcome.upstream_requests) == (0, 0)


def test_a_tool_of_another_mode_is_refused_before_anything_runs(make: Callable[..., Rig]) -> None:
    rig = make()
    outcome = run(rig, "host_as_of", {"host": "www.example.com", "date_from": "2005"})
    error = error_of(outcome)
    assert (error["kind"], error["message"]) == (
        "forbidden_mode",
        "host_as_of runs in local mode only",
    )
    assert rig.standins.calls == [] and rig.server.calls == 0


def test_bad_arguments_are_refused_with_the_validators_message(make: Callable[..., Rig]) -> None:
    rig = make()
    outcome = run(rig, "search_past", {"query": "zebra"})
    error = error_of(outcome)
    assert error == {
        "kind": "bad_request",
        "message": "give at least one of date_from and date_to",
        "retry_after_s": None,
    }
    assert outcome.envelope["request"] == {"tool": "search_past", "mode": "shared"}
    assert rig.standins.calls == []


def test_a_closed_runner_refuses(make: Callable[..., Rig]) -> None:
    rig = make()
    assert rig.runner.closed is False
    rig.runner.close()
    assert rig.runner.closed is True
    error = error_of(run(rig, "coverage", {}))
    assert (error["kind"], error["message"]) == ("internal", tools.SHUTDOWN_MESSAGE)
    blocking = rig.runner.call_blocking("coverage", {}, mode="shared", deadline_s=5)
    assert error_of(blocking)["message"] == tools.SHUTDOWN_MESSAGE
    assert rig.standins.calls == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"mode": "open"},
        {"deadline_s": 0},
        {"deadline_s": -1},
        {"deadline_s": math.inf},
        {"deadline_s": math.nan},
        {"deadline_s": True},
        {"deadline_s": 3600.5},
        {"deadline_s": "5"},
        {"caller_key": ""},
        {"caller_key": "k" * 81},
        {"caller_key": 5},
        {"budget_cap": 0},
        {"budget_cap": True},
        {"budget_cap": 1.5},
    ],
)
def test_call_raises_only_for_what_its_own_caller_got_wrong(
    make: Callable[..., Rig], kwargs: dict[str, Any]
) -> None:
    rig = make()
    with pytest.raises(ValueError):
        run(rig, "coverage", {}, **kwargs)
    with pytest.raises(ValueError):
        rig.runner.call_blocking("coverage", {}, **{"mode": "shared", "deadline_s": 5, **kwargs})
    assert rig.standins.calls == []
    assert data_of(run(rig, "coverage", {}, caller_key="k" * 80, budget_cap=1, deadline_s=3600))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_queue": 0},
        {"max_queue": 1001},
        {"max_queue": True},
        {"caller_concurrency": 0},
        {"caller_concurrency": 1001},
        {"caller_upstream_per_day": -1},
        {"caller_upstream_per_day": 1_000_001},
        {"caller_upstream_per_day": False},
        {"notice": ""},
        {"notice": "two\nlines"},
        {"notice": "x" * 301},
        {"notice": 7},
        {"examples": [{"query": "a", "date_from": None, "date_to": None}] * 7},
        {"examples": [{"query": "a"}]},
        {"examples": [{"query": 1, "date_from": None, "date_to": None}]},
        {"examples": "zebra"},
    ],
)
def test_the_runner_refuses_bad_settings(tmp_path: Path, kwargs: dict[str, Any]) -> None:
    app, _ = make_app(tmp_path)
    try:
        registry = tools.ToolRegistry()
        with pytest.raises(ValueError):
            tools.ToolRunner(app, registry, **kwargs)
        with pytest.raises(ValueError):
            tools.ToolRunner(app, "registry")  # type: ignore[arg-type]
        runner = tools.ToolRunner(
            app, registry, max_queue=1000, caller_upstream_per_day=0, notice="x" * 300
        )
        assert (
            runner.retrieval is tools.BUILD2 and runner.app is app and runner.registry is registry
        )
        runner.close()
    finally:
        app.close()


def test_a_full_queue_refuses_the_next_call(make: Callable[..., Rig]) -> None:
    block = threading.Event()
    rig = make(max_queue=2, plan=Plan(block=block))

    async def go() -> tuple[tools.CallOutcome, list[tools.CallOutcome], int]:
        try:
            first = asyncio.create_task(
                rig.runner.call("fetch", {"url": URL}, mode="shared", deadline_s=10)
            )
            second = asyncio.create_task(
                rig.runner.call("search", {"query": "zebra"}, mode="shared", deadline_s=10)
            )
            await asyncio.sleep(0)
            pending = rig.runner.pending
            third = await rig.runner.call("coverage", {}, mode="shared", deadline_s=10)
        finally:
            block.set()
        return third, list(await asyncio.gather(first, second)), pending

    third, others, pending = asyncio.run(go())
    assert pending == 2
    error = error_of(third)
    assert error == {"kind": "rate_limited", "message": tools.BUSY_MESSAGE, "retry_after_s": 1}
    assert all(outcome.envelope["ok"] for outcome in others)
    assert rig.runner.pending == 0
    assert "lanes_of" not in rig.standins.names()
    assert data_of(run(rig, "coverage", {}))


def test_a_call_past_its_deadline_returns_a_timeout_and_its_result_is_dropped(
    make: Callable[..., Rig],
) -> None:
    block = threading.Event()
    rig = make(plan=Plan(block=block))
    try:
        outcome = run(rig, "fetch", {"url": URL}, deadline_s=0.05)
        error = error_of(outcome)
        assert error["kind"] == "timeout"
        assert error["message"] == "the request did not finish within 0.05 s"
        assert (outcome.results, outcome.upstream_requests) == (0, 0)
        assert outcome.envelope["request"] == {"tool": "fetch", "mode": "shared"}
        assert "fetch" not in rig.standins.names()
    finally:
        block.set()
    # The worker finishes the abandoned call before the next one; nothing of it comes back.
    after = run(rig, "coverage", {})
    assert data_of(after)["mode"] == "shared"
    assert rig.standins.names().index("fetch") < rig.standins.names().index("lanes_of")
    assert rig.server.calls == 1 and rig.runner.pending == 0


# ------------------------------------------------------ the worker thread


def test_every_call_runs_on_the_one_worker_thread(make: Callable[..., Rig]) -> None:
    rig = make()
    answer_id, hit_id = searched(rig)
    run(rig, "fetch", {"url": URL})
    run(rig, "history", {"url": URL})
    run(rig, "trails", {"answer_id": answer_id, "hit_id": hit_id})
    rig.runner.call_blocking("timeline", {"query": "zebra"}, mode="shared", deadline_s=10)
    threads = {call.thread for call in rig.standins.calls}
    assert len(rig.standins.calls) >= 10
    assert len(threads) == 1 and next(iter(threads)).startswith("pastsearch-tool")
    assert threading.current_thread().name not in threads


def test_call_blocking_and_close_refuse_to_wait_for_themselves(make: Callable[..., Rig]) -> None:
    rig = make()
    seen: list[str] = []

    def on_worker(app: Any) -> dict[str, Any]:
        seen.append(threading.current_thread().name)
        for attempt in (
            lambda: rig.runner.call_blocking("coverage", {}, mode="shared", deadline_s=5),
            rig.runner.close,
        ):
            try:
                attempt()
            except RuntimeError as exc:
                seen.append(str(exc))
        return envelope.ok({"app": app is rig.app})

    env = asyncio.run(rig.runner.call_app(on_worker, deadline_s=10))
    assert env["ok"] and env["data"] == {"app": True}
    assert seen[0].startswith("pastsearch-tool")
    assert seen[1:] == [
        "call_blocking must not be called on the worker thread",
        "close must not be called on the worker thread",
    ]
    assert rig.runner.closed is False and "lanes_of" not in rig.standins.names()

    async def under_a_loop() -> None:
        rig.runner.call_blocking("coverage", {}, mode="shared", deadline_s=5)

    with pytest.raises(RuntimeError, match="running event loop"):
        asyncio.run(under_a_loop())
    assert data_of(rig.runner.call_blocking("coverage", {}, mode="shared", deadline_s=5))


def test_call_app_runs_a_function_on_the_worker_and_turns_failures_into_envelopes(
    make: Callable[..., Rig],
) -> None:
    block = threading.Event()
    rig = make(max_queue=1, plan=Plan(block=block))

    def fail(app: Any) -> dict[str, Any]:
        raise RuntimeError(SECRET_TEXT)

    failed = asyncio.run(rig.runner.call_app(fail, deadline_s=10))
    assert failed["error"]["kind"] == "internal" and "zebra" not in failed["error"]["message"]
    with pytest.raises(ValueError):
        asyncio.run(rig.runner.call_app(fail, deadline_s=0))

    async def busy() -> tuple[dict[str, Any], dict[str, Any]]:
        try:
            first = asyncio.create_task(
                rig.runner.call("fetch", {"url": URL}, mode="shared", deadline_s=10)
            )
            await asyncio.sleep(0)
            refused = await rig.runner.call_app(lambda app: envelope.ok({}), deadline_s=10)
        finally:
            block.set()
        return refused, (await first).envelope

    refused, first = asyncio.run(busy())
    assert refused["error"] == {
        "kind": "rate_limited",
        "message": tools.BUSY_MESSAGE,
        "retry_after_s": 1,
    }
    assert first["ok"]

    waiting = threading.Event()
    try:
        late = asyncio.run(
            rig.runner.call_app(
                lambda app: envelope.ok({"waited": waiting.wait(10)}), deadline_s=0.05
            )
        )
    finally:
        waiting.set()
    assert late["error"]["kind"] == "timeout"
    rig.runner.close()
    closed = asyncio.run(rig.runner.call_app(lambda app: envelope.ok({}), deadline_s=10))
    assert closed["error"]["message"] == tools.SHUTDOWN_MESSAGE


# ------------------------------------------------------------------ budgets


def test_one_call_sends_at_most_the_per_answer_cap(make: Callable[..., Rig]) -> None:
    rig = make(plan=Plan(archive_requests=6))
    assert rig.app.cfg.per_answer_cap == 6
    outcome = run(rig, "fetch", {"url": URL})
    assert error_of(outcome)["kind"] == "cap_exceeded"
    assert outcome.upstream_requests == 6 and rig.server.calls == 6
    assert all(tools.egress_allowed(host) for host in rig.server.hosts())


def test_each_call_gets_a_fresh_budget(make: Callable[..., Rig]) -> None:
    rig = make(plan=Plan(archive_requests=4))
    first = run(rig, "fetch", {"url": URL})
    second = run(rig, "fetch", {"url": URL})
    assert data_of(first) and data_of(second)
    assert (first.upstream_requests, second.upstream_requests) == (5, 5)
    assert rig.server.calls == 10
    caps = [call.args for call in calls_of(rig, "ensure_budget")]
    assert caps == [(6,), (6,)]


def test_a_budget_cap_can_only_lower_the_per_answer_cap(make: Callable[..., Rig]) -> None:
    rig = make(plan=Plan(archive_requests=2))
    lowered = run(rig, "fetch", {"url": URL}, budget_cap=2)
    assert error_of(lowered)["kind"] == "cap_exceeded"
    assert lowered.upstream_requests == 2 and rig.server.calls == 2
    enough = run(rig, "fetch", {"url": URL}, budget_cap=3)
    assert data_of(enough) and enough.upstream_requests == 3
    rig.standins.plan.archive_requests = 6
    raised = run(rig, "fetch", {"url": URL}, budget_cap=50)
    assert error_of(raised)["kind"] == "cap_exceeded" and raised.upstream_requests == 6
    assert [call.args for call in calls_of(rig, "ensure_budget")] == [(2,), (3,), (6,)]


def test_a_call_does_not_inherit_a_budget_open_where_it_was_made(make: Callable[..., Rig]) -> None:
    rig = make()
    with net.answer_budget(1) as budget:
        rig.app.net.get(standins.AVAILABILITY_URL, params=[("url", URL)], kind="cdx")  # type: ignore[arg-type]
        assert budget.used == 1
        outcome = rig.runner.call_blocking("fetch", {"url": URL}, mode="shared", deadline_s=10)
        assert budget.used == 1
    assert data_of(outcome) and outcome.upstream_requests == 1
    assert rig.server.calls == 2


MARK: contextvars.ContextVar[str] = contextvars.ContextVar("test_tools_mark", default="unset")


def _watching_runner(
    tmp_path: Path, seen: list[Any], read: Callable[[], Any], **kwargs: Any
) -> tuple[tools.ToolRunner, standins.Standins]:
    """A runner whose ``fetch`` first records ``read()`` on the worker, then runs the stand-in."""
    app, _ = make_app(tmp_path)
    stand = standins.Standins()

    def fetch(*args: Any, **kw: Any) -> Any:
        seen.append(read())
        return stand.fetch(*args, **kw)

    retrieval = dataclasses.replace(stand.retrieval(), fetch=fetch)
    return tools.ToolRunner(app, tools.ToolRegistry(), retrieval, **kwargs), stand


def test_a_call_sees_none_of_its_callers_context(tmp_path: Path) -> None:
    seen: list[Any] = []
    runner, _ = _watching_runner(tmp_path, seen, MARK.get)
    try:
        token = MARK.set("set by the test")
        try:
            outcome = asyncio.run(runner.call("fetch", {"url": URL}, mode="shared", deadline_s=10))
            runner.call_blocking("fetch", {"url": URL}, mode="shared", deadline_s=10)
            assert MARK.get() == "set by the test"
        finally:
            MARK.reset(token)
        assert outcome.envelope["ok"] and seen == ["unset", "unset"]
    finally:
        runner.close(close_app=True)


def test_tags_reach_the_tool_and_do_not_reach_the_next_call(tmp_path: Path) -> None:
    seen: list[Any] = []
    runner, _ = _watching_runner(tmp_path, seen, lambda: dict(tools.current_tags()))

    def fetch_with(tags: Any) -> None:
        outcome = asyncio.run(
            runner.call("fetch", {"url": URL}, mode="shared", deadline_s=10, tags=tags)
        )
        assert outcome.envelope["ok"]

    try:
        fetch_with({"demo_fault": "offline", "colour": "red"})
        fetch_with(None)
        fetch_with({"demo_fault": "Not Valid"})
        fetch_with({"demo_fault": 7})
        fetch_with({"demo_fault": "rate_limited"})
        fetch_with({})
        fetch_with("demo_fault")
    finally:
        runner.close(close_app=True)
    assert seen == [{"demo_fault": "offline"}, {}, {}, {}, {"demo_fault": "rate_limited"}, {}, {}]
    assert dict(tools.current_tags()) == {}
    with pytest.raises(TypeError):
        tools.current_tags()["demo_fault"] = "x"  # type: ignore[index]


# ---------------------------------------------------- limits for one caller


def test_one_caller_may_have_only_so_many_calls_in_flight(make: Callable[..., Rig]) -> None:
    block = threading.Event()
    rig = make(caller_concurrency=2, plan=Plan(block=block))

    def start(key: str | None) -> asyncio.Task[tools.CallOutcome]:
        return asyncio.create_task(
            rig.runner.call(
                "search", {"query": "zebra"}, mode="shared", deadline_s=10, caller_key=key
            )
        )

    async def go() -> tuple[tools.CallOutcome, list[tools.CallOutcome]]:
        try:
            running = [start("a1"), start("a1")]
            await asyncio.sleep(0)
            third = await rig.runner.call(
                "search", {"query": "zebra"}, mode="shared", deadline_s=10, caller_key="a1"
            )
            running += [start("a2"), start(None), start(None), start(None)]
            await asyncio.sleep(0)
        finally:
            block.set()
        return third, list(await asyncio.gather(*running))

    third, others = asyncio.run(go())
    assert error_of(third) == {
        "kind": "rate_limited",
        "message": tools.CALLER_BUSY_MESSAGE,
        "retry_after_s": 1,
    }
    assert len(others) == 6 and all(outcome.envelope["ok"] for outcome in others)
    assert rig.runner.pending == 0
    again = run(rig, "search", {"query": "zebra"}, caller_key="a1")
    assert data_of(again) and len(calls_of(rig, "search")) == 7


def test_a_call_cancelled_while_queued_gives_its_slot_back(make: Callable[..., Rig]) -> None:
    block = threading.Event()
    rig = make(caller_concurrency=2, plan=Plan(block=block))

    def call(deadline_s: float) -> Any:
        return rig.runner.call(
            "search", {"query": "zebra"}, mode="shared", deadline_s=deadline_s, caller_key="a1"
        )

    async def go() -> tuple[
        tools.CallOutcome, tools.CallOutcome, tools.CallOutcome, tools.CallOutcome
    ]:
        try:
            first = asyncio.create_task(call(10))
            await asyncio.sleep(0)
            queued = await call(0.05)
            third = asyncio.create_task(call(10))
            await asyncio.sleep(0)
            fourth = await call(10)
        finally:
            block.set()
        return await first, queued, await third, fourth

    first, queued, third, fourth = asyncio.run(go())
    assert error_of(queued)["kind"] == "timeout"
    assert first.envelope["ok"] and third.envelope["ok"]
    assert error_of(fourth)["message"] == tools.CALLER_BUSY_MESSAGE
    # The cancelled call never ran: two searches, not three.
    assert len(calls_of(rig, "search")) == 2 and rig.runner.pending == 0


def _to_midnight(now: float) -> int:
    return math.ceil((math.floor(now / 86400) + 1) * 86400 - now)


def test_one_caller_gets_a_daily_share_of_the_archive_requests(make: Callable[..., Rig]) -> None:
    rig = make(caller_upstream_per_day=5, plan=Plan(archive_requests=3))
    answer_id, hit_id = searched(rig)
    first = run(rig, "fetch", {"url": URL}, caller_key="a1")
    second = run(rig, "fetch", {"url": URL}, caller_key="a1")
    assert (first.upstream_requests, second.upstream_requests) == (4, 4)
    assert data_of(first) and data_of(second)
    sent = rig.server.calls
    assert sent == 8
    recorded = len(rig.standins.calls)
    wait = _to_midnight(rig.clock())
    assert 0 < wait <= 43200
    for name, args in (
        ("fetch", {"url": URL}),
        ("history", {"url": URL}),
        ("search_past", {"query": "zebra", "date_from": "2005"}),
    ):
        refused = run(rig, name, args, caller_key="a1")
        assert error_of(refused) == {
            "kind": "rate_limited",
            "message": tools.CALLER_UPSTREAM_MESSAGE,
            "retry_after_s": wait,
        }
        assert (refused.results, refused.upstream_requests) == (0, 0)
    assert rig.server.calls == sent and len(rig.standins.calls) == recorded
    # Tools that send nothing still run, and so do other callers and the operator.
    assert data_of(run(rig, "search", {"query": "zebra"}, caller_key="a1"))
    assert data_of(run(rig, "timeline", {"query": "zebra"}, caller_key="a1"))
    assert data_of(run(rig, "coverage", {}, caller_key="a1"))
    assert data_of(run(rig, "trails", {"answer_id": answer_id, "hit_id": hit_id}, caller_key="a1"))
    assert data_of(run(rig, "fetch", {"url": URL}, caller_key="a2"))
    assert data_of(run(rig, "fetch", {"url": URL}, caller_key=None))
    assert data_of(run(rig, "fetch", {"url": URL}, caller_key=None))
    assert error_of(run(rig, "fetch", {"url": URL}, caller_key="a1"))["kind"] == "rate_limited"
    rig.clock.advance(wait + 1)
    assert data_of(run(rig, "fetch", {"url": URL}, caller_key="a1"))


def test_the_daily_share_can_be_turned_off(make: Callable[..., Rig]) -> None:
    rig = make(caller_upstream_per_day=0, plan=Plan(archive_requests=3))
    for _ in range(4):
        assert data_of(run(rig, "fetch", {"url": URL}, caller_key="a1"))
    assert rig.server.calls == 16


def test_a_call_that_timed_out_still_counts_once_it_ends(make: Callable[..., Rig]) -> None:
    block = threading.Event()
    rig = make(caller_upstream_per_day=3, plan=Plan(archive_requests=3, block=block))
    try:
        late = run(rig, "fetch", {"url": URL}, caller_key="a1", deadline_s=0.05)
        assert error_of(late)["kind"] == "timeout" and late.upstream_requests == 0
        assert rig.server.calls == 0
    finally:
        block.set()
    assert data_of(run(rig, "coverage", {}, caller_key="a1"))
    assert rig.server.calls == 4
    refused = run(rig, "fetch", {"url": URL}, caller_key="a1")
    assert error_of(refused)["message"] == tools.CALLER_UPSTREAM_MESSAGE
    assert rig.server.calls == 4


def test_the_daily_count_keeps_a_bounded_number_of_callers(
    make: Callable[..., Rig], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools, "MAX_TRACKED_CALLERS", 2)
    rig = make(caller_upstream_per_day=2, plan=Plan(archive_requests=1))
    for key in ("a1", "a2", "a3"):
        assert data_of(run(rig, "fetch", {"url": URL}, caller_key=key))
    # The third caller and every later one share one count, which is now used up.
    assert error_of(run(rig, "fetch", {"url": URL}, caller_key="a4"))["kind"] == "rate_limited"
    assert error_of(run(rig, "fetch", {"url": URL}, caller_key="a3"))["kind"] == "rate_limited"
    assert error_of(run(rig, "fetch", {"url": URL}, caller_key="a1"))["kind"] == "rate_limited"


# -------------------------------------------------------------- run_answerer


async def _spin_until(ready: Callable[[], bool]) -> None:
    """Give the loop turns (no sleeping) until ``ready()``; fail if it never is."""
    for _ in range(2_000_000):
        if ready():
            return
        await asyncio.sleep(0)
    raise AssertionError("the condition never came true")


def test_run_answerer_runs_a_function_on_an_answerer_thread(make: Callable[..., Rig]) -> None:
    rig = make()

    def answer() -> tuple[str, str, dict[str, Any]]:
        outcome = rig.runner.call_blocking(
            "search", {"query": "zebra"}, mode="shared", deadline_s=10
        )
        return threading.current_thread().name, MARK.get(), outcome.envelope

    async def go() -> tuple[str, str, dict[str, Any]]:
        token = MARK.set("set by the caller")
        try:
            return await rig.runner.run_answerer(answer, deadline_s=10)
        finally:
            MARK.reset(token)

    name, mark, env = asyncio.run(go())
    assert name.startswith("pastsearch-answer") and mark == "unset" and env["ok"]
    assert calls_of(rig, "search")[0].thread.startswith("pastsearch-tool")

    def fail() -> None:
        raise KeyError("from the answerer")

    with pytest.raises(KeyError):
        asyncio.run(rig.runner.run_answerer(fail, deadline_s=10))
    with pytest.raises(ValueError):
        asyncio.run(rig.runner.run_answerer(answer, deadline_s=0))


def test_run_answerer_refuses_at_once_when_every_thread_is_taken(make: Callable[..., Rig]) -> None:
    rig = make()
    release = threading.Event()

    async def go() -> list[int]:
        try:
            running = [
                asyncio.create_task(
                    rig.runner.run_answerer(lambda: int(release.wait(10)), deadline_s=10)
                )
                for _ in range(tools.ANSWERER_THREADS)
            ]
            await asyncio.sleep(0)
            with pytest.raises(tools.RunnerBusy):
                await rig.runner.run_answerer(lambda: 0, deadline_s=10)
        finally:
            release.set()
        values = list(await asyncio.gather(*running))
        values.append(await rig.runner.run_answerer(lambda: 7, deadline_s=10))
        return values

    assert asyncio.run(go()) == [1] * tools.ANSWERER_THREADS + [7]


def test_an_answerer_past_its_deadline_keeps_its_slot_until_it_returns(
    make: Callable[..., Rig],
) -> None:
    rig = make()
    release = threading.Event()

    def wait() -> int:
        return int(release.wait(10))

    async def free() -> bool:
        try:
            await rig.runner.run_answerer(lambda: 0, deadline_s=10)
        except tools.RunnerBusy:
            return False
        return True

    async def go() -> list[int]:
        try:
            running = [
                asyncio.create_task(rig.runner.run_answerer(wait, deadline_s=10))
                for _ in range(tools.ANSWERER_THREADS - 1)
            ]
            await asyncio.sleep(0)
            with pytest.raises(TimeoutError):
                await rig.runner.run_answerer(wait, deadline_s=0.05)
            # The function is still running, so its slot is still taken.
            assert await free() is False
        finally:
            release.set()
        values = list(await asyncio.gather(*running))
        for _ in range(tools.ANSWERER_THREADS):
            await _spin_until_free(free)
        return values

    async def _spin_until_free(check: Callable[[], Any]) -> None:
        for _ in range(200_000):
            if await check():
                return
            await asyncio.sleep(0)
        raise AssertionError("the slot was never given back")

    assert asyncio.run(go()) == [1] * (tools.ANSWERER_THREADS - 1)


def test_a_closed_runner_runs_no_answerer(make: Callable[..., Rig]) -> None:
    rig = make()
    rig.runner.close()
    with pytest.raises(tools.RunnerBusy):
        asyncio.run(rig.runner.run_answerer(lambda: 1, deadline_s=10))


# ----------------------------------------------------- finish and shared_leak


def _hit_row(**changes: Any) -> dict[str, Any]:
    row = standins.default_hits()[0].to_dict()
    row.update(changes)
    return row


LEAKS: list[tuple[str, dict[str, Any]]] = [
    ("search_past", {"hits": [_hit_row(lane="delicious")]}),
    ("search_past", {"hits": [_hit_row(lanes=["local", "hn"])]}),
    ("search_past", {"hits": [_hit_row(n_users=3)]}),
    ("search_past", {"hits": [_hit_row(n_users=0)]}),
    ("search_past", {"hits": [_hit_row(source="local", evidence_basis="bookmark")]}),
    ("trails", {"trails": [{"kind": "co_tagged", "url": URL, "hit_id": None, "note": ""}]}),
    ("fetch", {"page": _hit_row(), "text": "The new zebra crossings"}),
    ("search", {"hits": [_hit_row(source="zebra")]}),
    ("search", {"hits": [_hit_row(source="searxng")]}),
    ("answer_past", {"answer": {"period": [{"deep": [{"lane": "hn"}]}]}}),
]


@pytest.mark.parametrize(("tool", "data"), LEAKS)
def test_shared_leak_sees_what_shared_mode_must_not_show(
    make: Callable[..., Rig], tool: str, data: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    rig = make()
    request = {"tool": tool, "mode": "shared"}
    env = envelope.ok(data, coverage=Coverage(), request=request)
    assert tools.shared_leak(env, rig.app.sources, tool) is True
    with caplog.at_level(logging.WARNING):
        withheld = tools.finish(rig.app, env, "shared", tool)
    assert withheld["error"] == {
        "kind": "internal",
        "message": tools.LEAK_MESSAGE,
        "retry_after_s": None,
    }
    assert withheld["data"] is None and withheld["request"] == request
    assert f"pastsearch: {tool} withheld by the shared-mode licence check" in caplog.text
    assert "example.com" not in caplog.text
    # The same envelope leaves a local server as it is.
    kept = tools.finish(rig.app, env, "local", tool)
    assert kept["ok"] and kept["data"] == data


def test_shared_leak_lets_ordinary_answers_through(make: Callable[..., Rig]) -> None:
    rig = make()
    sources = rig.app.sources
    clean = envelope.ok(
        {"hits": [_hit_row()], "text": "page text outside fetch"}, coverage=Coverage()
    )
    assert tools.shared_leak(clean, sources, "search_past") is False
    assert (
        tools.shared_leak(envelope.ok({"page": _hit_row(), "text": ""}), sources, "fetch") is False
    )
    # The coverage names every lane, served or not; it is never walked.
    cov = Coverage()
    cov.lane("delicious").skipped("not_enabled", "not served in shared mode (licence)")
    cov.lane("hn").skipped("not_enabled", "not served in shared mode (licence)")
    named = envelope.ok({"hits": [_hit_row()]}, coverage=cov)
    assert "delicious" in named["coverage"]["lanes"]
    assert tools.shared_leak(named, sources, "search_past") is False
    assert tools.finish(rig.app, named, "shared", "search_past")["ok"]
    failed = envelope.error("not_found", "no copy of that address was found")
    assert tools.shared_leak(failed, sources, "fetch") is False


def test_shared_leak_fails_closed() -> None:
    sources = {"local": {"serve_shared": True}}
    # envelope.ok refuses data nested this deep, so the envelope is written out by hand: the
    # check must hold for whatever a retrieval function hands back.
    deep: Any = {"lane": "local"}
    for _ in range(100):
        deep = {"inner": [deep]}
    assert tools.shared_leak({"ok": True, "data": {"a": deep}}, sources, "search") is True
    shallow: Any = {"lane": "local"}
    for _ in range(20):
        shallow = {"inner": [shallow]}
    assert tools.shared_leak({"ok": True, "data": {"a": shallow}}, sources, "search") is False
    assert tools.shared_leak(envelope.ok({"a": shallow}), sources, "search") is False
    # A manifest that cannot be read counts as a leak: the check never raises.
    row = {"ok": True, "data": {"lane": "local"}}
    assert tools.shared_leak(row, sources, "search") is False
    assert tools.shared_leak(row, object(), "search") is True  # type: ignore[arg-type]
    assert tools.shared_leak(row, {}, "search") is True
    assert tools.shared_leak(None, sources, "search") is True  # type: ignore[arg-type]


def test_finish_adds_the_exclusions_a_coverage_lacks(make: Callable[..., Rig]) -> None:
    rig = make()
    cov = Coverage()
    cov.lane("local").searched(1)
    env = envelope.ok({"hits": []}, coverage=cov)
    assert env["coverage"]["exclusions"] is None
    done = tools.finish(rig.app, env, "shared", "search")
    assert done["coverage"]["exclusions"]["version"] == rig.app.exclusions.version()
    assert "freshness" in done["coverage"]["exclusions"]
    assert env["coverage"]["exclusions"] is None
    assert done["coverage"]["lanes"] == env["coverage"]["lanes"]
    bare = envelope.ok({})
    assert tools.finish(rig.app, bare, "shared", "coverage") == bare


@pytest.mark.parametrize(
    "address",
    [
        "http://localhost/",
        "http://localhost./",
        "http://LOCALHOST:8000/x",
        "http://printer.local/",
        "http://nas.lan/",
        "http://db.internal/",
        "http://printer/",
        "http://10.0.0.1/",
        "http://127.0.0.1:9/x",
        "http://[::1]/",
        "http://[::ffff:10.0.0.1]/",
        "http://[fd00::1]/",
        "http://[fe80::1%25eth0]/",
        "http://169.254.1.1/",
        "http://2130706433/",
        "http://0x7f000001/",
        "http://127.1/",
        "http://0x7f.1/",
        "http://0177.0.0.1/",
        "https://web.archive.org/web/2005/http://192.168.1.2/",
        "http://",
        "not an address",
        "",
    ],
)
def test_private_addresses(address: str) -> None:
    assert tools.is_private_address(address) is True


@pytest.mark.parametrize(
    "address",
    [
        "http://www.example.com/",
        "https://WWW.Example.com./page",
        "http://93.184.216.34/",
        "http://[2001:4860:4860::8888]/",
        "https://web.archive.org/web/2005/http://www.example.com/",
        "http://[::ffff:93.184.216.34]/",
    ],
)
def test_public_addresses(address: str) -> None:
    assert tools.is_private_address(address) is False


def test_is_private_address_never_raises() -> None:
    for value in (None, 7, b"http://www.example.com/", ["x"]):
        assert tools.is_private_address(value) is True  # type: ignore[arg-type]
        assert tools.unsafe_address(value) is True  # type: ignore[arg-type]


STEERING = "http://www.example.com/../../../save/http://www.example.net/"


@pytest.mark.parametrize(
    "address",
    [
        STEERING,
        "http://www.example.com/a/./b",
        "http://www.example.com/%2e%2e/x",
        "http://www.example.com/%2E%2e/x",
        "http://www.example.com/a/..",
        "http://www.example.com/a\\b",
        "http://www.example.com/a\x01b",
        "http://www.example.com/a b",
        "http://www.example.com/a\x7fb",
        "https://web.archive.org/web/2005/http://www.example.com/a/../b",
    ],
)
def test_unsafe_addresses(address: str) -> None:
    assert tools.unsafe_address(address) is True


@pytest.mark.parametrize(
    "address",
    [
        "http://www.example.com/a.b/c..d/?x=../y",
        "http://www.example.com/.well-known/x",
        "http://www.example.com/a/...#../b",
        "https://web.archive.org/web/20050601000000/http://www.example.com/page.html",
        URL,
    ],
)
def test_safe_addresses(address: str) -> None:
    assert tools.unsafe_address(address) is False


@pytest.mark.parametrize("mode", ["shared", "local"])
def test_a_steering_address_is_refused_in_both_modes(make: Callable[..., Rig], mode: str) -> None:
    rig = make(mode=mode, respond=standins.open_responder())
    for name in ("fetch", "history"):
        outcome = run(rig, name, {"url": STEERING})
        assert error_of(outcome) == {
            "kind": "bad_request",
            "message": tools.UNSAFE_MESSAGE,
            "retry_after_s": None,
        }
        assert outcome.envelope["request"] == {"tool": name, "mode": mode}
    assert rig.server.calls == 0 and rig.standins.calls == []


def test_egress_allowed_names_the_archives_and_nothing_else() -> None:
    for host in (
        "archive.org",
        "web.archive.org",
        "WEB.ARCHIVE.ORG.",
        "arquivo.pt",
        "index.commoncrawl.org",
    ):
        assert tools.egress_allowed(host) is True
    for host in (
        "www.example.com",
        "notarchive.org",
        "archive.org.example.com",
        "commoncrawl.org",
        "",
        None,
        7,
    ):
        assert tools.egress_allowed(host) is False  # type: ignore[arg-type]


def test_route_names_are_fixed_text() -> None:
    names = tools.route_names()
    assert isinstance(names, frozenset) and len(names) == 24
    assert {
        "/v1/fetch",
        "mcp:fetch",
        "/v1/tombstones/version",
        "/v1/chat/completions",
        "/v1/models",
        "/mcp",
    } <= names
    assert {f"/v1/{name}" for name in tools.TOOL_NAMES} <= names
    assert {f"mcp:{name}" for name in tools.TOOL_NAMES} <= names


# -------------------------------------------------------------------- close


def test_close_is_safe_twice_and_leaves_the_app_open_unless_asked(make: Callable[..., Rig]) -> None:
    rig = make()
    assert data_of(run(rig, "coverage", {}))
    rig.runner.close()
    rig.runner.close()
    assert rig.runner.closed and rig.app.closed is False
    rig.runner.close(close_app=True)
    assert rig.app.closed is True
    rig.runner.close(close_app=True)


def test_close_cancels_queued_calls_and_closes_the_app_after_the_running_one(
    make: Callable[..., Rig],
) -> None:
    block = threading.Event()
    rig = make(plan=Plan(block=block))
    closer = threading.Thread(target=rig.runner.close, kwargs={"close_app": True})

    async def go() -> tuple[tools.CallOutcome, tools.CallOutcome, bool]:
        try:
            running = asyncio.create_task(
                rig.runner.call("fetch", {"url": URL}, mode="shared", deadline_s=10)
            )
            await asyncio.sleep(0)
            await _spin_until(lambda: bool(rig.standins.calls))
            queued = asyncio.create_task(
                rig.runner.call("search", {"query": "zebra"}, mode="shared", deadline_s=10)
            )
            await asyncio.sleep(0)
            closer.start()
            cancelled = await asyncio.wait_for(queued, 10)
            open_while_running = not rig.app.closed
        finally:
            block.set()
        return await running, cancelled, open_while_running

    try:
        running, cancelled, open_while_running = asyncio.run(go())
    finally:
        block.set()
        if closer.ident is not None:
            closer.join(10)
    assert error_of(cancelled) == {
        "kind": "internal",
        "message": tools.SHUTDOWN_MESSAGE,
        "retry_after_s": None,
    }
    assert running.envelope["ok"] and open_while_running
    assert not closer.is_alive() and rig.app.closed is True
    assert calls_of(rig, "search") == [] and rig.runner.pending == 0


# ------------------------------- the real functions, with no network at all

PAGES: dict[str, tuple[str, str, str]] = {
    URL: (
        "2005-06-01T00:00:00Z",
        "2005-05-10",
        "The new zebra crossings went in on Monday and the school traffic changed at once. "
        "Parents said the zebra crossings made the walk to school much calmer than before.",
    ),
    "https://news.example.org/2005/crossings.html": (
        "2005-07-03T10:00:00Z",
        "2005-07-01",
        "Council plans more zebra crossings near the market after the first zebra crossings "
        "proved popular with shoppers and traders alike.",
    ),
    "https://blog.example.net/2005/walk.html": (
        "2005-09-01T00:00:00Z",
        "2005-08-15",
        "Walking to work over the zebra crossings every morning is the best part of my day, "
        "wrote one reader about the zebra crossings.",
    ),
}
CDX_FIELDS = ("urlkey", "timestamp", "original", "mimetype", "statuscode", "digest", "length")


def _no_network(request: httpx.Request) -> httpx.Response:
    raise AssertionError("a test of the real functions sent a request")


def _cdx_key(url: str, match_type: str, limit: int, *rest: tuple[str, str]) -> str:
    """The cache key ``Wayback.cdx`` gives the query (the query as it goes on the wire)."""
    params = [
        ("url", url),
        ("output", "json"),
        ("matchType", match_type),
        ("fl", ",".join(CDX_FIELDS)),
        ("limit", str(limit)),
        *rest,
    ]
    return "cdx:" + util.sha1_b32(urlencode(params).encode("utf-8"))


def _cdx_rows(url: str) -> list[list[str]]:
    key = "com,example)/zebra-2005.html"
    return [
        list(CDX_FIELDS),
        [key, "20050601000000", url, "text/html", "200", "A" * 32, "2048"],
        [key, "20050901000000", url, "text/html", "200", "A" * 32, "2048"],
        [key, "20060101000000", url, "text/html", "200", "B" * 32, "2210"],
    ]


class Real:
    """A runner bound to the real functions over a seeded temporary store."""

    def __init__(
        self,
        home: Path,
        mode: str,
        *,
        respond: Callable[[httpx.Request], httpx.Response] | None = None,
        **cfg_overrides: Any,
    ) -> None:
        self.mode = mode
        settings: dict[str, Any] = {
            "enable_arquivo": False,
            "enable_hn": False,
            "enable_commoncrawl": False,
            # In local mode search_past asks the live web whether its first hits are still
            # there; 0 turns that check off, so a local search sends nothing either.
            "check_dead_limit": 0,
        }
        settings.update(cfg_overrides)
        self.app, self.server = make_app(
            home, mode=mode, respond=respond if respond is not None else _no_network, **settings
        )
        self.runner = tools.ToolRunner(self.app, tools.ToolRegistry())
        assert self.runner.retrieval is tools.BUILD2
        env = asyncio.run(self.runner.call_app(self._seed, deadline_s=30))
        assert env["ok"], env["error"]

    @staticmethod
    def _seed(app: Any) -> dict[str, Any]:
        urls = list(PAGES)
        for url, (captured, dateline, text) in PAGES.items():
            ts14 = util.to_ts14(util.parse_date(captured))
            page = Page(
                url=url,
                host="",
                title="Zebra crossings",
                source="wayback",
                capture_ts=captured,
                dateline=dateline,
                date_basis="dateline",
                replay_url=f"https://web.archive.org/web/{ts14}/{url}",
            )
            others = [other for other in urls if other != url]
            _, created = app.store.add_page(page, text, raw=None, outlinks=others)
            assert created
            app.store.cache_put(
                _cdx_key(url, "exact", 200, ("filter", "statuscode:200")), {"rows": _cdx_rows(url)}
            )
        host_key = _cdx_key(
            "http://www.example.com/",
            "host",
            500,
            ("from", "20050101000000"),
            ("to", "20051231235959"),
            ("filter", "statuscode:200"),
            ("filter", "mimetype:text/html"),
            ("collapse", "urlkey"),
        )
        app.store.cache_put(host_key, {"rows": _cdx_rows(URL)[:2]})
        return envelope.ok({})

    def call(self, name: str, args: dict[str, Any]) -> tools.CallOutcome:
        return asyncio.run(self.runner.call(name, args, mode=self.mode, deadline_s=60))

    def search(self) -> dict[str, Any]:
        return data_of(
            self.call(
                "search_past", {"query": "zebra crossings", "date_from": "2005", "date_to": "2005"}
            )
        )

    def close(self) -> None:
        self.runner.close(close_app=True)


@pytest.fixture
def real(tmp_path: Path) -> Iterator[Callable[..., Real]]:
    made: list[Real] = []

    def build(mode: str = "shared", **cfg_overrides: Any) -> Real:
        home = tmp_path / f"real{len(made)}"
        home.mkdir()
        made.append(Real(home, mode, **cfg_overrides))
        return made[-1]

    yield build
    for item in made:
        item.close()


def test_real_search_past_over_a_stored_archive(real: Callable[..., Real]) -> None:
    rig = real("shared")
    outcome = rig.call(
        "search_past", {"query": "zebra crossings", "date_from": "2005", "date_to": "2005"}
    )
    data = data_of(outcome)
    assert list(outcome.envelope) == ENVELOPE_KEYS
    assert list(data) == [
        "answer_id",
        "query",
        "window",
        "hits",
        "voices",
        "timeline",
        "dead_pages",
        "archived_of_dead",
    ]
    assert {hit["url"] for hit in data["hits"]} == set(PAGES)
    assert all(hit["label"] == "P1" and hit["hit_id"].startswith("h") for hit in data["hits"])
    assert data["window"] == {"from": "2005-01-01", "to": "2005-12-31"}
    assert outcome.results == 3 and outcome.upstream_requests == 0
    lanes = outcome.envelope["coverage"]["lanes"]
    assert lanes["local"]["status"] == "searched" and lanes["delicious"]["status"] == "not_enabled"
    assert outcome.envelope["coverage"]["exclusions"] is not None
    assert rig.server.calls == 0
    # The real hit id is the formula the stand-ins use.
    for hit in data["hits"]:
        assert hit["hit_id"] == standins.hit_id_for(hit["url"], hit["capture_ts"])


def test_real_search_past_in_local_mode_sends_nothing_once_the_live_check_is_off(
    real: Callable[..., Real],
) -> None:
    rig = real("local")
    assert rig.app.cfg.check_dead_limit == 0
    outcome = rig.call(
        "search_past", {"query": "zebra crossings", "date_from": "2005", "date_to": "2005"}
    )
    data = data_of(outcome)
    assert {hit["url"] for hit in data["hits"]} == set(PAGES)
    assert data["dead_pages"] == [] and data["archived_of_dead"] == []
    assert outcome.envelope["coverage"]["lanes"]["live_check"]["hits"] == 0
    assert (outcome.results, outcome.upstream_requests) == (3, 0)
    assert rig.server.calls == 0
    # The control: with the check on, a local search asks the live web for its first hit, and
    # the transport of this rig fails the call for it. In shared mode the same setting sends
    # nothing, because the live check is never bound and never runs there.
    asking = real("local", check_dead_limit=1)
    refused = asking.call(
        "search_past", {"query": "zebra crossings", "date_from": "2005", "date_to": "2005"}
    )
    assert error_of(refused)["kind"] == "internal"
    assert asking.server.calls == 1 and asking.server.hosts()[0] in {
        util.host_of(url) for url in PAGES
    }
    shared = real("shared", check_dead_limit=1)
    data_of(
        shared.call(
            "search_past", {"query": "zebra crossings", "date_from": "2005", "date_to": "2005"}
        )
    )
    assert shared.server.calls == 0


def test_real_search_over_a_stored_archive(real: Callable[..., Real]) -> None:
    rig = real("shared")
    outcome = rig.call("search", {"query": "zebra crossings", "limit": 2})
    data = data_of(outcome)
    assert list(data) == ["answer_id", "query", "hits"]
    assert len(data["hits"]) == 2 == outcome.results
    assert {hit["url"] for hit in data["hits"]} <= set(PAGES)
    assert rig.server.calls == 0


@pytest.mark.parametrize("mode", ["shared", "local"])
def test_real_fetch_of_a_capture_the_store_holds(real: Callable[..., Real], mode: str) -> None:
    rig = real(mode)
    outcome = rig.call("fetch", {"url": URL, "when": "20050601000000", "max_chars": 40})
    data = data_of(outcome)
    assert list(data) == ["page", "text", "fetched_via", "truncated", "label", "notes", "page_id"]
    assert data["page"]["url"] == URL and data["page"]["capture_ts"] == "2005-06-01T00:00:00Z"
    assert data["fetched_via"] == "local"
    if mode == "shared":
        assert data["text"] == "" and data["truncated"] is False
    else:
        assert data["text"] == PAGES[URL][2][:40] and data["truncated"] is True
    assert (outcome.results, outcome.upstream_requests) == (1, 0)
    assert rig.server.calls == 0


def test_real_history_from_the_cdx_cache(real: Callable[..., Real]) -> None:
    rig = real("shared")
    outcome = rig.call("history", {"url": URL})
    data = data_of(outcome)
    assert data["url"] == URL and data["window"] == {"from": None, "to": None}
    assert [
        (v["digest"], v["first_ts"], v["last_ts"], v["captures"]) for v in data["versions"]
    ] == [
        ("A" * 32, "20050601000000", "20050901000000", 2),
        ("B" * 32, "20060101000000", "20060101000000", 1),
    ]
    assert list(data["versions"][0]) == [
        "digest",
        "first_ts",
        "last_ts",
        "captures",
        "statuscode",
        "length",
        "replay_url",
    ]
    assert outcome.results == 2 and outcome.upstream_requests == 0
    assert outcome.envelope["coverage"]["lanes"]["wayback"]["status"] == "searched"
    found = rig.search()
    hit = next(hit for hit in found["hits"] if hit["url"] == URL)
    by_id = rig.call("history", {"answer_id": found["answer_id"], "hit_id": hit["hit_id"]})
    assert data_of(by_id)["versions"] == data["versions"]
    assert rig.server.calls == 0


def test_real_host_as_of_from_the_cdx_cache(real: Callable[..., Real]) -> None:
    rig = real("local")
    outcome = rig.call(
        "host_as_of", {"host": "www.example.com", "date_from": "2005", "date_to": "2005"}
    )
    data = data_of(outcome)
    assert list(data) == ["host", "window", "captures", "complete"]
    assert data["window"] == {"from": "2005-01-01", "to": "2005-12-31"} and data["complete"] is True
    assert [row["timestamp"] for row in data["captures"]] == ["20050601000000"]
    assert list(data["captures"][0]) == [*CDX_FIELDS, "capture_ts"]
    assert outcome.results == 1 and outcome.upstream_requests == 0
    assert rig.server.calls == 0


def test_real_timeline_over_a_stored_archive(real: Callable[..., Real]) -> None:
    rig = real("shared")
    outcome = rig.call(
        "timeline",
        {"query": "zebra crossings", "date_from": "2005", "date_to": "2005", "grain": "month"},
    )
    data = data_of(outcome)
    assert data["grain"] == "month" and len(data["buckets"]) == 12 == outcome.results
    totals = {bucket["start"]: bucket["total"] for bucket in data["buckets"]}
    assert totals["2005-05"] == totals["2005-07"] == totals["2005-08"] == 1
    assert sum(totals.values()) == 3
    assert list(data["buckets"][0]) == ["start", "total", "counts"]
    assert outcome.envelope["coverage"]["lanes"]["local"]["hits"] == 3
    assert rig.server.calls == 0


def test_real_trails_lead_only_to_pages_of_the_same_answer(real: Callable[..., Real]) -> None:
    rig = real("shared")
    found = rig.search()
    ids = {hit["hit_id"] for hit in found["hits"]}
    hit = next(hit for hit in found["hits"] if hit["url"] == URL)
    outcome = rig.call("trails", {"answer_id": found["answer_id"], "hit_id": hit["hit_id"]})
    data = data_of(outcome)
    assert data["answer_id"] == found["answer_id"] and data["hit_id"] == hit["hit_id"]
    assert data["trails"] and outcome.results == len(data["trails"])
    for trail in data["trails"]:
        assert list(trail) == ["kind", "url", "hit_id", "note"]
        assert trail["url"] in PAGES and trail["hit_id"] in ids and trail["kind"] != "co_tagged"
    foreign = rig.call("trails", {"answer_id": found["answer_id"], "hit_id": HID})
    assert error_of(foreign)["kind"] == "bad_request"
    assert rig.server.calls == 0


def test_real_answer_past_and_verify_answer(real: Callable[..., Real]) -> None:
    rig = real("shared")
    outcome = rig.call(
        "answer_past", {"question": "zebra crossings", "date_from": "2005", "date_to": "2005"}
    )
    data = data_of(outcome)
    assert list(data) == ["answer", "text", "validation"]
    assert list(data["answer"]) == [
        "question",
        "window",
        "mode",
        "opening",
        "period",
        "later_copies",
        "notes",
        "coverage",
    ]
    assert data["validation"]["ok"] is True
    assert outcome.results == len(data["answer"]["period"]) == 3
    for quote in data["answer"]["period"]:
        assert quote["text"] in PAGES[quote["url"]][2]
        assert quote["replay_url"] in data["text"]
    assert data["text"].startswith("Period evidence\n[1] ")
    assert outcome.envelope["warnings"] == [] and outcome.upstream_requests == 0
    checked = rig.call("verify_answer", {"answer": data["answer"]})
    assert data_of(checked) == {"report": {"ok": True, "errors": [], "dropped": []}}
    # A quote that is not the stored text is reported, not repaired.
    changed = {**data["answer"], "period": [dict(q) for q in data["answer"]["period"]]}
    changed["period"][0]["text"] = "words the page never had"
    report = data_of(rig.call("verify_answer", {"answer": changed}))["report"]
    assert report["ok"] is False and report["errors"]
    unreadable = rig.call("verify_answer", {"answer": {"question": "x"}})
    assert error_of(unreadable)["kind"] == "bad_request"
    assert rig.server.calls == 0


@pytest.mark.parametrize("mode", ["shared", "local"])
def test_real_coverage_lists_the_real_lanes(real: Callable[..., Real], mode: str) -> None:
    rig = real(mode)
    outcome = rig.call("coverage", {})
    data = data_of(outcome)
    assert [lane["name"] for lane in data["lanes"]] == list(tools.LANE_NAMES)
    by_name = {lane["name"]: lane for lane in data["lanes"]}
    assert by_name["local"] == {"name": "local", "status": "ready", "reason": "", "remote": False}
    assert by_name["arquivo"]["reason"] == "turned off in the configuration"
    assert all(lane["status"] in (*LANE_STATUSES, "ready") for lane in data["lanes"])
    if mode == "shared":
        assert by_name["delicious"]["reason"] == "not served in shared mode (licence)"
    assert data["budgets"]["wayback_requests_left_today"] > 0
    assert data["tools"] == list(tools.ToolRegistry().names(mode))
    assert rig.server.calls == 0
