"""The companion page (pastsearch/companion.py and pastsearch/web/): contract section 12.

Offline and deterministic. The files are checked as text (no external load, no unsafe sink, the
CSP, static accessibility), the page's API calls are checked against the tool registry, the
OpenAPI document and the live routes, the JSON fixtures the renderers are tested on are checked
against the real retrieval functions over a temporary store (no network at all), and the
renderers themselves run in node when node is installed (tests/companion_node_check.js).
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from pastsearch import companion, envelope, tools
from pastsearch.app import App
from pastsearch.config import Config
from pastsearch.licences import load_sources
from pastsearch.models import Hit, Page
from pastsearch.util import sha1_b32, url_key
from tests.helpers import FakeClock, FakeServer

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "pastsearch" / "web"
FIXTURES = Path(__file__).resolve().parent / "fixtures"

UNSAFE_SINKS = (
    "innerHTML",
    "outerHTML",
    "insertAdjacentHTML",
    "document.write",
    "eval(",
    "new Function",
    "javascript:",
    "srcdoc",
    "DOMParser",
    "createContextualFragment",
    'setTimeout("',
    'setInterval("',
    "location.href =",
    "location.assign",
    "window.open",
    "import(",
)
HOSTILE = (
    "<script>window.__ran = 1</script>",
    '<img src=x onerror="window.__ran = 1">',
    '"><svg onload=alert(1)>',
    "javascript:alert(1)",
)
ENVELOPE_KEYS = ["ok", "data", "error", "coverage", "warnings", "request", "api", "version"]
# The data keys of each tool the page calls, in order (contract section 5).
DATA_KEYS: dict[str, list[str]] = {
    "search_past": [
        "answer_id",
        "query",
        "window",
        "hits",
        "voices",
        "timeline",
        "dead_pages",
        "archived_of_dead",
    ],
    "fetch": ["page", "text", "fetched_via", "truncated", "label", "notes", "page_id"],
    "history": ["url", "window", "versions"],
    "trails": ["answer_id", "hit_id", "trails"],
    "coverage": [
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
    ],
}
FIXTURE_TOOLS = {
    "coverage": "coverage",
    "search_past_shared": "search_past",
    "search_past_local": "search_past",
    "fetch_local": "fetch",
    "history": "history",
    "trails": "trails",
}


def read(name: str) -> str:
    return (WEB / name).read_text(encoding="utf-8")


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / f"companion_{name}.json").read_text(encoding="utf-8"))


def api_calls(source: str | None = None) -> dict[str, dict[str, Any]]:
    """The API_CALLS block of app.js, parsed as strict JSON."""
    text = read("app.js") if source is None else source
    match = re.search(r"/\* API_CALLS:BEGIN \*/(.*?)/\* API_CALLS:END \*/", text, re.DOTALL)
    assert match is not None, "app.js has no API_CALLS block"
    return json.loads(match.group(1))


class _Page(HTMLParser):
    """Every start tag of index.html with its attributes, and the text inside each script."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.script_text: list[str] = []
        self._in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        self._in_script = tag == "script"

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self.script_text.append(data)

    def all(self, tag: str) -> list[dict[str, str | None]]:
        return [attrs for name, attrs in self.tags if name == tag]


def parse_page() -> _Page:
    page = _Page()
    page.feed(read("index.html"))
    page.close()
    return page


# ------------------------------------------------------------------ the routes


def test_routes_serve_the_three_files_with_the_page_csp() -> None:
    client = TestClient(Starlette(routes=companion.routes()))
    expected = {
        "/": ("index.html", "text/html; charset=utf-8"),
        "/app.js": ("app.js", "text/javascript; charset=utf-8"),
        "/style.css": ("style.css", "text/css; charset=utf-8"),
    }
    assert dict(companion.WEB_FILES) == expected
    for path, (name, content_type) in expected.items():
        response = client.get(path)
        assert response.status_code == 200, path
        assert response.headers["content-type"] == content_type
        assert response.headers["content-security-policy"] == companion.PAGE_CSP
        assert response.headers["cache-control"] == "no-cache"
        assert response.content == (WEB / name).read_bytes()
        assert response.content == companion.read_web_file(name)
    for path in (
        "/web/app.js",
        "/index.html",
        "/companion.py",
        "/web/",
        "/tests/",
        "/pastsearch/web/app.js",
    ):
        assert client.get(path).status_code == 404, path
    assert client.post("/").status_code == 405


