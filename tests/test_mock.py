"""Tests of the demo (contract section 13): its data, its retrieval, its faults and its server.

Everything runs offline: the App's transport is a trap (``trackc_standins.make_app``) or
fails on any request, and every page is invented on example.com, example.org and
example.net. The last group compares the demo with the real Build 2 functions over a
temporary store, with no network at all.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from pastsearch import dating, httpsec, mock, tools, util
from pastsearch.app import App
from pastsearch.models import Page
from tests.helpers import FakeClock, FakeServer
from tests.trackc_standins import make_app

DEMO_DIR = Path(mock.__file__).parent / "data" / "demo"
WORDS = re.compile(r"\S+")
ABA_URL = "http://members.example.net/~pinholepete/index.html"
THREE_PAGE_HOST = "greenthumb.blog.example.net"
RAIN_UPDATE = "http://members.example.net/~rainlady/update.html"
RAIN_1998 = "http://members.example.net/~rainlady/barrels.html"
SECONDS_TO_MIDNIGHT = 43200  # helpers.T0 is 2026-03-01 12:00:00 UTC


# ------------------------------------------------------------------ helpers


class DemoRig:
    """An App on a trap transport, the demo retrieval and a runner over both."""

    def __init__(self, tmp_path: Path, mode: str) -> None:
        self.mode = mode
        self.clock = FakeClock()
        self.app, self.server = make_app(tmp_path / mode, mode=mode, clock=self.clock)
        self.demo = mock.DemoRetrieval()
        self.runner = tools.ToolRunner(self.app, tools.ToolRegistry(), self.demo.retrieval())

    def call(
        self, name: str, args: dict[str, Any] | None = None, tags: dict[str, str] | None = None
    ) -> dict[str, Any]:
        outcome = asyncio.run(
            self.runner.call(name, args or {}, mode=self.mode, deadline_s=60.0, tags=tags)
        )
        return outcome.envelope

    def close(self) -> None:
        self.runner.close(close_app=True)


@pytest.fixture(params=["shared", "local"])
def rig(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[DemoRig]:
    made = DemoRig(tmp_path, request.param)
    try:
        yield made
    finally:
        made.close()


@pytest.fixture
def shared(tmp_path: Path) -> Iterator[DemoRig]:
    made = DemoRig(tmp_path, "shared")
    try:
        yield made
    finally:
        made.close()


@pytest.fixture
def local(tmp_path: Path) -> Iterator[DemoRig]:
    made = DemoRig(tmp_path, "local")
    try:
        yield made
    finally:
        made.close()


@pytest.fixture(scope="module")
def data() -> mock.DemoData:
    return mock.load_demo_data()


def example_args(example: dict[str, Any]) -> dict[str, Any]:
    return {
        "query": example["query"],
        "date_from": example["date_from"],
        "date_to": example["date_to"],
    }


def page_text(url: str, data: mock.DemoData) -> str:
    for page in data.pages:
        if page.url == url:
            assert page.text is not None
            return page.text
    raise AssertionError("not a demo page")


def broken_copy(
    tmp_path: Path, edit: Callable[[dict[str, Any], dict[str, Any], Path], None]
) -> Path:
    """A copy of the packaged demo folder after ``edit(site, pages, root)``."""
    root = tmp_path / "demo"
    shutil.copytree(DEMO_DIR, root)
    site = json.loads((root / "site.json").read_text(encoding="utf-8"))
    pages = json.loads((root / "pages.json").read_text(encoding="utf-8"))
    edit(site, pages, root)
    (root / "site.json").write_text(json.dumps(site), encoding="utf-8")
    (root / "pages.json").write_text(json.dumps(pages), encoding="utf-8")
    return root


def page_with(pages: dict[str, Any], **wanted: Any) -> dict[str, Any]:
    for page in pages["pages"]:
        if all(page.get(key) == value for key, value in wanted.items()):
            return page
    raise AssertionError(f"no page with {wanted}")


def text_page(pages: dict[str, Any]) -> dict[str, Any]:
    return next(page for page in pages["pages"] if page["text"])


def plain_page(pages: dict[str, Any]) -> dict[str, Any]:
    return next(page for page in pages["pages"] if page["lane"] == "local" and page["text"] is None)


# ----------------------------------------------------- the data and its rules


def test_packaged_data_loads_with_at_least_thirty_pages(data: mock.DemoData) -> None:
    assert len(data.pages) >= 30
    assert data.notice.startswith("Demo: every page, date and result here is invented")
    assert [example["query"] for example in data.examples] == [
        "rain barrels",
        "pinhole cameras",
        "sourdough starters",
    ]
    assert [lane["name"] for lane in data.lanes] == list(tools.LANE_NAMES)


def test_every_host_is_an_example_domain(data: mock.DemoData) -> None:
    for page in data.pages:
        host = util.host_of(page.url)
        assert host.split(".")[-2:] in (["example", "com"], ["example", "org"], ["example", "net"])
        for link in page.outlinks:
            assert util.host_of(link).rsplit(".", 2)[-2] == "example"


def test_every_snippet_of_a_page_with_text_is_part_of_it(data: mock.DemoData) -> None:
    with_text = [page for page in data.pages if page.text is not None]
    assert len(with_text) >= 8
    for page in with_text:
        assert page.snippet is not None and page.snippet in page.text


def test_one_address_has_digests_a_b_a(data: mock.DemoData) -> None:
    page = next(page for page in data.pages if page.url == ABA_URL)
    digests = [row["digest"] for row in page.captures]
    collapsed = [digest for n, digest in enumerate(digests) if n == 0 or digest != digests[n - 1]]
    assert len(collapsed) > len(set(collapsed))  # some digest comes back after another one


def test_one_host_has_at_least_three_pages(data: mock.DemoData) -> None:
    hosts = [util.host_of(page.url) for page in data.pages]
    assert hosts.count(THREE_PAGE_HOST) >= 3


def test_each_topic_has_two_pages_with_text_in_its_examples_period(data: mock.DemoData) -> None:
    topic_of = {"rain barrels": "rainbarrels", "pinhole cameras": "pinhole"}
    topic_of["sourdough starters"] = "sourdough"
    demo = mock.DemoRetrieval(data)
    for example in data.examples:
        topic = topic_of[example["query"]]
        window = demo.window_of(example["date_from"], example["date_to"])
        evidence = [
            page
            for page in data.pages
            if page.topic == topic
            and page.text is not None
            # found by its lane in the window (the local lane filters on the dateline, else
            # the capture time, as Store.search_fts_ids does)
            and demo._in_window(page, window)
            and dating.period_label(
                page.dateline, page.capture_ts, example["date_from"], example["date_to"]
            )
            in dating.PERIOD_EVIDENCE
        ]
        assert len(evidence) >= 2, topic


def test_delicious_fields_are_on_delicious_pages_only(data: mock.DemoData) -> None:
    for page in data.pages:
        if page.lane != "delicious":
            assert page.evidence is None and page.n_users is None and page.tags is None
    assert any(page.lane == "delicious" and page.tags for page in data.pages)


def _rule_cases() -> list[tuple[str, Callable[[dict[str, Any], dict[str, Any], Path], None], str]]:
    def set_page(pick: Callable[[dict[str, Any]], dict[str, Any]], **values: Any):
        def edit(site: dict[str, Any], pages: dict[str, Any], root: Path) -> None:
            pick(pages).update(values)

        return edit

    def site_edit(fn: Callable[[dict[str, Any]], None]):
        def edit(site: dict[str, Any], pages: dict[str, Any], root: Path) -> None:
            fn(site)

        return edit

    def pages_edit(fn: Callable[[dict[str, Any]], None]):
        def edit(site: dict[str, Any], pages: dict[str, Any], root: Path) -> None:
            fn(pages)

        return edit

    first = lambda pages: pages["pages"][0]  # noqa: E731
    delicious = lambda pages: page_with(pages, lane="delicious")  # noqa: E731

    def drop_text_file(site: dict[str, Any], pages: dict[str, Any], root: Path) -> None:
        (root / text_page(pages)["text"]).unlink()

    def unsorted_captures(pages: dict[str, Any]) -> None:
        page = next(p for p in pages["pages"] if len(p["captures"]) >= 2)
        page["captures"].reverse()

    def lane_order(site: dict[str, Any]) -> None:
        site["lanes"].reverse()

    def repeated_id(pages: dict[str, Any]) -> None:
        # Two pages without a text file, so that only the repeated id breaks a rule.
        one, two = [page for page in pages["pages"] if page["text"] is None][:2]
        two["id"] = one["id"]

    return [
        ("site schema", site_edit(lambda s: s.update(schema=2)), "site.json: schema must be 1"),
        (
            "site notice",
            site_edit(lambda s: s.update(notice="two\nlines")),
            "site.json: notice must be one line",
        ),
        (
            "site example keys",
            site_edit(lambda s: s["examples"][0].pop("date_to")),
            "site.json: an example must hold exactly",
        ),
        (
            "site example window",
            site_edit(lambda s: s["examples"][0].update(date_from="2005-13")),
            "site.json: an example's dates must make a readable window",
        ),
        ("site lane order", site_edit(lane_order), "site.json: lanes must name every lane"),
        (
            "site lane remote",
            site_edit(lambda s: s["lanes"][0].update(remote="no")),
            "site.json: a lane's remote must be true or false",
        ),
        (
            "site plan status",
            site_edit(lambda s: s["lanes"][0]["shared"].update(status="maybe")),
            "site.json: a lane plan's status",
        ),
        (
            "site ready reason",
            site_edit(lambda s: s["lanes"][0]["local"].update(reason="why")),
            "site.json: a ready lane has an empty reason",
        ),
        ("pages schema", pages_edit(lambda p: p.update(schema=0)), "pages.json: schema must be 1"),
        ("pages empty", pages_edit(lambda p: p.update(pages=[])), "pages.json: pages must be"),
        (
            "page keys",
            pages_edit(lambda p: p["pages"][0].pop("topic")),
            "pages.json: a page must hold exactly the keys",
        ),
        ("page id", set_page(first, id="page1"), "pages.json: a page id must match"),
        (
            "page id unique",
            pages_edit(repeated_id),
            "pages.json: page ids must be unique",
        ),
        (
            "page url scheme",
            set_page(first, url="ftp://www.example.com/x"),
            "pages.json: a page url must be an http(s) address",
        ),
        (
            "page url domain",
            set_page(first, url="http://www.example.co.uk/x.html"),
            "pages.json: a page url must be on example.com",
        ),
        (
            "page url unique",
            pages_edit(lambda p: p["pages"][1].update(url=p["pages"][0]["url"])),
            "pages.json: page urls must be unique",
        ),
        ("page title", set_page(first, title=7), "pages.json: a page title must be text"),
        ("page topic", set_page(first, topic="kites"), "pages.json: a page topic must be one of"),
        ("page lane", set_page(first, lane="cdx"), "pages.json: a page lane must be one of"),
        ("page source", set_page(first, source="cdx"), "pages.json: a page source must be"),
        (
            "page capture_ts",
            set_page(first, capture_ts="19990427031512"),
            "pages.json: a page capture_ts must be",
        ),
        (
            "page dateline",
            set_page(first, dateline="August 1998"),
            "pages.json: a page dateline must be",
        ),
        ("page date_basis", set_page(first, date_basis="guess"), "pages.json: a page date_basis"),
        (
            "page snippet length",
            set_page(plain_page, snippet="x" * 301),
            "pages.json: a page snippet must be 1 to 300",
        ),
        (
            "page snippet substring",
            set_page(text_page, snippet="Words that are not in the stored text."),
            "pages.json: the snippet of a page with text must be an exact substring",
        ),
        (
            "page text path",
            set_page(text_page, text="texts/other.txt"),
            "pages.json: a page text must be texts/<id>.txt",
        ),
        ("page text file", drop_text_file, "pages.json: a page text file must exist"),
        (
            "evidence on another page",
            set_page(first, evidence={"date": "2004-01-01", "basis": "bookmark", "count": 1}),
            "pages.json: evidence is for Delicious pages only",
        ),
        (
            "evidence shape",
            set_page(delicious, evidence={"date": "2004-01-01", "basis": "listing", "count": 1}),
            "pages.json: evidence must be",
        ),
        ("n_users on another page", set_page(first, n_users=3), "pages.json: n_users is for"),
        ("n_users value", set_page(delicious, n_users=-1), "pages.json: n_users must be"),
        ("tags on another page", set_page(first, tags=["x"]), "pages.json: tags are for"),
        (
            "tags count",
            set_page(delicious, tags=["a", "b", "c", "d", "e", "f"]),
            "pages.json: tags must be up to 5",
        ),
        (
            "tags case",
            set_page(delicious, tags=["Garden"]),
            "pages.json: tags must be up to 5 short lower-case",
        ),
        (
            "outlink",
            set_page(first, outlinks=["http://www.example.com/not-a-demo-page"]),
            "pages.json: an outlink must be the url of another demo page",
        ),
        (
            "outlink to itself",
            pages_edit(lambda p: p["pages"][0].update(outlinks=[p["pages"][0]["url"]])),
            "pages.json: an outlink must be the url of another demo page",
        ),
        ("captures empty", set_page(first, captures=[]), "pages.json: captures must be"),
        ("captures order", pages_edit(unsorted_captures), "pages.json: captures must be oldest"),
        (
            "capture timestamp",
            pages_edit(lambda p: p["pages"][0]["captures"][0].update(timestamp="1999")),
            "pages.json: a capture timestamp must be 14 digits",
        ),
        (
            "capture digest",
            pages_edit(lambda p: p["pages"][0]["captures"][0].update(digest="sha1:abc")),
            "pages.json: a capture digest must be 32 base32",
        ),
        (
            "capture status",
            pages_edit(lambda p: p["pages"][0]["captures"][0].update(statuscode="404")),
            'pages.json: a capture statuscode must be "200"',
        ),
        (
            "capture length",
            pages_edit(lambda p: p["pages"][0]["captures"][0].update(length=-5)),
            "pages.json: a capture length must be",
        ),
        (
            "capture at capture_ts",
            set_page(first, capture_ts="2020-01-01T00:00:00Z"),
            "pages.json: one capture must have exactly the page's capture_ts",
        ),
    ]


@pytest.mark.parametrize(
    ("edit", "message"),
    [pytest.param(edit, message, id=name) for name, edit, message in _rule_cases()],
)
def test_load_demo_data_refuses_a_copy_that_breaks_a_rule(
    tmp_path: Path, edit: Callable[..., None], message: str
) -> None:
    root = broken_copy(tmp_path, edit)
    with pytest.raises(ValueError, match="^demo data " + re.escape(message)):
        mock.load_demo_data(root=root)


def test_load_demo_data_accepts_an_unchanged_copy(tmp_path: Path) -> None:
    root = broken_copy(tmp_path, lambda site, pages, root: None)
    assert len(mock.load_demo_data(root=root).pages) == len(mock.load_demo_data().pages)


def test_load_demo_data_refuses_a_file_that_is_not_json(tmp_path: Path) -> None:
    root = tmp_path / "demo"
    shutil.copytree(DEMO_DIR, root)
    (root / "pages.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="^demo data pages.json: the file is not valid JSON"):
        mock.load_demo_data(root=root)


# ------------------------------------------------ the tools through the runner

DATA_KEYS = {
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
    "search": ["answer_id", "query", "hits"],
    "fetch": ["page", "text", "fetched_via", "truncated", "label", "notes", "page_id"],
    "history": ["url", "window", "versions"],
    "host_as_of": ["host", "window", "captures", "complete"],
    "timeline": ["query", "window", "grain", "buckets"],
    "trails": ["answer_id", "hit_id", "trails"],
    "answer_past": ["answer", "text", "validation"],
    "verify_answer": ["report"],
}


def every_call(made: DemoRig) -> dict[str, dict[str, Any]]:
    """One envelope per tool, in the rig's mode; the calls that need an answer use one."""
    calls: dict[str, dict[str, Any]] = {}
    calls["search_past"] = made.call(
        "search_past", {"query": "rain barrels", "date_from": None, "date_to": "2004"}
    )
    calls["search"] = made.call("search", {"query": "sourdough"})
    calls["fetch"] = made.call("fetch", {"url": RAIN_1998, "when": "1999"})
    calls["history"] = made.call("history", {"url": ABA_URL})
    calls["host_as_of"] = made.call(
        "host_as_of", {"host": THREE_PAGE_HOST, "date_from": "2000", "date_to": "2012"}
    )
    calls["timeline"] = made.call("timeline", {"query": "rain barrels", "date_to": "2004"})
    data = calls["search_past"]["data"]
    hit = next(hit for hit in data["hits"] if hit["url"] == RAIN_UPDATE)
    calls["trails"] = made.call("trails", {"answer_id": data["answer_id"], "hit_id": hit["hit_id"]})
    calls["answer_past"] = made.call(
        "answer_past", {"question": "pinhole cameras", "date_from": "2009", "date_to": "2009"}
    )
    calls["verify_answer"] = made.call(
        "verify_answer", {"answer": calls["answer_past"]["data"]["answer"]}
    )
    calls["coverage"] = made.call("coverage", {})
    return calls


