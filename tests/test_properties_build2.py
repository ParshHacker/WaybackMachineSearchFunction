"""Property tests of Build 2 (contract 14.4; BUILD2_NOTES "Tests that must exist").

There is no hypothesis dependency: each property runs 50 seeded
``random.Random`` cases, generated offline on example domains, against the
real modules and a mock web (``World``). Every property has a control, so it
cannot pass because nothing ran: the same inputs on a fresh data root, without
the limit or the exclusion under test, show the thing the property forbids.
Cases use addresses that are neither cached nor stored (unless the case is
about a stored or cached one), so a request is never missing for another reason.

P-cap       no tool call sends more than 6 requests to the Archive.
P-daily     with the day's Archive budget spent, no path sends one; with the
            lane limits at 0, Arquivo.pt, HN and Common Crawl get none.
P-excluded  no output of any path holds an excluded row; shared mode shows no
            Delicious or HN row.
P-local     ``search`` makes no network call at all.
P-quotes    every quote of the extractive answer is exact and validates.
"""

from __future__ import annotations

import json
import random
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

from pastsearch import cli, net, timeline
from pastsearch.answer_extractive import extractive_answer
from pastsearch.app import App
from pastsearch.citecheck import validate
from pastsearch.config import Config
from pastsearch.fetch import fetch
from pastsearch.lanes.delicious import ingest
from pastsearch.models import Page
from pastsearch.net import BudgetExhausted, CapExceeded, Excluded, NotArchived
from pastsearch.search import search, search_past
from pastsearch.trails import trails
from pastsearch.util import sha1_b32, to_ts14
from pastsearch.wayback import CDX_FIELDS
from tests.helpers import FakeClock, FakeServer

CASES = 50
CAP = 6
FIRST_TS = 20050601000000  # the capture every availability answer names
WORDS = (
    "river bridge market lantern harbour garden station kettle orchard meadow window "
    "letter ribbon candle pebble thistle saddle copper violin marble ferry tunnel"
).split()


def is_archive(host: str) -> bool:
    return host == "archive.org" or host.endswith(".archive.org")


def page_html(words: str) -> bytes:
    return f"<html><head><title>t</title></head><body><p>{words}</p></body></html>".encode()


ALIVE_HTML = page_html(" ".join(WORDS * 30))  # long enough never to look parked


# --------------------------------------------------------------- the mock web


@dataclass
class World:
    """The mock web: the Archive's endpoints, three lane hosts and live sites.

    Live hosts are told apart by their first label: ``dead*`` answers 404,
    ``arch*`` redirects into the Wayback Machine, anything else is alive.
    ``hops[url]`` is the number of redirects a replay of ``url`` makes before
    its capture; ``cdx_hops[url]`` the same for a CDX query of ``url``.
    """

    hops: dict[str, int] = field(default_factory=dict)
    cdx_hops: dict[str, int] = field(default_factory=dict)
    no_capture: set[str] = field(default_factory=set)
    cdx_rows: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    hn: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        params = {k: v[-1] for k, v in parse_qs(request.url.query.decode()).items()}
        if host == "archive.org" and path == "/wayback/available":
            url = params["url"]
            if url in self.no_capture:
                return httpx.Response(200, json={"url": url, "archived_snapshots": {}})
            closest = {"status": "200", "available": True, "timestamp": str(FIRST_TS),
                       "url": f"http://web.archive.org/web/{FIRST_TS}/{url}"}  # fmt: skip
            return httpx.Response(
                200, json={"url": url, "archived_snapshots": {"closest": closest}}
            )
        if host == "web.archive.org" and path.startswith("/cdx/search/cdx"):
            return self._cdx(request, params)
        if host == "web.archive.org":
            match = re.match(r"^/web/(\d{14})id_/(.+)$", request.url.raw_path.decode())
            if match:
                ts, url = int(match.group(1)), match.group(2)
                if ts - FIRST_TS < self.hops.get(url, 0):
                    return httpx.Response(302, headers={"Location": f"/web/{ts + 1}id_/{url}"})
                return httpx.Response(200, content=page_html(f"{url} kettle river"),
                                      headers={"Content-Type": "text/html"})  # fmt: skip
            return httpx.Response(200, content=ALIVE_HTML, headers={"Content-Type": "text/html"})
        if host == "hn.algolia.com":
            return httpx.Response(200, json={"hits": self.hn.get(params.get("query", ""), [])})
        if host == "arquivo.pt":
            return httpx.Response(200, json={"response_items": []})
        if host == "index.commoncrawl.org" and path == "/collinfo.json":
            crawl = {"id": "CC-MAIN-2005-22", "name": "a crawl",
                     "cdx-api": "https://index.commoncrawl.org/CC-MAIN-2005-22-index"}  # fmt: skip
            return httpx.Response(200, json=[crawl])
        if host.endswith("commoncrawl.org"):
            return httpx.Response(404, text="no captures")
        if host.startswith("dead"):
            return httpx.Response(404, text="gone")
        if host.startswith("arch"):
            target = f"https://web.archive.org/web/2005/{request.url}"
            return httpx.Response(301, headers={"Location": target})
        return httpx.Response(200, content=ALIVE_HTML, headers={"Content-Type": "text/html"})

    def _cdx(self, request: httpx.Request, params: dict[str, str]) -> httpx.Response:
        url = params["url"]
        hop = int(params.get("hop", "0"))
        if hop < self.cdx_hops.get(url, 0):
            query = dict(params, hop=str(hop + 1))
            return httpx.Response(302, headers={"Location": f"/cdx/search/cdx?{urlencode(query)}"})
        rows = self.cdx_rows.get(url)
        if rows is None:
            rows = [(f"{url}page{k}.html" if url.endswith("/") else url, f"2005010{k}000000")
                    for k in range(1, 4)]  # fmt: skip
        lines = [list(CDX_FIELDS)]
        for original, ts in rows:
            digest = sha1_b32((original + ts).encode())
            lines.append(["com,example)/", ts, original, "text/html", "200", digest, "900"])
        return httpx.Response(200, json=lines)

    def archive_calls(self) -> int:
        return sum(1 for request in self.requests if is_archive(request.url.host))

    def calls_to(self, suffix: str) -> int:
        return sum(1 for request in self.requests if request.url.host.endswith(suffix))