@pytest.mark.parametrize(
    "name", ["", "../app.py", "web/app.js", "companion.py", "INDEX.HTML", "/app.js", None, 3]
)
def test_read_web_file_refuses_every_other_name(name: Any) -> None:
    with pytest.raises(ValueError):
        companion.read_web_file(name)


def test_the_page_csp_is_strict_and_frames_nothing() -> None:
    directives = dict(part.strip().split(" ", 1) for part in companion.PAGE_CSP.split(";"))
    assert directives["default-src"] == "'self'"
    assert directives["script-src"] == "'self'"
    assert directives["style-src"] == "'self'"
    assert directives["connect-src"] == "'self'"
    assert directives["frame-src"] == "'none'"
    assert directives["object-src"] == "'none'"
    assert directives["base-uri"] == "'none'"
    assert directives["frame-ancestors"] == "'none'"
    assert "unsafe" not in companion.PAGE_CSP and "*" not in companion.PAGE_CSP


def test_the_meta_csp_is_the_page_csp_without_frame_ancestors() -> None:
    metas = [
        m for m in parse_page().all("meta") if m.get("http-equiv") == "Content-Security-Policy"
    ]
    assert len(metas) == 1
    assert metas[0]["content"] == companion.PAGE_CSP.replace("; frame-ancestors 'none'", "")
    assert "frame-src 'none'" in str(metas[0]["content"])
    assert "frame-src 'none'" in companion.PAGE_CSP
    source = (ROOT / "pastsearch" / "companion.py").read_text(encoding="utf-8")
    comment = source.index("# frame-src stays 'none' until click-to-load video players are built.")
    assert 0 < source.index("PAGE_CSP = (") - comment < 400, (
        "the video-player comment must sit on PAGE_CSP"
    )


# ------------------------------------------------------------------ no external load


def test_no_file_loads_anything_from_another_site() -> None:
    for name in ("index.html", "style.css"):
        assert not re.search(r"https?://", read(name), re.IGNORECASE), name
        assert "//" not in re.sub(r"/\*.*?\*/", "", read(name), flags=re.DOTALL).replace(
            "://", ""
        ), name
    script = read("app.js")
    found = re.findall(r"https?://\S*", script, re.IGNORECASE)
    assert found, "app.js must name the Wayback Machine prefix"
    for match in found:
        assert match.startswith("https://web.archive.org/web/"), match
    assert len(re.findall(r"https?://", script, re.IGNORECASE)) == script.count(
        "https://web.archive.org/web/"
    )


def test_index_html_refers_only_to_its_own_files() -> None:
    page = parse_page()
    refs = [
        attrs[key]
        for _, attrs in page.tags
        for key in ("src", "href", "action", "formaction", "srcset", "poster", "data")
        if key in attrs
    ]
    assert sorted(refs) == sorted(["app.js", "style.css", "data:,"])
    assert page.all("script") == [{"src": "app.js", "defer": None}]
    assert "".join(page.script_text).strip() == "", "no inline script"
    assert {"rel": "stylesheet", "href": "style.css"} in page.all("link")
    assert {"rel": "icon", "href": "data:,"} in page.all("link")
    metas = page.all("meta")
    assert {"name": "referrer", "content": "no-referrer"} in metas
    assert {"http-equiv": "x-dns-prefetch-control", "content": "off"} in metas
    for tag, attrs in page.tags:
        assert "style" not in attrs, tag
        assert not any(key.lower().startswith("on") for key in attrs), tag
        assert tag not in {"iframe", "object", "embed", "img", "base", "style", "frame"}, tag


def test_the_stylesheet_imports_nothing() -> None:
    css = read("style.css")
    assert "@import" not in css
    assert "url(" not in css.lower()
    assert "@font-face" not in css
    assert "prefers-color-scheme: dark" in css
    assert "prefers-reduced-motion: reduce" in css


# ------------------------------------------------------------------ the script