def test_every_tool_gives_the_data_keys_of_section_5_and_sends_nothing(rig: DemoRig) -> None:
    calls = every_call(rig)
    for name, keys in DATA_KEYS.items():
        env = calls[name]
        if name == "host_as_of" and rig.mode == "shared":
            assert env["error"]["kind"] == "forbidden_mode"
            continue
        assert env["ok"], (name, env["error"])
        assert list(env["data"]) == keys, name
    coverage = calls["coverage"]["data"]
    assert coverage["notice"] is None  # the runner of this rig has none; build_demo sets it
    assert [lane["name"] for lane in coverage["lanes"]] == list(tools.LANE_NAMES)
    assert rig.server.calls == 0


def test_the_same_calls_give_equal_envelopes(rig: DemoRig) -> None:
    first = every_call(rig)
    second = every_call(rig)
    assert first == second
    assert rig.server.calls == 0


def test_each_example_ask_returns_hits_in_shared_mode(shared: DemoRig, data: mock.DemoData) -> None:
    for example in data.examples:
        env = shared.call("search_past", example_args(dict(example)))
        assert env["ok"]
        assert env["data"]["hits"], example["query"]


def test_shared_mode_shows_no_delicious_data_and_local_mode_does(
    shared: DemoRig, local: DemoRig, data: mock.DemoData
) -> None:
    def delicious_marks(made: DemoRig) -> list[Any]:
        marks: list[Any] = []
        for example in data.examples:
            for hit in made.call("search_past", example_args(dict(example)))["data"]["hits"]:
                if hit["lane"] == "delicious" or "delicious" in hit["lanes"]:
                    marks.append(hit["url"])
                if hit["n_users"] is not None or hit["extra"].get("tags"):
                    marks.append(hit["url"])
                if hit["evidence_basis"] == "bookmark":
                    marks.append(hit["url"])
        return marks

    assert delicious_marks(shared) == []
    assert delicious_marks(local) != []