def make_cfg(root: Path, **overrides: Any) -> Config:
    """A configuration on its own fresh data root under ``root``."""
    settings: dict[str, Any] = {
        "enable_arquivo": False,
        "enable_hn": False,
        "enable_commoncrawl": False,
        "daily_wayback_requests": 50000,
        "check_dead_limit": 20,
    }
    settings.update(overrides)
    return Config(archive_root=root / "archive", models_root=root / "models", **settings)


@pytest.fixture
def opened() -> Iterator[list[App]]:
    apps: list[App] = []
    yield apps
    for app in apps:
        app.close()


@pytest.fixture
def new_app(opened: list[App], clock: FakeClock) -> Callable[[Config, World], App]:
    def make(cfg: Config, world: World) -> App:
        server = FakeServer(clock, world)
        app = App(cfg, httpx.MockTransport(server), clock=clock, sleep=clock.sleep,
                  wall_clock=clock)  # fmt: skip
        opened.append(app)
        return app

    return make


class Borrowed:
    """The test's own App, lent to a CLI command, which may not close it."""

    def __init__(self, app: App) -> None:
        self._app = app

    def __getattr__(self, name: str) -> Any:
        return getattr(self._app, name)

    def close(self) -> None:
        pass


def run_cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    app: App,
    *argv: str,
) -> tuple[int, dict[str, Any]]:
    monkeypatch.setattr(cli, "build_app", lambda cfg: Borrowed(app))
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


class WorkerWayback:
    """Stand-in for App.wayback (contract 7.2 signatures) that sends every request with
    ``worker=True``. The flag must not lift an open per-answer budget (contract 4.3 step 7)."""

    def __init__(self, real: Any) -> None:
        self.real = real

    def availability(self, url: str, when: Any = None, *, worker: bool = False) -> Any:
        return self.real.availability(url, when, worker=True)

    def memento(
        self, url: str, timestamp: Any, *, digest: str | None = None, worker: bool = False
    ) -> Any:
        return self.real.memento(url, timestamp, digest=digest, worker=True)


def store_pages(
    app: App, token: str, hosts: Sequence[str], *, capture: str = "2005-06-01T00:00:00Z"
) -> list[str]:
    """One stored page (with its bytes) per host, each holding ``token``; their URLs."""
    urls = []
    for host in hosts:
        url = f"http://{host}/p.html"
        text = f"{token} {host} kettle river lantern"
        raw = page_html(text)
        page = Page(url=url, host=host, source="wayback", capture_ts=capture, digest=sha1_b32(raw))
        app.store.add_page(page, text, raw=raw)
        urls.append(url)
    return urls