def test_app_js_has_no_unsafe_sink_and_one_fetch() -> None:
    script = read("app.js")
    for sink in UNSAFE_SINKS:
        assert sink not in script, sink
    assert script.count("fetch(") == 1
    assert "'use strict';" in script
    assert "Authorization" not in script, "the page sends no Authorization header"
    assert "localStorage" not in script and "sessionStorage" not in script
    assert "document.cookie" not in script
    assert 'referrerPolicy: "no-referrer"' in script
    assert 'credentials: "same-origin"' in script
    assert 'rel: "noopener noreferrer"' in script
    assert 'target: "_blank"' in script


def test_app_js_ends_with_its_module_form() -> None:
    script = read("app.js").rstrip()
    assert script.endswith('document.addEventListener("DOMContentLoaded", boot);\n}')
    exported = re.search(r"module\.exports = \{(.*?)\};", script, re.DOTALL)
    assert exported is not None
    names = {name.strip() for name in exported.group(1).split(",")}
    for name in (
        "h",
        "waybackHref",
        "labelWords",
        "citationText",
        "renderCard",
        "renderCoverage",
        "renderTimeline",
        "renderVoices",
        "renderTrails",
        "renderVersions",
        "renderReader",
    ):
        assert name in names, name


GUARDED_LISTENERS = (
    "el.addEventListener(type, guarded(handler));",
    'if (typeof overlayQuery.addEventListener === "function") overlayQuery.addEventListener("change", sync);',
    'else if (typeof overlayQuery.addListener === "function") overlayQuery.addListener(sync);',
    'window.addEventListener("unhandledrejection", (event) => {',
    'window.addEventListener("error", () => reportFault(null));',
    'document.addEventListener("DOMContentLoaded", boot);',
)


def listener_lines(script: str) -> list[str]:
    """Every line of app.js that registers an event listener, stripped."""
    return [
        line.strip() for line in script.splitlines() if re.search(r"\.add(Event)?Listener\(", line)
    ]


def test_every_event_handler_goes_through_the_guard() -> None:
    """A fault in a click or key handler is reported in the status line, never thrown to the console.

    Every handler is registered through on(), which wraps it in guarded(); the only other
    registrations are the guarded media-query listener, the two last-resort window listeners and
    the start of the page.
    """
    script = read("app.js")
    assert listener_lines(script) == list(GUARDED_LISTENERS)
    assert "const sync = guarded(() => syncInert());" in script
    assert "Promise.resolve().then(task).catch(reportFault);" in script
    # The control: one handler registered around the guard is seen.
    broken = script.replace(
        'on(byId("copy-path"), "click"', 'byId("copy-path").addEventListener("click"'
    )
    assert listener_lines(broken) != list(GUARDED_LISTENERS)


def test_the_page_checks_dates_as_the_tool_schemas_do() -> None:
    """The page refuses, without a call, the dates the API refuses (pattern, length and the
    calendar), so a mistyped period never costs a request that can only fail."""
    script = read("app.js")
    match = re.search(r"^const DATE_FORM = /(.+)/;$", script, re.MULTILINE)
    assert match is not None, "app.js has no DATE_FORM"
    limit = re.search(r"^const DATE_MAX_CHARS = (\d+);$", script, re.MULTILINE)
    assert limit is not None
    spec = tools.ToolRegistry().spec("search_past")
    for key in ("date_from", "date_to"):
        schema = spec.parameters["properties"][key]
        assert match.group(1) == schema["pattern"], key
        assert int(limit.group(1)) == schema["maxLength"], key
        assert schema["minLength"] == 4, "the pattern itself needs at least four digits"
    form = re.compile(match.group(1))
    registry = tools.ToolRegistry()
    dates = fixture("dates")
    assert set(dates) == {"accepted", "refused"} and dates["accepted"] and dates["refused"]
    for value in dates["accepted"]:
        assert form.fullmatch(value), value
        registry.validate("search_past", {"query": "x", "date_from": value})
        registry.validate("search_past", {"query": "x", "date_to": value})
    for value in dates["refused"]:
        with pytest.raises(ValueError):
            registry.validate("search_past", {"query": "x", "date_from": value})
    # Those the pattern alone lets through are what isDateForm's own range checks must refuse
    # (the node check asserts it does, on this same fixture).
    assert any(form.fullmatch(value) for value in dates["refused"]), (
        "the fixture tests the range checks"
    )
    assert "!isDateForm(question[key])" in script, "ask() checks both dates before calling"


# ------------------------------------------------------------------ the page's API calls