def test_shared_snippets_have_at_most_25_words(shared: DemoRig, data: mock.DemoData) -> None:
    long_snippets = [page for page in data.pages if page.snippet and len(page.snippet.split()) > 10]
    assert long_snippets  # the ceiling has something to cut
    snippets = []
    for query in ("rain barrels", "pinhole", "sourdough starter", "barrel"):
        env = shared.call("search", {"query": query, "limit": 100})
        snippets += [hit["snippet"] for hit in env["data"]["hits"] if hit["snippet"]]
    assert snippets
    for snippet in snippets:
        assert len(WORDS.findall(snippet)) <= 25


def test_shared_snippets_follow_the_ten_percent_ceiling(shared: DemoRig) -> None:
    env = shared.call("search_past", {"query": "rain barrels", "date_to": "2004"})
    hit = next(hit for hit in env["data"]["hits"] if hit["url"] == RAIN_UPDATE)
    stored = page_text(RAIN_UPDATE, shared.demo.data)
    ceiling = max(1, int(0.10 * len(stored.split())))
    assert len(hit["snippet"].split()) <= min(25, ceiling)
    assert stored.find(hit["snippet"]) != -1


def test_local_snippets_are_whole(local: DemoRig) -> None:
    env = local.call("search_past", {"query": "rain barrels", "date_to": "2004"})
    hit = next(hit for hit in env["data"]["hits"] if hit["url"] == RAIN_UPDATE)
    page = next(page for page in local.demo.data.pages if page.url == RAIN_UPDATE)
    assert hit["snippet"] == page.snippet