def tool_fetch(app: App, url: str, **kwargs: Any) -> object:
    """``fetch``, with the refusals it may raise returned instead."""
    try:
        return fetch(app, url, **kwargs)
    except (CapExceeded, BudgetExhausted, NotArchived, Excluded) as exc:
        return exc


# --------------------------------------------------------------------- P-cap


def test_p_cap_fetch_with_redirect_chains(tmp_path: Path, new_app: Callable[..., App]) -> None:
    world = World()
    app = new_app(make_cfg(tmp_path), world)
    rng = random.Random(1401)
    for case in range(CASES):
        url = f"https://c{case}.example.net/page.html"
        hops = rng.randint(0, 9)
        world.hops[url] = hops
        before = world.archive_calls()
        result = tool_fetch(app, url, when="2005-06-01", mode=rng.choice(["shared", "local"]))
        sent = world.archive_calls() - before
        assert 1 <= sent <= CAP  # control: the case did reach the Archive
        if hops + 2 <= CAP:  # availability, then the replay and its hops
            assert sent == hops + 2 and getattr(result, "fetched_via", None) == "wayback"
        else:
            assert sent == CAP and isinstance(result, CapExceeded)


def test_p_cap_search_past_with_dead_pages(tmp_path: Path, new_app: Callable[..., App]) -> None:
    world = World()
    app = new_app(make_cfg(tmp_path), world)
    rng = random.Random(1402)
    for case in range(CASES):
        dead = rng.randint(0, 15)
        token = f"zq{case}dead"
        hosts = [f"dead{j}-c{case}.example.net" for j in range(dead)]
        hosts += [f"alive{j}-c{case}.example.net" for j in range(rng.randint(0, 3))]
        store_pages(app, token, hosts)
        before = world.archive_calls()
        result = search_past(app, token, "2005", "2005", mode="local")
        sent = world.archive_calls() - before
        assert result["ok"] is True
        assert len(result["data"]["dead_pages"]) == dead
        assert sent == min(dead, CAP)  # one availability lookup per dead page, up to the cap
        assert result["coverage"]["remote"]["used"] == sent
        if dead > CAP:
            assert result["coverage"]["lanes"]["wayback"]["status"] == "skipped_cap"