def test_api_calls_are_five_gets_of_the_registry() -> None:
    calls = api_calls()
    assert list(calls) == ["coverage", "search_past", "fetch", "history", "trails"]
    registry = tools.ToolRegistry()
    for name, call in calls.items():
        assert set(call) == {"method", "path", "params"}
        spec = registry.spec(name)
        assert call["method"] == "GET" and "GET" in spec.http_methods
        assert call["path"] == f"/v1/{name}"
        properties = list(spec.parameters["properties"])
        assert call["params"] == [p for p in properties if p in call["params"]], name
        assert set(call["params"]) <= set(properties), name
        assert spec.modes == frozenset({"shared", "local"}), name
        assert call["path"] in tools.route_names()


def test_api_calls_match_the_openapi_document() -> None:
    openapi = pytest.importorskip("pastsearch.openapi")
    document = openapi.build_openapi()
    for name, call in api_calls().items():
        operation = document["paths"][call["path"]][call["method"].lower()]
        query = [p["name"] for p in operation.get("parameters", []) if p["in"] == "query"]
        assert set(call["params"]) <= set(query), name


def test_the_api_calls_block_is_what_the_test_reads() -> None:
    """The control for the two tests above: a changed block is seen."""
    broken = read("app.js").replace('"path": "/v1/history"', '"path": "/v1/histories"')
    assert api_calls(broken)["history"]["path"] == "/v1/histories"
    with pytest.raises(json.JSONDecodeError):
        api_calls(read("app.js").replace('"params": []', "'params': []"))


# ------------------------------------------------------------------ static accessibility


def test_static_accessibility() -> None:
    page = parse_page()
    html = page.all("html")
    assert html == [{"lang": "en"}]
    assert len(page.all("h1")) == 1
    assert len(page.all("main")) == 1
    labels = {attrs.get("for") for attrs in page.all("label")}
    inputs = page.all("input")
    assert inputs
    for attrs in inputs:
        assert attrs.get("id") in labels, attrs
    for attrs in page.all("button"):
        assert attrs.get("type") in {"button", "submit"}, attrs
    assert any(attrs.get("aria-live") == "polite" for _, attrs in page.tags)
    ids = {attrs.get("id") for _, attrs in page.tags}
    for required in (
        "notice",
        "mode-line",
        "ask-form",
        "ask-query",
        "ask-from",
        "ask-to",
        "status",
        "summary",
        "coverage",
        "timeline",
        "voices",
        "controls",
        "results",
        "dead-pages",
        "reader",
        "path-list",
        "copy-path",
        "fatal",
        "boot-note",
    ):
        assert required in ids, required
    by_id = {attrs.get("id"): attrs for _, attrs in page.tags if attrs.get("id")}
    assert by_id["ask-query"]["maxlength"] == "500"
    assert by_id["ask-from"]["maxlength"] == "20"
    assert by_id["ask-to"]["maxlength"] == "20"
    assert by_id["status"]["aria-live"] == "polite"
    assert "hidden" not in by_id["boot-note"], "the boot note shows until the script starts"
    assert "hidden" in by_id["app"]


# ------------------------------------------------------------------ fixtures follow the API


@pytest.mark.parametrize("name", sorted(FIXTURE_TOOLS))
def test_fixtures_are_envelopes_with_the_tool_data_keys(name: str) -> None:
    env = fixture(name)
    assert list(env) == ENVELOPE_KEYS
    assert env["ok"] is True and env["error"] is None and env["api"] == envelope.API_VERSION
    assert list(env["data"]) == DATA_KEYS[FIXTURE_TOOLS[name]]
    assert json.loads(json.dumps(env, allow_nan=False)) == env


def test_the_error_fixture_is_an_error_envelope() -> None:
    env = fixture("error")
    assert list(env) == ENVELOPE_KEYS
    assert env["ok"] is False and env["data"] is None
    assert env["error"]["kind"] in envelope.ERROR_KINDS
    assert env["error"]["retry_after_s"] == 30
    assert envelope.http_status(env) == 429