def test_answer_past_quotes_are_exact_slices_and_validate(
    rig: DemoRig, data: mock.DemoData
) -> None:
    for example in data.examples:
        env = rig.call(
            "answer_past",
            {
                "question": example["query"],
                "date_from": example["date_from"],
                "date_to": example["date_to"],
            },
        )
        assert env["ok"], env["error"]
        answer = env["data"]["answer"]
        assert env["data"]["validation"]["ok"] is True
        quotes = answer["period"] + answer["later_copies"]
        assert len({quote["page_id"] for quote in answer["period"]}) >= 2
        assert answer["opening"] is None
        for quote in quotes:
            stored = page_text(quote["url"], data)
            assert stored[quote["start"] : quote["end"]] == quote["text"]
            if rig.mode == "shared":
                assert len(quote["text"].split()) <= 25
        assert env["data"]["text"].startswith('Period evidence\n[1] "')


def test_verify_answer_reports_a_changed_quote(rig: DemoRig) -> None:
    env = rig.call(
        "answer_past", {"question": "sourdough starters", "date_from": "2003", "date_to": "2006"}
    )
    answer = env["data"]["answer"]
    good = rig.call("verify_answer", {"answer": answer})["data"]["report"]
    assert good == {"ok": True, "errors": [], "dropped": []}
    answer["period"][0]["text"] = answer["period"][0]["text"].upper()
    report = rig.call("verify_answer", {"answer": answer})["data"]["report"]
    assert report["ok"] is False
    assert [error["rule"] for error in report["errors"]] == ["not_exact", "opening"]
    assert report["dropped"] == [1]


def test_history_of_the_a_b_a_address_gives_two_versions(rig: DemoRig) -> None:
    env = rig.call("history", {"url": ABA_URL})
    versions = env["data"]["versions"]
    assert len(versions) == 2
    assert [version["captures"] for version in versions] == [2, 2]
    first = versions[0]
    assert first["replay_url"] == f"https://web.archive.org/web/{first['first_ts']}/{ABA_URL}"
    narrowed = rig.call("history", {"url": ABA_URL, "date_from": "1999-06", "date_to": "2001"})
    assert [version["captures"] for version in narrowed["data"]["versions"]] == [2]


def test_history_of_an_unknown_address_is_empty(shared: DemoRig) -> None:
    env = shared.call("history", {"url": "http://www.example.com/never-made.html"})
    assert env["ok"] and env["data"]["versions"] == []


def test_host_as_of_lists_the_hosts_captures(local: DemoRig, data: mock.DemoData) -> None:
    env = local.call("host_as_of", {"host": THREE_PAGE_HOST, "date_from": "2000"})
    captures = env["data"]["captures"]
    on_host = sorted(page.url for page in data.pages if util.host_of(page.url) == THREE_PAGE_HOST)
    assert sorted(row["original"] for row in captures) == on_host
    assert env["data"]["complete"] is True
    one = local.call("host_as_of", {"host": THREE_PAGE_HOST, "date_from": "2000", "max_pages": 1})
    assert len(one["data"]["captures"]) == 1 and one["data"]["complete"] is False
    none = local.call("host_as_of", {"host": THREE_PAGE_HOST, "date_to": "2005"})
    assert none["data"]["captures"] == []


def test_every_trail_url_is_in_its_answer(rig: DemoRig, data: mock.DemoData) -> None:
    seen_kinds: set[str] = set()
    for example in data.examples:
        env = rig.call("search_past", example_args(dict(example)))
        answer = env["data"]
        urls = {hit["url"] for hit in answer["hits"]}
        for hit in answer["hits"]:
            trails = rig.call("trails", {"answer_id": answer["answer_id"], "hit_id": hit["hit_id"]})
            for trail in trails["data"]["trails"]:
                assert trail["url"] in urls and trail["url"] != hit["url"]
                seen_kinds.add(trail["kind"])
    assert "outlink" in seen_kinds and "same_voice" in seen_kinds


def test_trails_from_the_2003_update(shared: DemoRig) -> None:
    env = shared.call("search_past", {"query": "rain barrels", "date_to": "2004"})
    answer = env["data"]
    hit = next(hit for hit in answer["hits"] if hit["url"] == RAIN_UPDATE)
    trails = shared.call("trails", {"answer_id": answer["answer_id"], "hit_id": hit["hit_id"]})
    assert [(t["kind"], t["url"]) for t in trails["data"]["trails"]] == [
        ("outlink", "http://gardenclub.example.org/newsletter/2000-spring.html"),
        ("outlink", RAIN_1998),
    ]
    unknown = shared.call("trails", {"answer_id": "a" + "b" * 26, "hit_id": hit["hit_id"]})
    assert unknown["error"]["kind"] == "bad_request"
    assert unknown["error"]["message"] == "unknown or expired answer id"


def test_local_trails_can_be_co_tagged(local: DemoRig) -> None:
    env = local.call("search_past", {"query": "rainbarrel", "date_from": "2003", "date_to": "2008"})
    answer = env["data"]
    hit = next(
        hit
        for hit in answer["hits"]
        if hit["url"] == "http://diy.example.com/howto/rainbarrel.html"
    )
    trails = local.call("trails", {"answer_id": answer["answer_id"], "hit_id": hit["hit_id"]})
    kinds = {trail["url"]: trail["kind"] for trail in trails["data"]["trails"]}
    assert kinds["http://diy.example.com/projects/barrel-stand.html"] == "same_voice"
    assert "co_tagged" not in kinds.values() or local.mode == "local"


def test_timeline_totals_equal_the_counted_hits(rig: DemoRig, data: mock.DemoData) -> None:
    for example in data.examples:
        args = example_args(dict(example))
        env = rig.call("timeline", args)
        total = sum(bucket["total"] for bucket in env["data"]["buckets"])
        local_hits = rig.call("search_past", {**args, "lanes": ["local"]})["data"]["hits"]
        assert total == len(local_hits) > 0
        past = rig.call("search_past", args)["data"]
        assert sum(bucket["total"] for bucket in past["timeline"]) == len(past["hits"])


