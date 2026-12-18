"""Every example in docs/ and examples/ is run against the demo server.

docs/api.md holds curl examples, each a fenced ``sh`` block with one ``curl`` command,
followed by the server's response: a fenced ``json`` block (compared as JSON) or, for a
streamed chat, a fenced ``text`` block (the server-sent events, compared line by line).
examples/curl.sh holds the same kind of commands. Every command is run with Starlette's
TestClient against ``mock.build_demo(mode="shared", plans=mock.UNLIMITED_PLANS)`` as an
anonymous shared-mode caller, and every response is compared after normalising what
changes from run to run or release to release (see ``normalise``).

Matching rules for a documented response (``match``):
- a list whose last item is the string "..." matches a live list that starts with the
  documented items;
- an object with the key "..." matches a live object that holds the other documented keys
  with matching values (the rest is left out of the document);
- everything else must be equal.

The documents are written from the demo's real answers. When the demo's data or the code
changes on purpose, run ``python -m tests.test_docs_examples --regen`` from the
repository root: it rewrites the response blocks of docs/api.md from the live demo,
keeping each block's "..." shortenings. Read the diff before committing it.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import importlib.util
import json
import re
import shlex
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
EXAMPLES = ROOT / "examples"
API_DOC = DOCS / "api.md"
CURL_SH = EXAMPLES / "curl.sh"
BASE_URL = "http://127.0.0.1:8000"
OWN_DOCS: tuple[str, ...] = ("api.md", "mcp.md", "companion.md", "deploy.md")
OWN_EXAMPLES: tuple[str, ...] = (
    "README.md",
    "curl.sh",
    "python_client.py",
    "mcp_client.json",
    "openai_chat.py",
    "openai_frontend.md",
)
ELLIPSIS = "..."
FORBIDDEN_PHRASES: tuple[str, ...] = ("nothing is stored", "stores nothing")
NOT_BUILT_SENTENCE = (
    "The image has not been built on the machine where this was written: "
    "Docker is not available there."
)
DEPLOY_NAMES: tuple[str, ...] = (
    "asks_retention_days",
    "trusted_proxies",
    "Sec-Fetch-Site",
    "api_caller_upstream_per_day",
    "api_connection_max",
)
API_NAMES: tuple[str, ...] = ("questions_kept_days", "asks_retention_days")
# Built in code so that this file itself holds neither character.
DASHES: tuple[str, ...] = (chr(0x2014), chr(0x2013))

_FENCE_RE = re.compile(r"^```([A-Za-z0-9_-]*)[ \t]*\n(.*?)^```[ \t]*$", re.MULTILINE | re.DOTALL)
_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])pastsearch/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+\.py\b")


# ------------------------------------------------------------------ parsing


@dataclass(frozen=True)
class Block:
    """One fenced block: its language, its body and where the body sits in the text."""

    lang: str
    body: str
    start: int  # offset of the body's first character
    end: int  # offset just after the body's last character
    line: int  # line number of the opening fence


@dataclass(frozen=True)
class Curl:
    """A curl command of the documented subset: -s, -X METHOD, -H 'Name: value', -d '<data>', URL."""

    method: str
    url: str
    headers: tuple[tuple[str, str], ...]
    data: str | None


@dataclass(frozen=True)
class Example:
    """A curl command of docs/api.md and the response block that follows it."""

    curl: Curl
    lang: str  # "json" or "text"
    expected: str
    block: Block
    line: int


def fenced_blocks(text: str) -> list[Block]:
    """Every fenced block of a Markdown text, in order."""
    blocks = []
    for match in _FENCE_RE.finditer(text):
        line = text.count("\n", 0, match.start()) + 1
        blocks.append(Block(match.group(1), match.group(2), match.start(2), match.end(2), line))
    return blocks


def parse_curl(command: str) -> Curl:
    """One curl command (continuation lines already joined) as a Curl.

    ValueError for anything outside the subset: another option, a second URL, a URL that is
    not single-quoted or does not start with BASE_URL + "/", white space in the URL, a
    header without a colon, or a -d body that is not JSON.
    """
    tokens = shlex.split(command, posix=True)
    if not tokens or tokens[0] != "curl":
        raise ValueError("an example must be one curl command")
    method: str | None = None
    headers: list[tuple[str, str]] = []
    data: str | None = None
    url: str | None = None
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "-s":
            index += 1
        elif token in ("-X", "-H", "-d"):
            if index + 1 >= len(tokens):
                raise ValueError(f"{token} needs a value")
            value = tokens[index + 1]
            if token == "-X":
                method = value
            elif token == "-H":
                name, colon, rest = value.partition(":")
                if not colon or not name.strip():
                    raise ValueError("a header must read 'Name: value'")
                headers.append((name.strip(), rest.strip()))
            else:
                json.loads(value)  # a -d body is always JSON in these documents
                data = value
            index += 2
        elif token.startswith("-"):
            raise ValueError(f"option {token} is outside the documented subset")
        else:
            if url is not None:
                raise ValueError("an example names one URL")
            url = token
            index += 1
    if url is None:
        raise ValueError("an example needs a URL")
    if not url.startswith(BASE_URL + "/") or f"'{url}'" not in command:
        raise ValueError("the URL must be single-quoted and start with " + BASE_URL + "/")
    if any(c.isspace() for c in url):
        raise ValueError("the URL must not hold white space (curl does not encode it)")
    if method is None:
        method = "POST" if data is not None else "GET"
    return Curl(method, url, tuple(headers), data)


def join_continuations(text: str) -> str:
    """Shell text with each backslash-newline removed, as the shell reads it."""
    return re.sub(r"\\\n[ \t]*", " ", text)


def doc_examples(text: str) -> list[Example]:
    """Each ``sh`` block holding a curl command, with the fenced block that follows it.

    ValueError when a curl block is not followed by a ``json`` or ``text`` block, or holds
    more than one command.
    """
    blocks = fenced_blocks(text)
    examples = []
    for index, block in enumerate(blocks):
        if block.lang != "sh":
            continue
        commands = [c for c in join_continuations(block.body).splitlines() if c.strip()]
        if len(commands) != 1:
            raise ValueError(f"line {block.line}: an sh block holds exactly one curl command")
        if index + 1 >= len(blocks) or blocks[index + 1].lang not in ("json", "text"):
            raise ValueError(f"line {block.line}: a curl example is followed by its response")
        following = blocks[index + 1]
        examples.append(
            Example(parse_curl(commands[0]), following.lang, following.body, following, block.line)
        )
    return examples


def script_commands(text: str) -> list[Curl]:
    """The curl commands of a shell script of the documented form; ValueError for any other
    line than the shebang, ``set -eu``, comments, blank lines and curl commands."""
    lines = join_continuations(text).splitlines()
    if not lines or lines[0] != "#!/bin/sh":
        raise ValueError("the script must start with #!/bin/sh")
    commands = []
    for line in lines[1:]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped == "set -eu":
            continue
        commands.append(parse_curl(stripped))
    return commands


# ------------------------------------------------------------------ comparing


def _is_envelope(value: Any) -> bool:
    return isinstance(value, dict) and {"ok", "api", "version"} <= set(value)


def normalise(value: Any) -> Any:
    """A copy of a live response with what changes between runs and releases replaced.

    The ``version`` of every envelope (the top-level one, and the one a chat completion
    carries in ``x_pastsearch``) becomes "<version>"; an ``id`` that starts with
    ``chatcmpl-`` becomes "<id>"; ``created`` becomes 0.
    """
    if isinstance(value, list):
        return [normalise(item) for item in value]
    if not isinstance(value, dict):
        return value
    out = {key: normalise(item) for key, item in value.items()}
    if _is_envelope(out):
        out["version"] = "<version>"
    if isinstance(out.get("id"), str) and out["id"].startswith("chatcmpl-"):
        out["id"] = "<id>"
    if isinstance(out.get("created"), int) and not isinstance(out.get("created"), bool):
        out["created"] = 0
    return out


def match(doc: Any, live: Any, path: str = "$") -> list[str]:
    """Where a documented value differs from a live one (empty when they match)."""
    if isinstance(doc, list):
        if not isinstance(live, list):
            return [f"{path}: expected a list"]
        if doc and doc[-1] == ELLIPSIS:
            head = doc[:-1]
            if len(live) < len(head):
                return [f"{path}: the live list is shorter than the documented one"]
            pairs = zip(head, live[: len(head)], strict=True)
        else:
            if len(doc) != len(live):
                return [f"{path}: {len(doc)} items documented, {len(live)} live"]
            pairs = zip(doc, live, strict=True)
        problems: list[str] = []
        for number, (d, v) in enumerate(pairs):
            problems.extend(match(d, v, f"{path}[{number}]"))
        return problems
    if isinstance(doc, dict):
        if not isinstance(live, dict):
            return [f"{path}: expected an object"]
        shortened = doc.get(ELLIPSIS) == ELLIPSIS
        keys = [key for key in doc if key != ELLIPSIS] if shortened else list(doc)
        problems = []
        if not shortened and set(doc) != set(live):
            missing = sorted(set(live) - set(doc))
            extra = sorted(set(doc) - set(live))
            problems.append(f"{path}: keys differ (live only {missing}, documented only {extra})")
        for key in keys:
            if key not in live:
                problems.append(f"{path}.{key}: not in the live response")
                continue
            problems.extend(match(doc[key], live[key], f"{path}.{key}"))
        return problems
    if doc != live:
        return [f"{path}: documented {doc!r}, live {live!r}"[:400]]
    return []


def shape_like(old: Any, live: Any) -> Any:
    """The live value in the documented value's shape: its "..." shortenings are kept, and a
    new list longer than three items keeps two and "..." (used by --regen)."""
    if isinstance(live, list):
        if isinstance(old, list) and old and old[-1] == ELLIPSIS:
            keep = len(old) - 1
            return [shape_like(o, v) for o, v in zip(old[:keep], live[:keep], strict=False)] + [
                ELLIPSIS
            ]
        if isinstance(old, list) and len(old) == len(live):
            return [shape_like(o, v) for o, v in zip(old, live, strict=True)]
        if len(live) > 3:
            return [shape_like(None, v) for v in live[:2]] + [ELLIPSIS]
        return [shape_like(None, v) for v in live]
    if isinstance(live, dict):
        if isinstance(old, dict) and old.get(ELLIPSIS) == ELLIPSIS:
            out = {k: shape_like(old[k], live[k]) for k in old if k != ELLIPSIS and k in live}
            out[ELLIPSIS] = ELLIPSIS
            return out
        old_map = old if isinstance(old, dict) else {}
        return {k: shape_like(old_map.get(k), v) for k, v in live.items()}
    return live


def drop_measured(value: Any) -> Any:
    """The value with every ``ms`` that holds a number left out (the object gets "..."), since a
    measured time differs from run to run (used by --regen)."""
    if isinstance(value, list):
        return [drop_measured(item) for item in value]
    if not isinstance(value, dict):
        return value
    out = {key: drop_measured(item) for key, item in value.items() if key != ELLIPSIS}
    measured = isinstance(out.get("ms"), int | float) and not isinstance(out.get("ms"), bool)
    if measured:
        del out["ms"]
    if measured or value.get(ELLIPSIS) == ELLIPSIS:
        out[ELLIPSIS] = ELLIPSIS
    return out


def sse_lines(text: str) -> list[Any]:
    """The non-empty lines of an event stream; a ``data: {...}`` line as its parsed JSON."""
    out: list[Any] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if line.startswith("data: {"):
            out.append(json.loads(line[len("data: ") :]))
        else:
            out.append(line)
    return out


def render_sse(items: list[Any]) -> str:
    """Event-stream lines as documented: compact JSON, one blank line after each event."""
    lines = []
    for item in items:
        if isinstance(item, str):
            lines.append(item)
        else:
            text = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
            lines.append("data: " + text)
        lines.append("")
    return "\n".join(lines)


# ------------------------------------------------------------------ running


def run_curl(client: Any, curl: Curl) -> Any:
    """Send a Curl through an httpx-compatible client as curl would (curl's -d without a
    Content-Type header sends application/x-www-form-urlencoded)."""
    headers = dict(curl.headers)
    content = None
    if curl.data is not None:
        content = curl.data.encode("utf-8")
        if not any(name.lower() == "content-type" for name in headers):
            headers["Content-Type"] = "application/x-www-form-urlencoded"
    return client.request(curl.method, curl.url, headers=headers, content=content)


def live_value(response: Any, lang: str) -> Any:
    """The normalised live response: parsed JSON, or the event-stream lines."""
    if lang == "json":
        return normalise(response.json())
    return [normalise(item) for item in sse_lines(response.text)]


def load_example_module(name: str) -> ModuleType:
    """Import examples/<name> by its path (examples/ is not a package)."""
    path = EXAMPLES / name
    spec = importlib.util.spec_from_file_location(f"pastsearch_example_{path.stem}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def demo_client() -> Iterator[Any]:
    """One TestClient on the shared-mode demo, lifespan entered, as an anonymous caller."""
    mock = importlib.import_module("pastsearch.mock")
    from starlette.testclient import TestClient

    demo = mock.build_demo(mode="shared", plans=mock.UNLIMITED_PLANS)
    try:
        with TestClient(demo.asgi, base_url=BASE_URL) as client:
            yield client
    finally:
        demo.close()


def own_files() -> list[Path]:
    return [DOCS / name for name in OWN_DOCS] + [EXAMPLES / name for name in OWN_EXAMPLES]


def section_of(text: str, heading: str) -> str:
    """The text under a Markdown heading line, up to the next heading of the same or a higher level."""
    lines = text.splitlines()
    level = len(heading) - len(heading.lstrip("#"))
    try:
        start = lines.index(heading)
    except ValueError:
        return ""
    out = []
    for line in lines[start + 1 :]:
        stripped = line.lstrip("#")
        if line.startswith("#") and len(line) - len(stripped) <= level and stripped.startswith(" "):
            break
        out.append(line)
    return "\n".join(out)


# ------------------------------------------------------------------ fixtures


@dataclass
class DocSession:
    """The demo client of this module and how many examples of docs/api.md it has run, in order.

    Some examples use what an earlier one made (``trails`` and ``history`` by the answer id of
    the ``search_past`` example before them), so every example is run after all the ones
    above it, even when a single test is selected.
    """

    client: Any
    ran: int = 0

    def run_through(self, examples: list[Example], index: int) -> Any:
        """Run examples[ran:index] (answers unread), then examples[index]; returns its response."""
        for earlier in examples[self.ran : index]:
            run_curl(self.client, earlier.curl)
        response = run_curl(self.client, examples[index].curl)
        self.ran = max(self.ran, index + 1)
        return response


@pytest.fixture(scope="module")
def demo() -> Iterator[Any]:
    pytest.importorskip("pastsearch.mock")
    with demo_client() as client:
        yield client


@pytest.fixture(scope="module")
def doc_session(demo: Any) -> DocSession:
    return DocSession(demo)


def _api_examples() -> list[Example]:
    if not API_DOC.is_file():
        return []
    return doc_examples(API_DOC.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ the harness itself


def test_the_curl_parser_reads_the_subset() -> None:
    curl = parse_curl(
        "curl -s -X POST -H 'Content-Type: application/json' "
        "-d '{\"query\": \"rain barrels\"}' 'http://127.0.0.1:8000/v1/search'"
    )
    assert curl == Curl(
        "POST",
        "http://127.0.0.1:8000/v1/search",
        (("Content-Type", "application/json"),),
        '{"query": "rain barrels"}',
    )
    assert parse_curl("curl -s 'http://127.0.0.1:8000/healthz'").method == "GET"
    assert parse_curl("curl -s -d '{}' 'http://127.0.0.1:8000/v1/coverage'").method == "POST"


@pytest.mark.parametrize(
    "command",
    [
        "wget 'http://127.0.0.1:8000/healthz'",
        "curl -i 'http://127.0.0.1:8000/healthz'",
        "curl -s http://127.0.0.1:8000/healthz",
        "curl -s 'https://web.archive.org/web/2004/http://www.example.com/'",
        "curl -s 'http://127.0.0.1:8000/v1/search?query=rain barrels'",
        "curl -s -d 'not json' 'http://127.0.0.1:8000/v1/search'",
        "curl -s -H 'NoColon' 'http://127.0.0.1:8000/healthz'",
        "curl -s 'http://127.0.0.1:8000/healthz' 'http://127.0.0.1:8000/healthz'",
    ],
)
def test_the_curl_parser_refuses_what_is_outside_the_subset(command: str) -> None:
    with pytest.raises(ValueError):
        parse_curl(command)


def test_a_curl_block_must_be_followed_by_its_response() -> None:
    text = "```sh\ncurl -s 'http://127.0.0.1:8000/healthz'\n```\n\nno response\n"
    with pytest.raises(ValueError):
        doc_examples(text)
    good = text.replace("no response", '```json\n{"ok": true}\n```')
    [example] = doc_examples(good)
    assert example.lang == "json" and json.loads(example.expected) == {"ok": True}


def test_continuation_lines_are_joined() -> None:
    text = "```sh\ncurl -s \\\n  'http://127.0.0.1:8000/healthz'\n```\n```json\n{}\n```\n"
    [example] = doc_examples(text)
    assert example.curl.url == "http://127.0.0.1:8000/healthz"


def test_match_rules() -> None:
    assert match([1, 2, ELLIPSIS], [1, 2, 3, 4]) == []
    assert match([1, 9, ELLIPSIS], [1, 2, 3]) != []
    assert match([1, 2], [1, 2, 3]) != []
    assert match({"a": 1, ELLIPSIS: ELLIPSIS}, {"a": 1, "b": 2}) == []
    assert match({"a": 1}, {"a": 1, "b": 2}) != []
    assert match({"a": 1, ELLIPSIS: ELLIPSIS}, {"a": 2, "b": 2}) != []
    assert match({"a": [1, ELLIPSIS]}, {"a": [1, 2]}) == []
    assert match("x", "y") != []


def test_normalise_replaces_only_what_varies() -> None:
    live = {
        "id": "chatcmpl-0123456789abcdef01234567",
        "created": 1765000000,
        "x_pastsearch": {"ok": True, "data": {"id": "p01"}, "api": "v1", "version": "9.9.9"},
    }
    assert normalise(live) == {
        "id": "<id>",
        "created": 0,
        "x_pastsearch": {"ok": True, "data": {"id": "p01"}, "api": "v1", "version": "<version>"},
    }


def test_shape_like_keeps_shortenings() -> None:
    old = {"a": [1, ELLIPSIS], "b": {"c": 1, ELLIPSIS: ELLIPSIS}}
    live = {"a": [5, 6, 7], "b": {"c": 2, "d": 3}, "e": [1, 2, 3, 4, 5]}
    assert shape_like(old, live) == {
        "a": [5, ELLIPSIS],
        "b": {"c": 2, ELLIPSIS: ELLIPSIS},
        "e": [1, 2, ELLIPSIS],
    }


def test_drop_measured_leaves_out_numeric_times_only() -> None:
    live = {"lanes": {"a": {"hits": 1, "ms": 3}, "b": {"hits": 0, "ms": None}}, "x": [{"ms": 0.5}]}
    assert drop_measured(live) == {
        "lanes": {"a": {"hits": 1, ELLIPSIS: ELLIPSIS}, "b": {"hits": 0, "ms": None}},
        "x": [{ELLIPSIS: ELLIPSIS}],
    }
    assert match(drop_measured(live), live) == []


def test_curl_without_content_type_sends_a_form_as_curl_does() -> None:
    sent: dict[str, Any] = {}

    class Recorder:
        def request(self, method: str, url: str, **kwargs: Any) -> None:
            sent.update(kwargs, method=method, url=url)

    run_curl(Recorder(), parse_curl("curl -s -d '{}' 'http://127.0.0.1:8000/v1/coverage'"))
    assert sent["headers"]["Content-Type"] == "application/x-www-form-urlencoded"


# ------------------------------------------------------------------ docs/api.md


def test_api_doc_has_examples() -> None:
    assert len(_api_examples()) >= 20


_EXAMPLES = _api_examples()


@pytest.mark.parametrize(
    "index",
    range(len(_EXAMPLES)),
    ids=[f"line{e.line}-{urlsplit(e.curl.url).path}" for e in _EXAMPLES],
)
def test_every_api_doc_example_answers_as_documented(doc_session: DocSession, index: int) -> None:
    example = _EXAMPLES[index]
    response = doc_session.run_through(_EXAMPLES, index)
    live = live_value(response, example.lang)
    if example.lang == "json":
        documented = json.loads(example.expected)
    else:
        documented = sse_lines(example.expected)
    assert match(documented, live) == [], f"docs/api.md line {example.line}"


def test_no_documented_answer_pins_a_measured_time() -> None:
    """A lane's ``ms`` is measured with the clock, so a document may show it only as null or
    leave it out ("..."); a number there would make the example fail at random."""
    for example in _EXAMPLES:
        if example.lang == "json":
            assert not re.search(r'"ms":\s*[0-9]', example.expected), f"line {example.line}"


def test_every_route_of_the_api_has_an_example() -> None:
    openapi = pytest.importorskip("pastsearch.openapi")
    documented = {urlsplit(e.curl.url).path for e in _api_examples()}
    assert set(openapi.build_openapi()["paths"]) <= documented


def test_every_parameter_table_follows_the_schema() -> None:
    tools = pytest.importorskip("pastsearch.tools")
    text = API_DOC.read_text(encoding="utf-8")
    registry = tools.ToolRegistry()
    for name in registry.names():
        section = section_of(text, f"### `/v1/{name}`")
        assert section, f"no section for /v1/{name}"
        for row in parameter_rows(registry.spec(name).parameters):
            assert row in section, f"/v1/{name}: missing row {row}"


def type_words(schema: Mapping[str, Any]) -> str:
    """The type column of a parameter table: JSON types in words, then the allowed values."""
    kinds = schema.get("type")
    kinds = [kinds] if isinstance(kinds, str) else list(kinds or [])
    names = {"string": "text", "integer": "integer", "array": "list", "object": "object"}
    words = " or ".join(names.get(kind, kind) for kind in kinds if kind != "null")
    if "enum" in schema:
        words += " (" + ", ".join(schema["enum"]) + ")"
    items = schema.get("items")
    if isinstance(items, Mapping) and "enum" in items:
        words += " of " + ", ".join(items["enum"])
    return words


def parameter_rows(schema: Mapping[str, Any]) -> list[str]:
    """The rows of a parameter table as docs/api.md writes them: name, type, default, meaning."""
    rows = []
    required = set(schema.get("required", []))
    for prop, sub in schema["properties"].items():
        if prop in required:
            default = "required"
        elif "default" in sub:
            default = f"`{json.dumps(sub['default'])}`"
        else:
            default = "none"
        rows.append(f"| `{prop}` | {type_words(sub)} | {default} | {sub['description']} |")
    return rows


def test_api_doc_names_the_kept_questions() -> None:
    text = API_DOC.read_text(encoding="utf-8")
    for name in API_NAMES:
        assert name in text, name


# ------------------------------------------------------------------ examples/curl.sh


def test_curl_script_has_the_documented_form() -> None:
    commands = script_commands(CURL_SH.read_text(encoding="utf-8"))
    assert len(commands) >= 8
    assert "set -eu" in CURL_SH.read_text(encoding="utf-8").splitlines()[1:3]


def test_every_curl_script_command_answers(demo: Any) -> None:
    for curl in script_commands(CURL_SH.read_text(encoding="utf-8")):
        response = run_curl(demo, curl)
        assert response.status_code == 200, curl.url
        if response.headers["content-type"].startswith("application/json"):
            body = response.json()
            if _is_envelope(body):
                assert body["ok"] is True, curl.url


# ------------------------------------------------------------------ examples/*.py


def test_python_client_example_runs_on_the_demo(demo: Any) -> None:
    module = load_example_module("python_client.py")
    results = module.main(http=demo)
    assert set(results) == {"coverage", "search_past", "trails", "history", "answer_past"}
    assert all(env["ok"] is True for env in results.values())
    assert results["search_past"]["data"]["hits"]
    assert results["answer_past"]["data"]["text"]


def test_openai_chat_example_runs_on_the_demo(demo: Any) -> None:
    module = load_example_module("openai_chat.py")
    results = module.main(http=demo)
    completion = results["completion"]
    content = completion["choices"][0]["message"]["content"]
    assert content
    assert completion["x_pastsearch"]["ok"] is True
    assert results["streamed_text"] == content
    assert results["chunks"][-1]["x_pastsearch"]["ok"] is True


def test_openai_chat_stream_reader_needs_done() -> None:
    module = load_example_module("openai_chat.py")
    with pytest.raises(ValueError):
        module.read_stream(['data: {"choices": []}'])


# ------------------------------------------------------------------ MCP


MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def test_mcp_client_configuration_lists_the_shared_tools(demo: Any) -> None:
    tools = pytest.importorskip("pastsearch.tools")
    config = json.loads((EXAMPLES / "mcp_client.json").read_text(encoding="utf-8"))
    url = config["mcpServers"]["pastsearch"]["url"]
    assert url.startswith(BASE_URL + "/") and urlsplit(url).path == "/mcp"
    init = demo.post(
        url,
        headers=MCP_HEADERS,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "docs-test", "version": "0"},
            },
        },
    )
    assert init.status_code == 200
    version = init.json()["result"]["protocolVersion"]
    listed = demo.post(
        url,
        headers={**MCP_HEADERS, "mcp-protocol-version": version},
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    names = [tool["name"] for tool in listed.json()["result"]["tools"]]
    assert names == list(tools.ToolRegistry().names("shared"))
    assert len(names) == 9 and "host_as_of" not in names


def test_mcp_doc_holds_every_tool_description_for_its_mode() -> None:
    tools = pytest.importorskip("pastsearch.tools")
    mcp_server = pytest.importorskip("pastsearch.mcp_server")
    text = (DOCS / "mcp.md").read_text(encoding="utf-8")
    registry = tools.ToolRegistry()
    for mode in ("shared", "local"):
        section = section_of(text, f"### Tools in {mode} mode")
        assert section, mode
        for name in registry.names(mode):
            spec = registry.spec(name)
            assert f"`{name}`" in section, (mode, name)
            assert spec.title in section, (mode, name)
            assert spec.description_for(mode) in section, (mode, name)
    assert "host_as_of" not in section_of(text, "### Tools in shared mode")
    assert mcp_server.INSTRUCTIONS in text
    assert "http://127.0.0.1:8000/mcp" in text


# ------------------------------------------------------------------ the other documents


def test_deploy_doc_holds_the_required_sentence_and_names() -> None:
    text = (DOCS / "deploy.md").read_text(encoding="utf-8")
    assert NOT_BUILT_SENTENCE in text
    for name in DEPLOY_NAMES:
        assert name in text, name
    for heading in (
        "## Local mode is for one machine",
        "## Reverse proxies and `trusted_proxies`",
        "## Limits",
        "## Questions",
    ):
        assert heading in text.splitlines(), heading


def test_companion_doc_lists_the_page_calls() -> None:
    text = (DOCS / "companion.md").read_text(encoding="utf-8")
    for path in ("/v1/coverage", "/v1/search_past", "/v1/fetch", "/v1/history", "/v1/trails"):
        assert f"`{path}`" in text, path
    assert "questions_kept_days" in text


def test_companion_doc_names_every_call_of_the_page() -> None:
    js = ROOT / "pastsearch" / "web" / "app.js"
    if not js.is_file():
        pytest.skip("pastsearch/web/app.js is not there yet")
    source = js.read_text(encoding="utf-8")
    block = source.split("/* API_CALLS:BEGIN */", 1)[1].split("/* API_CALLS:END */", 1)[0]
    text = (DOCS / "companion.md").read_text(encoding="utf-8")
    for call in json.loads(block).values():
        assert f"`{call['path']}`" in text, call["path"]


def test_no_document_or_example_says_nothing_is_stored() -> None:
    files = [p for p in DOCS.rglob("*") if p.is_file()]
    files += [p for p in EXAMPLES.rglob("*") if p.is_file()]
    assert files
    for path in files:
        text = path.read_text(encoding="utf-8").lower()
        for phrase in FORBIDDEN_PHRASES:
            assert phrase not in text, f"{path.name}: {phrase}"


@pytest.mark.parametrize("path", own_files(), ids=lambda p: p.name)
def test_own_files_exist_and_hold_no_em_or_en_dash(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert text.strip()
    for dash in DASHES:
        assert dash not in text, f"{path.name} holds U+{ord(dash):04X}"


@pytest.mark.parametrize("name", OWN_DOCS)
def test_every_module_path_in_the_documents_exists(name: str) -> None:
    text = (DOCS / name).read_text(encoding="utf-8")
    missing = sorted({p for p in _PATH_RE.findall(text) if not (ROOT / p).is_file()})
    assert missing == [], f"{name}: {missing}"


@pytest.mark.parametrize("name", OWN_DOCS)
def test_every_relative_link_in_the_documents_resolves(name: str) -> None:
    text = (DOCS / name).read_text(encoding="utf-8")
    broken = [
        target
        for target in re.findall(r"\]\(([^)\s]+)\)", text)
        if "://" not in target
        and not target.startswith("#")
        and not (DOCS / target.split("#", 1)[0]).exists()
    ]
    assert broken == [], f"{name}: {broken}"


def test_examples_hold_no_personal_address() -> None:
    for path in own_files():
        found = re.findall(
            r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+[A-Za-z0-9])", path.read_text("utf-8")
        )
        reserved = (".invalid", "example.com", "example.org", "example.net")
        assert [d for d in found if not d.lower().endswith(reserved)] == [], path.name


# ------------------------------------------------------------------ --regen


def regenerate(path: Path = API_DOC) -> int:
    """Rewrite the response blocks of a document from the live demo; returns how many changed."""
    text = path.read_text(encoding="utf-8")
    examples = doc_examples(text)
    changed = 0
    with demo_client() as client:
        replacements = []
        for example in examples:
            live = live_value(run_curl(client, example.curl), example.lang)
            if example.lang == "json":
                try:
                    old = json.loads(example.expected)
                except ValueError:
                    old = None
                shaped = drop_measured(shape_like(old, live))
                body = json.dumps(shaped, ensure_ascii=False, indent=2) + "\n"
            else:
                old_items = sse_lines(example.expected)
                if len(old_items) == len(live):
                    live = [shape_like(o, v) for o, v in zip(old_items, live, strict=True)]
                body = render_sse(live) + "\n"
            if body != example.expected:
                changed += 1
            replacements.append((example.block.start, example.block.end, body))
    for start, end, body in sorted(replacements, reverse=True):
        text = text[:start] + body + text[end:]
    path.write_text(text, encoding="utf-8", newline="\n")
    return changed


def main(argv: list[str] | None = None) -> int:
    """``--regen``: rewrite the response blocks of docs/api.md from the live demo."""
    parser = argparse.ArgumentParser(prog="python -m tests.test_docs_examples")
    parser.add_argument("--regen", action="store_true", help="rewrite docs/api.md responses")
    args = parser.parse_args(argv)
    if not args.regen:
        parser.print_help()
        return 2
    changed = regenerate()
    print(f"docs/api.md: {changed} response block(s) rewritten")
    return 0


if __name__ == "__main__":
    sys.exit(main())