def test_p_cap_cli_history(
    tmp_path: Path,
    new_app: Callable[..., App],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    world = World()
    app = new_app(make_cfg(tmp_path), world)
    rng = random.Random(1403)
    for case in range(CASES):
        url = f"https://c{case}.example.net/history.html"
        world.cdx_hops[url] = rng.randint(0, 9)
        before = world.archive_calls()
        code, env = run_cli(monkeypatch, capsys, app, "history", url)
        sent = world.archive_calls() - before
        assert 1 <= sent <= CAP
        if world.cdx_hops[url] + 1 <= CAP:
            assert code == 0 and len(env["data"]["versions"]) == 3
        else:
            assert code == 1 and env["error"]["kind"] == "cap_exceeded" and sent == CAP


def test_p_cap_cli_host_as_of(
    tmp_path: Path,
    new_app: Callable[..., App],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    world = World()
    app = new_app(make_cfg(tmp_path), world)
    rng = random.Random(1404)
    for case in range(CASES):
        host = f"c{case}.example.net"
        world.cdx_hops[f"http://{host}/"] = hops = rng.randint(0, 9)
        before = world.archive_calls()
        code, env = run_cli(monkeypatch, capsys, app, "host-as-of", host, "--from", "2005",
                            "--to", "2005", "--mode", "local")  # fmt: skip
        sent = world.archive_calls() - before
        assert 1 <= sent <= CAP
        assert (code == 0) is (hops + 1 <= CAP)
        if code == 1:
            assert env["error"]["kind"] == "cap_exceeded" and sent == CAP


def test_p_cap_nested_tools_share_one_budget(tmp_path: Path, new_app: Callable[..., App]) -> None:
    world = World()
    app = new_app(make_cfg(tmp_path), world)
    rng = random.Random(1405)
    for case in range(CASES):
        token = f"zq{case}nest"
        dead = rng.randint(0, 8)
        store_pages(app, token, [f"dead{j}-c{case}.example.org" for j in range(dead)])
        urls = [f"https://f{k}-c{case}.example.org/" for k in range(rng.randint(1, 3))]
        for url in urls:
            world.hops[url] = rng.randint(0, 4)
        before = world.archive_calls()
        with net.ensure_budget(CAP) as budget:
            search_past(app, token, "2005", "2005", mode="local")
            for url in urls:
                tool_fetch(app, url, when="2005", mode="local")
        sent = world.archive_calls() - before
        assert 1 <= sent <= CAP and budget.used == sent


def test_p_cap_a_worker_flag_never_lifts_the_open_budget(
    tmp_path: Path, new_app: Callable[..., App]
) -> None:
    world = World()
    app = new_app(make_cfg(tmp_path), world)
    app.wayback = WorkerWayback(app.wayback)  # type: ignore[assignment]
    rng = random.Random(1406)
    for case in range(CASES):
        before = world.archive_calls()
        if case % 2:
            url = f"https://w{case}.example.net/page.html"
            world.hops[url] = rng.randint(0, 9)
            result = tool_fetch(app, url, when="2005-06-01", mode="local")
            assert isinstance(result, CapExceeded) is (world.hops[url] + 2 > CAP)
        else:
            token = f"zq{case}worker"
            store_pages(
                app, token, [f"dead{j}-w{case}.example.net" for j in range(rng.randint(1, 12))]
            )
            search_past(app, token, "2005", "2005", mode="local")
        sent = world.archive_calls() - before
        assert 1 <= sent <= CAP


def test_p_cap_dead_pages_that_redirect_into_the_archive(
    tmp_path: Path, new_app: Callable[..., App]
) -> None:
    world = World()
    app = new_app(make_cfg(tmp_path), world)
    rng = random.Random(1407)
    for case in range(CASES):
        token = f"zq{case}arch"
        count = rng.randint(1, 12)
        store_pages(app, token, [f"arch{j}-c{case}.example.com" for j in range(count)])
        before = world.archive_calls()
        result = search_past(app, token, "2005", "2005", mode="local")
        sent = world.archive_calls() - before
        assert result["ok"] is True
        assert 1 <= sent <= CAP  # the live checks' hops into the Archive share the cap
        assert result["coverage"]["remote"]["used"] == sent


# ------------------------------------------------------------------- P-daily

DAILY_KINDS = ("fetch", "search_past", "history", "host_as_of", "nested", "worker",
               "memento_worker", "cdx_worker", "lanes")  # fmt: skip


def run_daily_path(
    kind: str,
    case: int,
    app: App,
    world: World,
    rng: random.Random,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> set[str]:
    """Run one path of P-daily; the refusal kinds it ended with (error kinds or skips)."""
    seen: set[str] = set()
    tag = f"c{case}{kind.replace('_', '')}"
    if kind in ("fetch", "worker"):
        url = f"https://{tag}.example.net/page.html"
        world.hops[url] = rng.randint(0, 3)
        result = tool_fetch(app, url, when="2005-06-01", mode="local")
        if isinstance(result, BudgetExhausted):
            seen.add("budget_exhausted")
    elif kind == "search_past":
        token = f"zq{tag}"
        store_pages(app, token, [f"dead{j}-{tag}.example.net" for j in range(rng.randint(1, 5))])
        env = search_past(app, token, "2005", "2005", mode="local")
        seen.add(env["coverage"]["lanes"]["wayback"]["status"])
    elif kind == "history":
        code, env = run_cli(monkeypatch, capsys, app, "history", f"https://{tag}.example.net/")
        seen.add(env["error"]["kind"] if code else "ok")
    elif kind == "host_as_of":
        code, env = run_cli(monkeypatch, capsys, app, "host-as-of", f"{tag}.example.net",
                            "--from", "2005", "--mode", "local")  # fmt: skip
        seen.add(env["error"]["kind"] if code else "ok")
    elif kind == "nested":
        token = f"zq{tag}"
        store_pages(app, token, [f"dead{j}-{tag}.example.net" for j in range(rng.randint(1, 3))])
        with net.ensure_budget(CAP):
            env = search_past(app, token, "2005", "2005", mode="local")
            seen.add(env["coverage"]["lanes"]["wayback"]["status"])
            result = tool_fetch(app, f"https://{tag}.example.net/", when="2005", mode="local")
            if isinstance(result, BudgetExhausted):
                seen.add("budget_exhausted")
    elif kind in ("memento_worker", "cdx_worker"):
        wayback = app.wayback
        try:  # outside any budget: allowed only with worker=True, and still under the daily cap
            if kind == "memento_worker":
                wayback.memento(f"https://{tag}.example.net/", "20050601000000", worker=True)
            else:
                wayback.cdx(f"https://{tag}.example.net/", worker=True)
        except BudgetExhausted:
            seen.add("budget_exhausted")
    elif kind == "lanes":
        token = f"zq{tag}"
        world.hn[token] = []
        env = search_past(app, token, "2005", "2005", mode="local")
        seen.update(env["coverage"]["lanes"][name]["status"] for name in ("arquivo", "hn"))
        url = f"https://{tag}.example.org/cc.html"
        world.no_capture.add(url)
        tool_fetch(app, url, when="2005", mode="local")
    return seen


def test_p_daily_a_spent_day_stops_every_path(
    tmp_path: Path,
    new_app: Callable[..., App],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lanes_on = {"enable_arquivo": True, "enable_hn": True, "enable_commoncrawl": True,
                "daily_wayback_requests": 1000}  # fmt: skip
    spent_world, control_world = World(), World()
    spent = new_app(
        make_cfg(tmp_path / "spent", daily_lane_requests={"arquivo": 0, "hn": 0,
                                                           "commoncrawl": 0}, **lanes_on),
        spent_world,
    )  # fmt: skip
    control = new_app(make_cfg(tmp_path / "control", **lanes_on), control_world)
    spent.store.budget_spend(wayback_requests=spent.cfg.daily_wayback_requests)
    rng = random.Random(1408)
    for case in range(CASES):
        kind = DAILY_KINDS[case % len(DAILY_KINDS)]
        real = {name: app.wayback for name, app in (("spent", spent), ("control", control))}
        if kind == "worker":  # for this path only, every Wayback request says worker=True
            spent.wayback = WorkerWayback(real["spent"])  # type: ignore[assignment]
            control.wayback = WorkerWayback(real["control"])  # type: ignore[assignment]
        seed = rng.random()
        before = spent_world.archive_calls(), len(spent_world.requests)
        ended = run_daily_path(kind, case, spent, spent_world, random.Random(seed),
                               monkeypatch, capsys)  # fmt: skip
        assert spent_world.archive_calls() == before[0], kind  # not one Archive request
        if kind == "lanes":
            assert ended == {"skipped_budget"}
            lane_hosts = ("arquivo.pt", "hn.algolia.com", "commoncrawl.org")
            assert sum(spent_world.calls_to(host) for host in lane_hosts) == 0
        else:
            assert ended & {"budget_exhausted", "skipped_budget"}, kind
        # Control: the same path on a fresh data root with the day not spent.
        sent = control_world.archive_calls()
        lane_calls = sum(control_world.calls_to(h) for h in ("arquivo.pt", "hn.algolia.com",
                                                               "commoncrawl.org"))  # fmt: skip
        run_daily_path(kind, case, control, control_world, random.Random(seed), monkeypatch,
                       capsys)  # fmt: skip
        assert control_world.archive_calls() > sent, kind
        if kind == "lanes":
            after = sum(control_world.calls_to(h) for h in ("arquivo.pt", "hn.algolia.com",
                                                             "commoncrawl.org"))  # fmt: skip
            assert after - lane_calls >= 3  # Arquivo.pt, HN and Common Crawl were asked
        spent.wayback = real["spent"]  # type: ignore[assignment]
        control.wayback = real["control"]  # type: ignore[assignment]


# ---------------------------------------------------------------- P-excluded

PRIVATE = {"delicious", "hn"}


def assert_nothing_private(value: Any) -> None:
    """No Delicious or HN source, lane or n_users anywhere in ``value`` (shared mode)."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("lane", "source"):
                assert item not in PRIVATE, value
            if key == "n_users":
                assert item is None, value
            if key == "lanes" and isinstance(item, list):
                assert not PRIVATE & set(item), value
            assert_nothing_private(item)
    elif isinstance(value, list):
        for item in value:
            assert_nothing_private(item)


@dataclass
class Case:
    token: str
    hosts: list[str]
    pages: list[tuple[str, str]]  # (url, capture_ts)
    exclusions: list[tuple[str, str | None, str | None]]


def iso(rng: random.Random, start: int = 2004, end: int = 2006) -> str:
    year = rng.randint(start, end)
    return (
        f"{year}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}T{rng.randint(0, 23):02d}:00:00Z"
    )


def make_case(case: int, rng: random.Random) -> Case:
    token = f"tok{case}x"
    hosts = [f"h{j}-c{case}.example.org" for j in range(3)]
    pages = [(f"http://{rng.choice(hosts)}/p{k}.html", iso(rng)) for k in range(4)]
    exclusions: list[tuple[str, str | None, str | None]] = []
    for _ in range(rng.randint(1, 2)):
        target = rng.choice([rng.choice(pages)[0], f"http://{rng.choice(hosts)}/"])
        low = rng.choice([None, "2004", "2005", "2006"])
        high = rng.choice([None, "2005", "2006"]) if low is None else rng.choice([None, "2006"])
        exclusions.append((target, low, high))
    return Case(token, hosts, pages, exclusions)


def fill(app: App, world: World, case: Case, rng: random.Random) -> None:
    """Store the case's pages, with links between them, and plan its HN and CDX answers."""
    urls = [url for url, _ in case.pages]
    for url, capture in case.pages:
        text = f"{case.token} " + " ".join(rng.choice(WORDS) for _ in range(rng.randint(30, 60)))
        raw = page_html(text)
        host = urlsplit(url).hostname or ""
        page = Page(url=url, host=host, source="wayback", capture_ts=capture, digest=sha1_b32(raw))
        app.store.add_page(page, text, raw=raw, outlinks=[u for u in urls if u != url])
        world.cdx_rows[url] = [(url, to_ts14(iso(rng)) or "") for _ in range(3)] + [
            (url, to_ts14(capture) or "")
        ]
    for host in case.hosts:
        world.cdx_rows[f"http://{host}/"] = [(u, to_ts14(c) or "") for u, c in case.pages
                                             if urlsplit(u).hostname == host]  # fmt: skip
    pool = urls + [f"http://{host}/n.html" for host in case.hosts]
    world.hn[case.token] = [
        {"objectID": f"{rng.randint(1, 10**6)}", "title": "t", "url": rng.choice(pool),
         "created_at_i": 1109635200 + rng.randint(0, 10**7), "points": 1, "num_comments": 0}
        for _ in range(2)
    ]  # fmt: skip


def delicious_rows(cases: Sequence[Case], rng: random.Random) -> str:
    lines = []
    for case in cases:
        pool = [url for url, _ in case.pages] + [f"http://{h}/d.html" for h in case.hosts]
        for url in rng.sample(pool, 3):
            for user in range(rng.randint(1, 3)):
                ts = 1104537600 + rng.randint(0, 3 * 10**7)
                lines.append(f"x\tu{user}\t{url}\t{ts}\t{case.token}\tkites")
    return "\n".join(lines) + "\n"


class Leaks:
    """Counts, per output kind, the excluded rows each app showed."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

    def check(self, kind: str, excluded: bool, control: bool) -> None:
        if excluded:
            assert control, f"{kind}: an excluded row reached the output"
            self.counts[kind] = self.counts.get(kind, 0) + 1


def outputs(
    app: App,
    world: World,
    case: Case,
    mode: str,
    excluded: Callable[[str, str | None], bool],
    leaks: Leaks,
    control: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rng: random.Random,
) -> None:
    """Run every path for one case in one mode; every row shown goes through ``leaks``."""
    found = search_past(app, case.token, "2004", "2006", mode=mode, limit=30)
    assert found["ok"] is True
    for hit in found["data"]["hits"]:
        leaks.check("search_past", excluded(hit["url"], hit["capture_ts"]), control)
    by_search = search(app, case.token, mode=mode)
    for hit in by_search["data"]["hits"]:
        leaks.check("search", excluded(hit["url"], hit["capture_ts"]), control)
    if mode == "shared":
        assert_nothing_private(found["data"])
        assert_nothing_private(by_search["data"])

    buckets = timeline.timeline(case.token, "2004", "2006", app=app, mode=mode)
    shown = sum(1 for url, capture in case.pages if not excluded(url, capture))
    assert sum(bucket.total for bucket in buckets) == (len(case.pages) if control else shown)
    if control and len(case.pages) != shown:
        leaks.check("timeline", True, control)  # the control counted the excluded pages

    for hit in found["data"]["hits"][:1]:  # local mode asks the Delicious map (DuckDB): one hit
        for trail in trails(app, found["data"]["answer_id"], hit["hit_id"], mode=mode):
            leaks.check("trails", excluded(trail.url, None), control)

    answer = extractive_answer(app, case.token, "2004", "2006", mode)
    assert validate(answer, app, mode).ok
    for quote in answer.period + answer.later_copies:
        leaks.check("answer", excluded(quote.url, quote.capture_ts), control)
    if mode == "shared":
        assert_nothing_private(answer.to_dict())

    url, capture = rng.choice(case.pages)
    stamp = to_ts14(capture) or ""
    other = iso(rng)
    world.no_capture.add(url)
    for target, when in ((url, capture), (f"https://web.archive.org/web/{stamp}/{url}", None),
                         (url, other)):  # fmt: skip
        result = tool_fetch(app, target, when=when, mode=mode)
        doomed = excluded(url, capture) or (when is not None and excluded(url, when))
        if isinstance(result, Excluded):
            assert not control and doomed
        else:
            assert getattr(result, "page", None) is not None, result
            leaks.check("fetch", doomed, control)


def history_rows(
    app: App, case: Case, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> list[tuple[str, str]]:
    """(url, 14-digit time) of every row history and host-as-of show for the case."""
    # The page and host of the case's first exclusion: the rows most likely to be excluded.
    target = case.exclusions[0][0]
    host = urlsplit(target).hostname or ""
    url = target if target.endswith(".html") else case.pages[0][0]
    rows: list[tuple[str, str]] = []
    code, env = run_cli(monkeypatch, capsys, app, "history", url)
    assert code == 0
    for version in env["data"]["versions"]:
        rows += [(url, version["first_ts"]), (url, version["last_ts"])]
    code, env = run_cli(monkeypatch, capsys, app, "host-as-of", host, "--from", "2004",
                        "--to", "2006", "--mode", "local")  # fmt: skip
    assert code == 0
    rows += [(row["original"], row["timestamp"]) for row in env["data"]["captures"]]
    return rows


def test_p_excluded_no_path_shows_an_excluded_row(
    tmp_path: Path,
    new_app: Callable[..., App],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rng = random.Random(1409)
    cases = [make_case(case, rng) for case in range(CASES)]
    tsv = tmp_path / "bookmarks.tsv"
    tsv.write_text(delicious_rows(cases, rng), encoding="utf-8")
    worlds = {"ex": World(), "control": World()}
    apps = {name: new_app(make_cfg(tmp_path / name, enable_hn=True), worlds[name])
            for name in worlds}  # fmt: skip
    for app in apps.values():
        ingest(app.cfg, [tsv], wall_clock=app.wall_clock)
    ledger = apps["ex"].exclusions
    leaks = Leaks()
    for number, case in enumerate(cases):
        seed = rng.random()
        for name, app in apps.items():
            fill(app, worlds[name], case, random.Random(seed))
        # history and host-as-of answers are cached before the exclusions exist.
        before = history_rows(apps["ex"], case, monkeypatch, capsys)
        for target, low, high in case.exclusions:
            ledger.add(target, low, high)

        def excluded(url: str, when: str | None) -> bool:
            return ledger.is_excluded(url, when)

        for name, app in apps.items():
            control = name == "control"
            calls = worlds[name].archive_calls()
            rows = history_rows(app, case, monkeypatch, capsys)
            if not control:
                assert worlds[name].archive_calls() == calls  # from the cache
                assert set(rows) <= set(before)
            for url, ts in rows:
                leaks.check("history", excluded(url, ts), control)
            for mode in ("shared", "local"):
                outputs(app, worlds[name], case, mode, excluded, leaks, control, monkeypatch,
                        capsys, random.Random(seed + number))  # fmt: skip
    # Control: without the exclusions, every kind of output did show excluded rows.
    assert set(leaks.counts) == {"search_past", "search", "timeline", "trails", "answer",
                                 "fetch", "history"}, leaks.counts  # fmt: skip


def test_p_excluded_shared_mode_never_shows_delicious_or_hn(
    tmp_path: Path, new_app: Callable[..., App]
) -> None:
    rng = random.Random(1410)
    cases = [make_case(case, rng) for case in range(CASES)]
    tsv = tmp_path / "bookmarks.tsv"
    tsv.write_text(delicious_rows(cases, rng), encoding="utf-8")
    world = World()
    app = new_app(make_cfg(tmp_path, enable_hn=True), world)
    ingest(app.cfg, [tsv], wall_clock=app.wall_clock)
    private_local = 0
    for case in cases:
        fill(app, world, case, random.Random(rng.random()))
        shared = search_past(app, case.token, "2004", "2006", mode="shared")
        assert_nothing_private(shared["data"])
        assert shared["coverage"]["lanes"]["delicious"]["status"] == "not_enabled"
        assert shared["coverage"]["lanes"]["hn"]["status"] == "not_enabled"
        # Control: local mode on the same data does show them.
        local = search_past(app, case.token, "2004", "2006", mode="local")
        private_local += sum(1 for hit in local["data"]["hits"]
                             if PRIVATE & {hit["lane"], *hit["lanes"]})  # fmt: skip
    assert world.calls_to("hn.algolia.com") == CASES  # only the local searches asked HN
    assert private_local > 0


# ------------------------------------------------------------------- P-local


def test_p_local_search_makes_no_network_call(tmp_path: Path, new_app: Callable[..., App]) -> None:
    world = World()
    app = new_app(make_cfg(tmp_path, enable_arquivo=True, enable_hn=True,
                           enable_commoncrawl=True), world)  # fmt: skip
    store_pages(app, "harbourmaster", [f"local{j}.example.com" for j in range(5)])
    rng = random.Random(1411)
    found = 0
    for _ in range(CASES):
        words = rng.sample([*WORDS, "harbourmaster", "zebra", "ünïcode", "a+b", '"x"'], 3)
        query = " ".join(words) + rng.choice(["", " OR", " NEAR(", "*", " -kettle"])
        result = search(app, query, mode=rng.choice(["shared", "local"]))
        assert result["ok"] is True
        if "harbourmaster" in words or "kettle" in words or "river" in words:
            assert result["data"]["hits"]  # control: the search did run over the store
            found += 1
    assert world.requests == [] and found > 0


# ------------------------------------------------------------------ P-quotes


def test_p_quotes_are_exact_and_validate(tmp_path: Path, new_app: Callable[..., App]) -> None:
    world = World()
    app = new_app(make_cfg(tmp_path), world)
    rng = random.Random(1412)
    quoted = 0
    for case in range(CASES):
        token = f"quo{case}te"
        for k in range(rng.randint(1, 5)):
            words = [rng.choice(WORDS) for _ in range(rng.randint(20, 200))]
            for _ in range(rng.randint(1, 4)):
                words.insert(rng.randrange(len(words) + 1), rng.choice([token, token.upper()]))
            text = rng.choice([" ", "  ", "\n", " \t"]).join(words)
            raw = page_html(text)
            host = f"q{k}-c{case}.example.{rng.choice(['com', 'org', 'net'])}"
            capture = iso(rng, 2004, 2006)
            dateline = rng.choice([None, capture[:10]])
            page = Page(url=f"http://{host}/{k}.html", host=host, source="wayback",
                        capture_ts=capture, dateline=dateline, digest=sha1_b32(raw))  # fmt: skip
            app.store.add_page(page, text, raw=raw)
        mode = rng.choice(["shared", "local"])
        question = f"{token} {rng.choice(WORDS)} {rng.choice(WORDS)}"
        answer = extractive_answer(app, question, "2004", "2006", mode)
        quotes = [q for q in answer.period + answer.later_copies if q.text is not None]
        assert quotes, "control: the stored pages gave at least one quote"
        for q in quotes:
            assert app.store.get_text(q.page_id)[q.start : q.end] == q.text
        assert validate(answer, app, mode).ok
        quoted += len(quotes)
    assert quoted >= CASES and world.requests == []


# ------------------------------------------------------- the uncapped guard


def files_with_uncapped(root: Path) -> list[str]:
    """Package files outside net.py whose text holds ``uncapped=True``."""
    return sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("*.py")
        if path.name != "net.py" or path.parent != root
        if "uncapped=True" in path.read_text(encoding="utf-8")
    )


def test_uncapped_true_appears_nowhere_outside_net_py(tmp_path: Path) -> None:
    package = Path(net.__file__).parent
    assert files_with_uncapped(package) == []
    # Control: the scan finds the text where it is planted, in any subpackage.
    planted = tmp_path / "pkg"
    (planted / "lanes").mkdir(parents=True)
    (planted / "net.py").write_text("x = dict(uncapped=True)\n", encoding="utf-8")
    (planted / "lanes" / "net.py").write_text("get(u, uncapped=True)\n", encoding="utf-8")
    (planted / "fetch.py").write_text("get(u, uncapped=True)\n", encoding="utf-8")
    assert files_with_uncapped(planted) == ["fetch.py", "lanes/net.py"]