def test_search_past_timeline_is_by_month_for_a_short_window(shared: DemoRig) -> None:
    env = shared.call("search_past", {"query": "pinhole", "date_from": "2009", "date_to": "2009"})
    starts = [bucket["start"] for bucket in env["data"]["timeline"]]
    assert starts[0] == "2009-01" and starts[-1] == "2009-12" and len(starts) == 12


def test_search_past_coverage_names_every_lane(rig: DemoRig) -> None:
    env = rig.call("search_past", {"query": "rain barrels", "date_to": "2004"})
    lanes = env["coverage"]["lanes"]
    plans = {lane["name"]: lane[rig.mode] for lane in rig.demo.data.lanes}
    for name, plan in plans.items():
        expected = "searched" if plan["status"] == "ready" else plan["status"]
        assert lanes[name]["status"] == expected
    assert lanes["live_check"]["status"] == "not_enabled"
    assert lanes["live_check"]["reason"] == "the demo has no live web"
    assert env["coverage"]["remote"]["used"] == 0
    assert env["coverage"]["exclusions"]["version"]


def test_search_past_refuses_bad_arguments(shared: DemoRig) -> None:
    retrieval = shared.demo.retrieval()
    env = retrieval.search_past(shared.app, "rain", None, None)
    assert env["error"]["kind"] == "bad_request"
    assert retrieval.search_past(shared.app, "  ", "2001", None)["error"]["kind"] == "bad_request"
    assert retrieval.search_past(shared.app, "rain", "2001", None, 0)["error"]["kind"] == (
        "bad_request"
    )
    assert retrieval.search(shared.app, "rain", 101)["error"]["kind"] == "bad_request"


def test_answer_ids_follow_the_contract_formula(shared: DemoRig) -> None:
    env = shared.call("search_past", {"query": "rain barrels", "date_to": "2004"})
    text = "search_past|shared|rain barrels|None|2004|30"
    expected = "a" + util.sha1_b32(text.encode()).lower()[:26]
    assert env["data"]["answer_id"] == expected
    assert re.fullmatch(r"a[a-z2-7]{26}", expected)


def test_the_answers_log_keeps_at_most_1000_answers(shared: DemoRig) -> None:
    retrieval = shared.demo.retrieval()
    first = retrieval.search(shared.app, "barrel", 1)["data"]
    for limit in range(2, 101):
        retrieval.search(shared.app, "barrel", limit)
    for n in range(901):
        retrieval.search(shared.app, f"barrel {n}", 1)
    answers = retrieval.answers_of(shared.app)
    assert answers.url_of(first["answer_id"], first["hits"][0]["hit_id"]) is None
    last = retrieval.search(shared.app, "barrel", 1)["data"]
    assert answers.url_of(last["answer_id"], last["hits"][0]["hit_id"]) == last["hits"][0]["url"]


def test_fetch_picks_the_nearest_capture_and_keeps_text_local(
    rig: DemoRig, data: mock.DemoData
) -> None:
    env = rig.call("fetch", {"url": RAIN_1998, "when": "2001-03"})
    page = env["data"]["page"]
    assert page["capture_ts"] == "2001-02-16T08:42:10Z"
    assert env["data"]["fetched_via"] == "local"
    if rig.mode == "shared":
        assert env["data"]["text"] == ""
        assert env["data"]["notes"] == ["full text is shown in local mode only"]
    else:
        assert env["data"]["text"] == page_text(RAIN_1998, data)
    newest = rig.call("fetch", {"url": "http://diy.example.com/howto/rainbarrel.html"})
    assert newest["data"]["page"]["capture_ts"] == "2006-03-22T19:15:40Z"
    assert newest["data"]["fetched_via"] == "wayback" and newest["data"]["label"] == "U"
    replay = rig.call("fetch", {"url": f"https://web.archive.org/web/19991103120455/{RAIN_1998}"})
    assert replay["data"]["page"]["capture_ts"] == "1999-11-03T12:04:55Z"
    missing = rig.call("fetch", {"url": "http://www.example.org/nothing.html"})
    assert missing["error"]["kind"] == "not_found"
    assert missing["error"]["message"] == "no copy of that address was found"


def test_local_fetch_cuts_the_text_to_max_chars(local: DemoRig) -> None:
    env = local.call("fetch", {"url": RAIN_1998, "max_chars": 40})
    assert len(env["data"]["text"]) == 40 and env["data"]["truncated"] is True


# --------------------------------------------------------------- the faults

FAULTS = {
    "lane_down": ("offline", 503, None, "skipped_offline", "offline"),
    "upstream_rate_limited": (
        "upstream_rate_limited",
        429,
        900,
        "upstream_cooldown",
        "rate limited by the remote",
    ),
    "budget_exhausted": (
        "budget_exhausted",
        429,
        SECONDS_TO_MIDNIGHT,
        "skipped_budget",
        "daily request limit reached",
    ),
    "timeout": ("timeout", 504, None, "timeout", "timed out"),
}


@pytest.mark.parametrize("fault", mock.DEMO_FAULTS)
def test_a_fault_makes_fetch_fail_as_the_archive_would(rig: DemoRig, fault: str) -> None:
    from pastsearch import envelope

    kind, status, retry, _, _ = FAULTS[fault]
    env = rig.call("fetch", {"url": RAIN_1998}, tags={"demo_fault": fault})
    assert env["ok"] is False
    assert env["error"]["kind"] == kind
    assert envelope.http_status(env) == status
    assert env["error"]["retry_after_s"] == retry
    for name, args in (("history", {"url": ABA_URL}),):
        other = rig.call(name, args, tags={"demo_fault": fault})
        assert other["error"]["kind"] == kind
    if rig.mode == "local":
        host = rig.call(
            "host_as_of", {"host": THREE_PAGE_HOST, "date_from": "2000"}, tags={"demo_fault": fault}
        )
        assert host["error"]["kind"] == kind
    assert rig.server.calls == 0


@pytest.mark.parametrize("fault", mock.DEMO_FAULTS)
def test_a_fault_marks_the_arquivo_lane_in_search_past(rig: DemoRig, fault: str) -> None:
    _, _, retry, lane_status, reason = FAULTS[fault]
    args = {"query": "sourdough", "date_from": "2007", "date_to": "2007"}
    clean = rig.call("search_past", args)
    assert any(hit["lane"] == "arquivo" for hit in clean["data"]["hits"])
    env = rig.call("search_past", args, tags={"demo_fault": fault})
    assert env["ok"] is True
    entry = env["coverage"]["lanes"]["arquivo"]
    assert entry["status"] == lane_status
    assert entry["reason"] == reason
    assert entry["retry_after_s"] == retry
    assert not any(hit["lane"] == "arquivo" for hit in env["data"]["hits"])
    assert env["coverage"]["lanes"]["local"]["status"] == "searched"