def test_fixture_hits_have_exactly_the_fields_of_a_real_hit() -> None:
    page = Page(url="https://www.example.com/a.html", host="")
    keys = list(Hit(page=page, lane="local").to_dict())
    for name in ("search_past_shared", "search_past_local"):
        for hit in fixture(name)["data"]["hits"]:
            assert list(hit) == keys
            assert re.fullmatch(r"h[a-z2-7]{16}", hit["hit_id"])
        assert re.fullmatch(r"a[a-z2-7]{26}", fixture(name)["data"]["answer_id"])
    assert list(fixture("fetch_local")["data"]["page"]) == list(page.to_dict())


def test_shared_fixtures_hold_nothing_a_shared_server_withholds() -> None:
    sources = load_sources()
    shared = fixture("search_past_shared")
    assert tools.shared_leak(shared, sources, "search_past") is False
    assert tools.shared_leak(fixture("search_past_local"), sources, "search_past") is True, (
        "the control"
    )
    text = json.dumps(shared)
    for hit in shared["data"]["hits"]:
        assert hit["n_users"] is None and hit["evidence_basis"] != "bookmark"
    assert '"delicious"' not in json.dumps(shared["data"])
    local = fixture("search_past_local")
    assert any(hit["evidence_basis"] == "bookmark" for hit in local["data"]["hits"]), "the control"
    assert "javascript:" not in text


def test_the_hostile_fixture_holds_what_the_node_check_needs() -> None:
    hostile = fixture("hostile")
    assert set(hostile) == {"search_past", "fetch"}
    search_env, fetch_env = hostile["search_past"], hostile["fetch"]
    assert list(search_env["data"]) == DATA_KEYS["search_past"]
    assert list(fetch_env["data"]) == DATA_KEYS["fetch"]
    text = "\n".join(_strings(hostile))
    for needle in HOSTILE:
        assert needle in text, needle
    for hit in search_env["data"]["hits"]:
        assert hit["replay_url"] == "javascript:alert(1)"
        assert hit["capture_ts"] is None and hit["evidence_date"] is None
    assert search_env["data"]["archived_of_dead"] == []
    for field in ("title", "snippet", "voice", "host", "url"):
        assert any(
            any(n in str(hit[field]) for n in HOSTILE) for hit in search_env["data"]["hits"]
        ), field
    assert any(n in fetch_env["data"]["text"] for n in HOSTILE)
    assert any(n in note for note in fetch_env["data"]["notes"] for n in HOSTILE)


def _strings(value: Any) -> Iterator[str]:
    """Every string inside a JSON value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


# ------------------------------------------------------------------ the renderers, in node


def test_renderers_in_node() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    result = subprocess.run(
        [node, "tests/companion_node_check.js"],
        cwd=ROOT,
        timeout=60,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# ------------------------------------------------------------------ the real functions


PAGES = (
    (
        "https://www.example.com/garden/rain-barrel.html",
        "My rain barrel page. We set a rain barrel under the downspout and it filled in one storm.",
        "1999-05-02T10:20:00Z",
        "1998-11-03",
    ),
    (
        "https://news.example.org/2003/water/barrels.html",
        "Council offers rain barrels at cost. Residents may collect a rain barrel on Saturdays.",
        "2003-04-18T08:00:00Z",
        "2003-04-17",
    ),
    (
        "https://forum.example.net/thread/4411",
        "Overflow hose on my rain barrel keeps freezing. Drain the rain barrel before the frost.",
        "2004-02-09T21:15:00Z",
        None,
    ),
)
CDX_HEADER = ["urlkey", "timestamp", "original", "mimetype", "statuscode", "digest", "length"]


def _respond(request: httpx.Request) -> httpx.Response:
    """Only the Wayback Machine's CDX API answers (for history); anything else fails the test."""
    if request.url.host == "web.archive.org" and request.url.path == "/cdx/search/cdx":
        url = request.url.params["url"]
        key = url_key(url)
        rows = [
            CDX_HEADER,
            [key, "20030411070000", url, "text/html", "200", "AAAA", "2210"],
            [key, "20050102030405", url, "text/html", "200", "BBBB", "2650"],
        ]
        return httpx.Response(200, json=rows)
    raise AssertionError("a request left the process")