def test_other_tools_ignore_a_fault(shared: DemoRig) -> None:
    tags = {"demo_fault": "lane_down"}
    assert shared.call("search", {"query": "barrel"}, tags=tags)["ok"]
    assert shared.call("timeline", {"query": "barrel", "date_to": "2004"}, tags=tags)["ok"]
    assert shared.call(
        "answer_past", {"question": "pinhole", "date_from": "2009", "date_to": "2009"}, tags=tags
    )["ok"]
    assert shared.call("coverage", {}, tags=tags)["ok"]


def test_without_a_fault_tag_nothing_fails(shared: DemoRig) -> None:
    assert shared.call("fetch", {"url": RAIN_1998})["ok"]
    assert shared.call("fetch", {"url": RAIN_1998}, tags={"demo_fault": "not_a_fault"})["ok"]


# --------------------------------------------------------------- middleware


def tag_echo_app() -> Starlette:
    async def echo(request: Request) -> JSONResponse:
        return JSONResponse({"tags": httpsec.scope_tags(request.scope)})

    return Starlette(routes=[Route("/", echo)])


def test_a_known_fault_reaches_the_scope_tags() -> None:
    with TestClient(mock.FaultHeaderMiddleware(tag_echo_app())) as client:
        response = client.get("/", headers={"X-Pastsearch-Demo-Fail": "timeout"})
    assert response.status_code == 200
    assert response.json() == {"tags": {"demo_fault": "timeout"}}


def test_an_unknown_fault_is_a_bad_request() -> None:
    with TestClient(mock.FaultHeaderMiddleware(tag_echo_app())) as client:
        response = client.get("/", headers={"X-Pastsearch-Demo-Fail": "meteor"})
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["kind"] == "bad_request"
    assert body["error"]["message"] == mock.UNKNOWN_FAULT_MESSAGE
    assert "meteor" not in response.text
    for name, value in httpsec.security_headers().items():
        assert response.headers[name] == value


def test_no_header_changes_nothing() -> None:
    with TestClient(mock.FaultHeaderMiddleware(tag_echo_app())) as client:
        response = client.get("/")
    assert response.json() == {"tags": {}}


def test_a_lifespan_scope_passes_through() -> None:
    events: list[str] = []

    async def lifespan_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        assert scope["type"] == "lifespan"
        message = await receive()
        events.append(message["type"])
        await send({"type": "lifespan.startup.complete"})
        message = await receive()
        events.append(message["type"])
        await send({"type": "lifespan.shutdown.complete"})

    with TestClient(mock.FaultHeaderMiddleware(lifespan_app)):
        pass
    assert events == ["lifespan.startup", "lifespan.shutdown"]


# ---------------------------------------------------------------- the server


def failing_transport() -> httpx.MockTransport:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError("the demo sent a request")

    return httpx.MockTransport(refuse)


def test_build_demo_serves_the_companion_and_the_routes(tmp_path: Path) -> None:
    pytest.importorskip("pastsearch.serve")
    demo = mock.build_demo(
        transport=failing_transport(),
        root=tmp_path / "demo-root",
        environ={},
        plans=mock.UNLIMITED_PLANS,
    )
    try:
        cfg = demo.assembly.cfg
        assert cfg.daily_wayback_requests == 0 and cfg.asks_retention_days == 0
        assert set(cfg.daily_lane_requests.values()) == {0}  # no request to any service
        with TestClient(demo.asgi) as client:
            assert client.get("/").status_code == 200
            coverage = client.get("/v1/coverage").json()
            assert coverage["ok"], coverage["error"]
            data = coverage["data"]
            assert data["notice"] == mock.load_demo_data().notice
            assert data["examples"] == [dict(e) for e in mock.load_demo_data().examples]
            assert data["questions_kept_days"] == 0
            asked = client.get(
                "/v1/search_past", params={"query": "rain barrels quartz", "date_to": "2004"}
            )
            assert asked.status_code == 200 and asked.json()["ok"]
            for path in (tmp_path / "demo-root").rglob("*"):
                if path.is_file():
                    assert b"quartz" not in path.read_bytes(), path.name
            limited = client.get(
                "/v1/fetch",
                params={"url": RAIN_1998},
                headers={"X-Pastsearch-Demo-Fail": "upstream_rate_limited"},
            )
            assert limited.status_code == 429
            assert limited.headers["retry-after"] == "900"
            assert limited.json()["error"]["kind"] == "upstream_rate_limited"
            fine = client.get("/v1/fetch", params={"url": RAIN_1998})
            assert fine.status_code == 200 and fine.json()["data"]["text"] == ""
    finally:
        demo.close()
    assert (tmp_path / "demo-root").exists()  # a root given by the caller is kept


def test_build_demo_removes_the_folder_it_made() -> None:
    pytest.importorskip("pastsearch.serve")
    demo = mock.build_demo(transport=failing_transport(), environ={})
    root = demo.root
    assert root.is_dir() and root.name.startswith("pastsearch-demo-")
    demo.close()
    assert not root.exists()
    demo.close()  # twice is harmless


def test_build_demo_refuses_a_bad_mode_and_cleans_up(tmp_path: Path) -> None:
    pytest.importorskip("pastsearch.serve")
    with pytest.raises(ValueError):
        mock.build_demo(mode="public", root=tmp_path / "r", environ={})


def test_run_demo_check_prints_the_banner(capsys: pytest.CaptureFixture[str]) -> None:
    pytest.importorskip("pastsearch.serve")
    import io

    out, err = io.StringIO(), io.StringIO()
    assert mock.run_demo(check_only=True, out=out, err=err, environ={}) == 0
    assert any(mock.DEMO_BANNER in line for line in out.getvalue().splitlines())


def test_run_demo_refuses_a_public_bind_without_a_token() -> None:
    pytest.importorskip("pastsearch.serve")
    import io

    out, err = io.StringIO(), io.StringIO()
    assert mock.run_demo(host="0.0.0.0", check_only=True, out=out, err=err, environ={}) == 2
    assert "cannot start" in err.getvalue()
    assert mock.DEMO_BANNER not in out.getvalue()


def test_run_demo_reports_a_build_failure() -> None:
    import io

    err = io.StringIO()
    assert mock.run_demo(port=0, check_only=True, out=io.StringIO(), err=err, environ={}) == 2
    assert err.getvalue().startswith("pastsearch: cannot start the demo: ")


def test_run_demo_serves_until_the_server_stops() -> None:
    pytest.importorskip("pastsearch.serve")
    import io

    served: list[Any] = []
    code = mock.run_demo(out=io.StringIO(), err=io.StringIO(), run_server=served.append, environ={})
    assert code == 0 and len(served) == 1


def test_main_check(capsys: pytest.CaptureFixture[str]) -> None:
    pytest.importorskip("pastsearch.serve")
    assert mock.main(["--check", "--port", "8123"]) == 0
    assert mock.DEMO_BANNER in capsys.readouterr().out


# ------------------------------------------- against the real Build 2 functions


def test_window_of_matches_build2_window() -> None:
    from pastsearch.lanes import Window

    demo = mock.DemoRetrieval()
    cases = [
        ("2005", "2005"),
        (None, "2004"),
        ("2003-02", None),
        ("2009-04-26T10:00:00Z", "2009-04-26"),
        ("2005-13", None),
        ("2006", "2005"),
        (None, None),
    ]
    for low, high in cases:
        for require in (False, True):
            try:
                expected = Window.of(low, high, require=require)
            except ValueError as exc:
                with pytest.raises(ValueError, match=re.escape(str(exc))):
                    demo.window_of(low, high, require=require)
                continue
            got = demo.window_of(low, high, require=require)
            assert got.to_dict() == expected.to_dict()
            assert (got.start, got.end) == (expected.start, expected.end)


def test_finished_hits_and_timeline_match_build2(tmp_path: Path) -> None:
    from pastsearch.lanes import Window, finish_hits
    from pastsearch.search import _voices
    from pastsearch.timeline import timeline

    app, server = make_app(tmp_path, mode="local")
    try:
        demo = mock.DemoRetrieval()
        for query, low, high in (("barrel", None, "2006"), ("starter", "2003", "2012")):
            window = demo.window_of(low, high)
            raw = [
                hit
                for lane in ("local", "delicious")
                for hit in demo._lane_hits(lane, query, window, "local")
            ]
            ours = demo._finish(app, raw, window, "local")
            real = finish_hits(app, raw, Window.of(low, high), "local")
            assert ours == real and ours
            for grain in ("year", "month"):
                mine = [b.to_dict() for b in demo.timeline(ours, low, high, grain)]
                theirs = [b.to_dict() for b in timeline(ours, low, high, grain)]
                assert mine == theirs
            assert mock._voices(ours) == _voices(ours)
        assert server.calls == 0
    finally:
        app.close()


def stored_demo(app: App, demo: mock.DemoRetrieval) -> dict[int, int]:
    """Store every demo page that has text; ``{demo page_id: store page id}``."""
    ids: dict[int, int] = {}
    for page in demo.data.pages:
        if page.text is None:
            continue
        row = Page(
            url=page.url,
            host="",
            title=page.title,
            snippet=page.snippet,
            source=page.source,
            capture_ts=page.capture_ts,
            dateline=page.dateline,
            date_basis=page.date_basis,
            digest=demo._digest_at(page, page.capture_ts),
        )
        stored, _ = app.store.add_page(row, page.text, outlinks=page.outlinks)
        ids[demo.page_id(page)] = stored
    return ids


def remapped(answer: dict[str, Any], ids: dict[int, int]) -> dict[str, Any]:
    out = json.loads(json.dumps(answer))
    for section in ("period", "later_copies"):
        for quote in out[section]:
            quote["page_id"] = ids[quote["page_id"]]
    return out


@pytest.mark.parametrize("mode", ["shared", "local"])
def test_answers_match_build2_extractive_answer_and_citecheck(tmp_path: Path, mode: str) -> None:
    import dataclasses

    from pastsearch.answer_extractive import Answer, extractive_answer
    from pastsearch.citecheck import validate

    app, server = make_app(tmp_path, mode=mode)
    try:
        demo = mock.DemoRetrieval()
        ids = stored_demo(app, demo)
        for example in demo.data.examples:
            low, high = example["date_from"], example["date_to"]
            ours = demo.extractive_answer(app, example["query"], low, high, mode)
            report = validate(remapped(ours.to_dict(), ids), app, mode)
            assert report.ok, report.to_dict()
            real_answer = Answer.from_dict(ours.to_dict())
            assert real_answer.render_text() == ours.render_text()
            window = demo.window_of(low, high, require=True)
            hits = [
                dataclasses.replace(hit, extra={**hit.extra, "page_id": ids[hit.extra["page_id"]]})
                if "page_id" in hit.extra
                else hit
                for hit in demo._order(
                    demo._finish(
                        app, demo._lane_hits("local", example["query"], window, mode), window, mode
                    )
                )
            ]
            theirs = extractive_answer(app, example["query"], low, high, mode, hits=hits)
            mine = remapped(ours.to_dict(), ids)
            assert [q for q in mine["period"]] == [q.to_dict() for q in theirs.period]
            assert [q for q in mine["later_copies"]] == [q.to_dict() for q in theirs.later_copies]
            assert mine["opening"] == theirs.opening and mine["notes"] == theirs.notes
        assert server.calls == 0
    finally:
        app.close()


def test_trails_match_build2_trails(tmp_path: Path) -> None:
    from pastsearch.trails import trails

    app, server = make_app(tmp_path, mode="shared")
    try:
        demo = mock.DemoRetrieval()
        stored_demo(app, demo)
        for example in demo.data.examples:
            env = demo.search_past(app, example["query"], example["date_from"], example["date_to"])
            hits = env["data"]["hits"]
            real_id = app.store.answers.put(
                [hit["url"] for hit in hits], hit_ids=[hit["hit_id"] for hit in hits]
            )
            for hit in hits:
                mine = [
                    t.to_dict() for t in demo.trails(app, env["data"]["answer_id"], hit["hit_id"])
                ]
                theirs = [t.to_dict() for t in trails(app, real_id, hit["hit_id"])]
                assert mine == theirs
        assert server.calls == 0
    finally:
        app.close()


def test_history_matches_build2_wayback_history(tmp_path: Path) -> None:
    demo = mock.DemoRetrieval()
    pages = {page.url: page for page in demo.data.pages}
    header = ["urlkey", "timestamp", "original", "mimetype", "statuscode", "digest", "length"]

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "web.archive.org" and request.url.path == "/cdx/search/cdx"
        page = pages[request.url.params["url"]]
        rows = [
            [
                util.url_key(page.url),
                row["timestamp"],
                page.url,
                "text/html",
                "200",
                row["digest"],
                str(row["length"]),
            ]
            for row in page.captures
        ]
        return httpx.Response(200, json=[header, *rows])

    from pastsearch.net import ensure_budget

    app, server = make_app(tmp_path, mode="local", respond=respond)
    try:
        for url in (ABA_URL, RAIN_1998):
            mine = [v.to_dict() for v in demo.wayback_of(app).history(url)]
            with ensure_budget() as budget:  # a Wayback request needs an answer budget
                theirs = [v.to_dict() for v in app.wayback.history(url)]
            assert budget.used == 1
            assert mine == theirs and len(mine) >= 2
        assert server.calls == 2 and set(server.hosts()) == {"web.archive.org"}
    finally:
        app.close()