@pytest.fixture
def real(tmp_path: Path) -> Iterator[tuple[tools.ToolRunner, FakeServer]]:
    """A ToolRunner over the real retrieval functions (tools.BUILD2) and a store of three pages.

    Every lane but the local one is off, so nothing is sent; history's one CDX request is
    answered in process by an httpx.MockTransport.
    """
    clock = FakeClock()
    server = FakeServer(clock, _respond)
    cfg = Config(
        archive_root=tmp_path / "archive",
        models_root=tmp_path / "models",
        enable_arquivo=False,
        enable_hn=False,
        enable_commoncrawl=False,
        enable_delicious=False,
        asks_retention_days=0,
    )
    app = App(cfg, httpx.MockTransport(server), clock=clock, sleep=clock.sleep, wall_clock=clock)
    for url, text, capture_ts, dateline in PAGES:
        raw = f"<html><body><p>{text}</p></body></html>".encode()
        page = Page(url=url, host="", source="wayback", capture_ts=capture_ts, dateline=dateline,
                    digest=sha1_b32(raw))  # fmt: skip
        app.store.add_page(page, text, raw=raw)
    runner = tools.ToolRunner(app, tools.ToolRegistry(), tools.BUILD2, caller_upstream_per_day=0)
    try:
        yield runner, server
    finally:
        runner.close(close_app=True)


def _page_call(
    runner: tools.ToolRunner, name: str, params: dict[str, Any], mode: str
) -> dict[str, Any]:
    """One call as the page makes it: only the API_CALLS parameters, as query text, from GET."""
    allowed = api_calls()[name]["params"]
    assert set(params) <= set(allowed)
    pairs = [(key, str(value)) for key, value in params.items() if value not in (None, "")]
    args = runner.registry.from_query(name, pairs)
    outcome = asyncio.run(runner.call(name, args, mode=mode, deadline_s=60.0))
    return outcome.envelope


# Dicts whose keys are data (lane names, labels, a lane's own extras), not a shape.
FREE_FORM = frozenset(
    {"extra", "labels", "counts", "freshness", "holds", "lane_requests_left_today"}
)


def _keys_like(real_value: Any, fixture_value: Any, where: str) -> None:
    """The real value has the fixture's keys, in the same order, at every level of dicts."""
    if isinstance(fixture_value, dict):
        assert isinstance(real_value, dict), where
        assert list(real_value) == list(fixture_value), where
        for key in fixture_value:
            if key in FREE_FORM:
                continue
            if fixture_value[key] is not None and real_value[key] is not None:
                _keys_like(real_value[key], fixture_value[key], f"{where}.{key}")
    elif isinstance(fixture_value, list) and fixture_value and isinstance(fixture_value[0], dict):
        assert isinstance(real_value, list), where
        for item in real_value:
            _keys_like(item, fixture_value[0], f"{where}[]")


def test_the_page_calls_on_the_real_functions_give_the_fixture_shapes(
    real: tuple[tools.ToolRunner, FakeServer],
) -> None:
    runner, server = real
    cov = _page_call(runner, "coverage", {}, "shared")
    assert cov["ok"], cov["error"]
    assert list(cov["data"]) == DATA_KEYS["coverage"]
    assert cov["data"]["questions_kept_days"] == 0
    assert cov["data"]["capabilities"]["full_text"] is False
    _keys_like(cov["data"]["lanes"], fixture("coverage")["data"]["lanes"], "coverage.lanes")
    _keys_like(
        cov["data"]["fetch_steps"],
        fixture("coverage")["data"]["fetch_steps"],
        "coverage.fetch_steps",
    )
    _keys_like(cov["data"]["exclusions"], {"version": "", "freshness": None}, "coverage.exclusions")

    found = _page_call(
        runner,
        "search_past",
        {"query": "rain barrel", "date_from": "1999", "date_to": "2005", "limit": 30},
        "shared",
    )
    assert found["ok"], found["error"]
    data = found["data"]
    assert len(data["hits"]) >= 2
    _keys_like(data, fixture("search_past_shared")["data"], "search_past.data")
    for key in ("lanes", "hits", "window", "remote", "exclusions", "evidence_thin", "notes"):
        assert key in found["coverage"], key
    assert {"used", "left_undone"} <= set(found["coverage"]["remote"])
    _keys_like(
        found["coverage"]["lanes"]["local"],
        fixture("search_past_shared")["coverage"]["lanes"]["local"],
        "lane",
    )
    assert data["timeline"], "dated hits in the window give a timeline"
    assert server.calls == 0

    first = data["hits"][0]
    when = re.sub(r"[^0-9]", "", first["capture_ts"])[:14]
    for mode, has_text in (("local", True), ("shared", False)):
        page = _page_call(
            runner, "fetch", {"url": first["url"], "when": when, "max_chars": 20000}, mode
        )
        assert page["ok"], page["error"]
        _keys_like(page["data"], fixture("fetch_local")["data"], "fetch.data")
        assert bool(page["data"]["text"]) is has_text, mode
        assert page["data"]["fetched_via"] == "local"
    assert server.calls == 0

    trail = _page_call(
        runner,
        "trails",
        {"answer_id": data["answer_id"], "hit_id": first["hit_id"], "limit": 20},
        "shared",
    )
    assert trail["ok"], trail["error"]
    assert list(trail["data"]) == DATA_KEYS["trails"]
    if trail["data"]["trails"]:
        _keys_like(trail["data"]["trails"], fixture("trails")["data"]["trails"], "trails")
    assert server.calls == 0

    versions = _page_call(
        runner, "history", {"answer_id": data["answer_id"], "hit_id": first["hit_id"]}, "shared"
    )
    assert versions["ok"], versions["error"]
    _keys_like(versions["data"], fixture("history")["data"], "history.data")
    assert [v["first_ts"] for v in versions["data"]["versions"]] == [
        "20030411070000",
        "20050102030405",
    ]
    for version in versions["data"]["versions"]:
        assert version["replay_url"].startswith("https://web.archive.org/web/")
    assert versions["coverage"]["lanes"]["wayback"]["status"] == "searched"
    assert server.hosts() == ["web.archive.org"], (
        "history made its one CDX request and nothing else did"
    )