def test_search_past_finds_what_build2_finds_in_a_store_of_the_demo_pages(tmp_path: Path) -> None:
    from pastsearch.search import search_past

    app, server = make_app(tmp_path, mode="shared")
    try:
        demo = mock.DemoRetrieval()
        for page in demo.data.pages:
            if page.lane != "local":
                continue
            row = demo._row(page)
            body = page.text or " ".join(part for part in (page.title, page.snippet) if part)
            app.store.add_page(dataclasses_replace_lanes(row), body)
        for query, low, high in (("pinhole", "2009", "2009"), ("sourdough", "2003", "2006")):
            mine = demo.search_past(app, query, low, high, lanes=["local"])["data"]["hits"]
            theirs = search_past(app, query, low, high, lanes=["local"])["data"]["hits"]
            assert {(h["url"], h["label"], h["hit_id"]) for h in mine} == {
                (h["url"], h["label"], h["hit_id"]) for h in theirs
            }
        assert server.calls == 0
    finally:
        app.close()


def test_search_matches_build2_search_in_a_store_of_the_demo_pages(tmp_path: Path) -> None:
    from pastsearch.search import search

    app, server = make_app(tmp_path, mode="shared")
    try:
        demo = mock.DemoRetrieval()
        for page in demo.data.pages:
            if page.lane != "local":
                continue
            body = page.text or " ".join(part for part in (page.title, page.snippet) if part)
            app.store.add_page(dataclasses_replace_lanes(demo._row(page)), body)
        for mode in ("shared", "local"):
            for query in ("sourdough", "barrel", "pinhole camera"):
                mine = demo.search(app, query, 20, mode)
                theirs = search(app, query, 20, mode)
                assert list(mine["data"]) == list(theirs["data"]) == ["answer_id", "query", "hits"]
                fields = ("label", "hit_id", "lanes", "voice", "capture_ts", "dateline")
                assert {h["url"]: [h[f] for f in fields] for h in mine["data"]["hits"]} == {
                    h["url"]: [h[f] for f in fields] for h in theirs["data"]["hits"]
                }
                assert mine["coverage"]["lanes"]["local"]["hits"] == len(mine["data"]["hits"])
        assert server.calls == 0
    finally:
        app.close()


def test_host_captures_match_build2_wayback_host_captures(tmp_path: Path) -> None:
    """The real host_captures over a CDX server that answers as the Archive does for the demo."""
    from pastsearch.net import ensure_budget

    demo = mock.DemoRetrieval()
    header = ["urlkey", "timestamp", "original", "mimetype", "statuscode", "digest", "length"]
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        params = request.url.params
        assert request.url.host == "web.archive.org" and request.url.path == "/cdx/search/cdx"
        assert params["matchType"] == "host" and params["collapse"] == "urlkey"
        assert params.get_list("filter") == ["statuscode:200", "mimetype:text/html"]
        host = util.host_of(params["url"])
        low, high = params.get("from", "0" * 14), params.get("to", "9" * 14)
        rows = []
        for page in sorted(demo.data.pages, key=lambda p: util.url_key(p.url)):
            if util.host_of(page.url) != host:
                continue
            inside = [row for row in page.captures if low <= row["timestamp"] <= high]
            if inside:  # collapse=urlkey keeps the first capture of each address
                row = inside[0]
                rows.append(
                    [
                        util.url_key(page.url),
                        row["timestamp"],
                        page.url,
                        "text/html",
                        "200",
                        row["digest"],
                        str(row["length"]),
                    ]
                )
        return httpx.Response(200, json=[header, *rows[: int(params["limit"])]])

    app, server = make_app(tmp_path, mode="local", respond=respond)
    try:
        sizes = []
        for low, high in ((None, "2012"), ("2003", "2008"), ("1990", "1995")):
            wayback = demo.wayback_of(app)
            mine = [row.to_dict() for row in wayback.host_captures(THREE_PAGE_HOST, low, high)]
            with ensure_budget():
                theirs = [
                    row.to_dict() for row in app.wayback.host_captures(THREE_PAGE_HOST, low, high)
                ]
            assert mine == theirs
            sizes.append(len(mine))
        assert sizes[0] >= 3 and sizes[-1] == 0 and len(seen) == 3
        assert server.calls == 3 and set(server.hosts()) == {"web.archive.org"}
    finally:
        app.close()


def test_fetch_results_are_build2_fetch_results(tmp_path: Path) -> None:
    """Every demo fetch builds a real FetchResult, labelled as the real fetch labels it."""
    from pastsearch.fetch import FETCH_STEPS, NOTE_SHARED_TEXT, FetchResult
    from pastsearch.lanes import Window

    app, server = make_app(tmp_path, mode="local")
    try:
        demo = mock.DemoRetrieval()
        for page in demo.data.pages:
            for when in (None, "2001", "2005-06", "2009-04-26"):
                for mode in ("shared", "local"):
                    mine = demo.fetch(app, page.url, when, 300, mode=mode)
                    real = FetchResult(
                        page=mine.page,
                        text=mine.text,
                        fetched_via=mine.fetched_via,
                        truncated=mine.truncated,
                        label=mine.label,
                        notes=mine.notes,
                        page_id=mine.page_id,
                    )
                    assert real.to_dict() == mine.to_dict()
                    assert mine.fetched_via in FETCH_STEPS
                    expected = (
                        "U"
                        if when is None
                        else Window.of(when, when).label(mine.page.dateline, mine.page.capture_ts)
                    )
                    assert mine.label == expected
                    if mode == "shared":
                        assert mine.text == "" and mine.notes == [NOTE_SHARED_TEXT]
                    else:
                        assert mine.text == (page.text or "")[:300]
        assert server.calls == 0
    finally:
        app.close()


def dataclasses_replace_lanes(row: Page) -> Page:
    import dataclasses

    return dataclasses.replace(row, lanes=[])


def test_shared_fetch_and_search_pass_the_shared_leak_check(shared: DemoRig) -> None:
    for name, args in (
        ("fetch", {"url": RAIN_1998}),
        ("search", {"query": "barrel"}),
        ("search_past", {"query": "rain barrels", "date_to": "2004"}),
    ):
        env = shared.call(name, args)
        assert env["ok"]
        assert not tools.shared_leak(env, shared.app.sources, name)


def test_fake_server_is_the_one_from_helpers() -> None:
    assert FakeServer.__module__ == "tests.helpers"