def test_the_page_calls_through_the_http_routes(
    real: tuple[tools.ToolRunner, FakeServer], tmp_path: Path
) -> None:
    """The page's own requests, through the real routes and gate, as the browser sends them."""
    api = pytest.importorskip("pastsearch.api")
    pytest.importorskip("pastsearch.openapi")
    from pastsearch import httpsec
    from pastsearch.keys import KeyStore

    runner, server = real
    keystore = KeyStore(
        tmp_path / "keys.db",
        {"anonymous": {"per_minute": 0, "per_day": 0}, "free": {"per_minute": 0, "per_day": 0},
         "operator": {"per_minute": 0, "per_day": 0}},
        clock=FakeClock(),
        routes=tools.route_names(),
    )  # fmt: skip
    try:
        settings = httpsec.ServerSettings.from_config(runner.app.cfg)
        gate = httpsec.Gate(runner.app.cfg, keystore)
        asgi = api.build_app(runner, gate, settings=settings, extra_routes=companion.routes())
        headers = {"Accept": "application/json", "Sec-Fetch-Site": "same-origin"}
        with TestClient(asgi) as client:
            page = client.get("/")
            assert page.status_code == 200
            assert page.headers["content-security-policy"] == companion.PAGE_CSP
            calls = api_calls()
            cov = client.get(calls["coverage"]["path"], headers=headers)
            assert cov.status_code == 200 and cov.json()["ok"] is True
            found = client.get(
                calls["search_past"]["path"],
                params={
                    "query": "rain barrel",
                    "date_from": "1999",
                    "date_to": "2005",
                    "limit": "30",
                },
                headers=headers,
            ).json()
            assert found["ok"] is True
            hit = found["data"]["hits"][0]
            ids = {"answer_id": found["data"]["answer_id"], "hit_id": hit["hit_id"]}
            when = re.sub(r"[^0-9]", "", hit["capture_ts"])[:14]
            fetched = client.get(
                calls["fetch"]["path"],
                params={"url": hit["url"], "when": when, "max_chars": "20000"},
                headers=headers,
            ).json()
            assert fetched["ok"] is True and fetched["data"]["text"] == "", "shared: no stored text"
            assert client.get(
                calls["trails"]["path"], params={**ids, "limit": "20"}, headers=headers
            ).json()["ok"]
            assert client.get(calls["history"]["path"], params=ids, headers=headers).json()["ok"]
            refused = client.get(
                calls["search_past"]["path"], params={"query": "x", "date_from": "1999", "q": "y"}
            )
            assert refused.status_code == 400, (
                "a parameter the page does not send is refused, not ignored"
            )
    finally:
        keystore.close()
    assert server.hosts() == ["web.archive.org"]
