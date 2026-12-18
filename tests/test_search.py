"""The search tools (pastsearch/search.py): search_past over stand-in lanes, and search."""

from __future__ import annotations

import dataclasses
import re
import threading
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from pastsearch import lanes as lanes_module
from pastsearch import net
from pastsearch import search as search_module
from pastsearch.app import App
from pastsearch.config import Config
from pastsearch.coverage import INTERNAL_REASON
from pastsearch.lanes import (
    REASON_LICENCE,
    REASON_NOT_INGESTED,
    LanePlan,
    LaneResult,
    build,
    result_from_exception,
)
from pastsearch.models import Hit, Page
from pastsearch.net import Offline
from pastsearch.search import search, search_past
from pastsearch.util import DateLike, parse_date, sha1_b32, to_iso, to_ts14
from tests.helpers import FakeClock, FakeServer, Responder

ANSWER_ID = re.compile(r"^a[a-z2-7]{26}$")
AVAILABILITY_URL = "https://archive.org/wayback/available"
SOURCE_OF = {"local": "wayback", "arquivo": "arquivo", "delicious": "delicious", "hn": "hn"}
DATA_KEYS = ["answer_id", "query", "window", "hits", "voices", "timeline", "dead_pages",
             "archived_of_dead"]  # fmt: skip


# ------------------------------------------------------------------ helpers


def make_app(
    cfg: Config, clock: FakeClock, respond: Responder | None = None
) -> tuple[App, FakeServer]:
    server = FakeServer(clock, respond)
    app = App(cfg, httpx.MockTransport(server), clock=clock, sleep=clock.sleep, wall_clock=clock)
    return app, server


def no_requests(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected request to {request.url.host}")


def archive_requests(server: FakeServer) -> int:
    return sum(
        1 for host in server.hosts() if host == "archive.org" or host.endswith(".archive.org")
    )


@pytest.fixture
def made(cfg: Config, clock: FakeClock) -> Iterator[list[App]]:
    """Closes every App a test builds."""
    apps: list[App] = []
    yield apps
    for app in apps:
        app.close()


@pytest.fixture
def app_server(cfg: Config, clock: FakeClock, made: list[App]) -> tuple[App, FakeServer]:
    app, server = make_app(cfg, clock, no_requests)
    made.append(app)
    return app, server


@pytest.fixture
def app(app_server: tuple[App, FakeServer]) -> App:
    return app_server[0]


def make_hit(url: str, lane: str, score: float = 1.0, *, capture: str | None = "2005-06-01T00:00:00Z",
             dateline: str | None = None, snippet: str | None = None, source: str | None = None,
             evidence_date: str | None = None, basis: str | None = None, count: int = 0,
             extra: dict[str, Any] | None = None) -> Hit:  # fmt: skip
    page = Page(url=url, host="", source=source or SOURCE_OF[lane], capture_ts=capture,
                dateline=dateline, snippet=snippet)  # fmt: skip
    return Hit(page=page, lane=lane, score=score, evidence_date=evidence_date,
               evidence_basis=basis, evidence_count=count, extra=extra or {})  # fmt: skip


class FakeLane:
    """A stand-in search lane with the exact signature of contract 5.3 (no **kwargs)."""

    def __init__(self, name: str, hits: Sequence[Hit] = (), *, result: LaneResult | None = None,
                 error: BaseException | None = None, block: threading.Event | None = None,
                 notes: Sequence[tuple[str, str]] = (), remote: bool | None = None,
                 on_search: Callable[[], None] | None = None) -> None:  # fmt: skip
        self.name = name
        self.source_id = name
        self.remote = name in ("arquivo", "hn") if remote is None else remote
        self.hits = list(hits)
        self.result = result
        self.error = error
        self.block = block
        self.notes = list(notes)
        self.on_search = on_search
        self.calls: list[tuple[str, DateLike, DateLike, int]] = []

    def available(self, app: App) -> tuple[bool, str]:
        return True, ""

    def search(self, query: str, date_from: DateLike, date_to: DateLike, limit: int) -> LaneResult:
        self.calls.append((query, date_from, date_to, limit))
        if self.on_search is not None:
            self.on_search()
        if self.block is not None:
            self.block.wait(5)
        if self.error is not None:
            raise self.error
        if self.result is not None:
            return self.result
        return LaneResult(self.hits[:limit], "searched", window=("2005-01-01", "2005-12-31"),
                          notes=self.notes)  # fmt: skip


class FakeLanes:
    """Stand-in for App.lanes(mode, names=None) -> list[LanePlan] (contract 5.3)."""

    def __init__(self, *plans: LanePlan) -> None:
        self.plans = list(plans)
        self.calls: list[tuple[str, Sequence[str] | None]] = []

    def __call__(self, mode: str, names: Sequence[str] | None = None) -> list[LanePlan]:
        self.calls.append((mode, names))
        return [plan for plan in self.plans if names is None or plan.name in names]


def ready(*lanes: FakeLane, skipped: Sequence[tuple[str, str, str]] = ()) -> FakeLanes:
    plans = [LanePlan(lane.name, lane, "ready", "") for lane in lanes]  # type: ignore[arg-type]
    plans += [LanePlan(name, None, status, reason) for name, status, reason in skipped]
    return FakeLanes(*plans)


@dataclass(frozen=True)
class FakeRow:
    """What the dead-page step reads of a wayback.CdxRow."""

    timestamp: str
    original: str

    @property
    def capture_ts(self) -> str:
        return to_iso(self.timestamp) or ""


class FakeWayback:
    """Stand-in for Wayback.availability (contract 7.2): one cdx-pool request through app.net."""

    def __init__(self, app: App) -> None:
        self.app = app
        self.calls: list[tuple[str, DateLike]] = []

    def availability(
        self, url: str, when: DateLike = None, *, worker: bool = False
    ) -> FakeRow | None:
        self.calls.append((url, when))
        params = [("url", url)]
        if when is not None:
            params.append(("timestamp", to_ts14(parse_date(when)) or ""))
        response = self.app.net.get(AVAILABILITY_URL, params=params, kind="cdx", worker=worker)  # type: ignore[arg-type]
        closest = response.json().get("archived_snapshots", {}).get("closest")
        if not closest or closest.get("available") is not True:
            return None
        return FakeRow(closest["timestamp"], url)


def availability_server(captures: dict[str, str]) -> Responder:
    """The Archive's availability API for ``{url: 14-digit timestamp}``; anything else fails."""

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "archive.org" and request.url.path == "/wayback/available":
            url = request.url.params["url"]
            body: dict[str, Any] = {"url": url, "archived_snapshots": {}}
            if url in captures:
                ts = captures[url]
                body["archived_snapshots"]["closest"] = {
                    "status": "200", "available": True, "timestamp": ts,
                    "url": f"http://web.archive.org/web/{ts}/{url}",
                }  # fmt: skip
            return httpx.Response(200, json=body)
        raise AssertionError(f"unexpected request to {request.url.host}")

    return respond


def add_page(app: App, url: str, text: str, *, capture_ts: str, dateline: str | None = None) -> int:
    raw = f"<html><body>{text}</body></html>".encode()
    page = Page(url=url, host="", source="wayback", capture_ts=capture_ts, dateline=dateline,
                digest=sha1_b32(raw))  # fmt: skip
    page_id, created = app.store.add_page(page, text, raw=raw)
    assert created
    return page_id


def words(n: int, word: str = "word") -> str:
    return " ".join(f"{word}{i}" for i in range(n))


# --------------------------------------------------------------- coverage


class _StandIn:
    """Stand-in lane classes for the real lanes.build (LANE_CLASSES is pointed at them)."""

    name = ""
    source_id = ""
    remote = False

    def __init__(self, app: App) -> None:
        self.app = app

    def available(self, app: App) -> tuple[bool, str]:
        return True, ""

    def search(self, query: str, date_from: DateLike, date_to: DateLike, limit: int) -> LaneResult:
        hit = make_hit(f"http://{self.name}.example.com/", self.name)
        return LaneResult([hit], "searched", window=("2005-01-01", "2005-12-31"))


class StandInLocal(_StandIn):
    name = source_id = "local"


class StandInDelicious(_StandIn):
    name = source_id = "delicious"

    def available(self, app: App) -> tuple[bool, str]:
        return False, REASON_NOT_INGESTED


class StandInArquivo(_StandIn):
    name = source_id = "arquivo"
    remote = True


class StandInHN(_StandIn):
    name = source_id = "hn"
    remote = True


@pytest.fixture
def stand_in_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lanes_module, "LANE_CLASSES", {
        "local": "tests.test_search:StandInLocal",
        "delicious": "tests.test_search:StandInDelicious",
        "arquivo": "tests.test_search:StandInArquivo",
        "hn": "tests.test_search:StandInHN",
    })  # fmt: skip


def test_every_plan_appears_in_coverage(
    app: App, stand_in_registry: None, live: dict[str, Any]
) -> None:
    app.lanes = lambda mode, names=None: build(app, mode, names)  # type: ignore[attr-defined]
    shared = search_past(app, "zebra", "2005", "2005")
    assert shared["ok"], shared["error"]
    lanes = shared["coverage"]["lanes"]
    assert set(lanes) == {"local", "delicious", "arquivo", "hn", "live_check"}
    assert (lanes["local"]["status"], lanes["local"]["hits"]) == ("searched", 1)
    assert (lanes["arquivo"]["status"], lanes["arquivo"]["hits"]) == ("searched", 1)
    assert lanes["arquivo"]["window"] == {"from": "2005-01-01", "to": "2005-12-31"}
    for name in ("delicious", "hn"):
        assert (lanes[name]["status"], lanes[name]["reason"]) == ("not_enabled", REASON_LICENCE)
    assert (lanes["live_check"]["status"], lanes["live_check"]["reason"]) == (
        "not_enabled", "local mode only",
    )  # fmt: skip
    notes = [(n["kind"], n["text"]) for n in shared["coverage"]["notes"]]
    assert ("terms", "Arquivo.pt: terms of use not yet read by a person") in notes
    assert not any("Hacker News" in text for _, text in notes)  # hn did not run
    assert {h["lane"] for h in shared["data"]["hits"]} == {"local", "arquivo"}

    local = search_past(app, "zebra", "2005", "2005", mode="local")
    assert local["ok"], local["error"]
    assert len(live["calls"]) == 3  # every hit is alive: no Wayback lookup
    lanes = local["coverage"]["lanes"]
    assert (lanes["delicious"]["status"], lanes["delicious"]["reason"]) == (
        "not_ingested", REASON_NOT_INGESTED,
    )  # fmt: skip
    assert lanes["hn"]["status"] == "searched"
    notes = [n["text"] for n in local["coverage"]["notes"]]
    assert any(text.startswith("Hacker News") for text in notes)


@pytest.fixture
def release() -> Iterator[threading.Event]:
    event = threading.Event()
    yield event
    event.set()


def test_a_lane_past_the_time_limit_is_a_timeout(
    app: App, monkeypatch: pytest.MonkeyPatch, release: threading.Event
) -> None:
    monkeypatch.setattr(lanes_module, "LANE_TIMEOUT_S", 0.01)
    slow = FakeLane("arquivo", [make_hit("http://slow.example.org/", "arquivo")], block=release)
    fast = FakeLane("local", [make_hit("http://fast.example.com/", "local")])
    app.lanes = ready(fast, slow)  # type: ignore[attr-defined]
    result = search_past(app, "zebra", "2005", "2005")
    assert result["ok"]
    lanes = result["coverage"]["lanes"]
    assert (lanes["arquivo"]["status"], lanes["arquivo"]["reason"]) == ("timeout", "timed out")
    assert lanes["arquivo"]["hits"] is None
    assert [h["url"] for h in result["data"]["hits"]] == ["http://fast.example.com/"]


def test_a_skipped_lane_result_is_recorded_with_its_reason(app: App) -> None:
    offline = FakeLane(
        "arquivo", result=result_from_exception(Offline("http://secret.example.com/"))
    )
    app.lanes = ready(FakeLane("local"), offline)  # type: ignore[attr-defined]
    result = search_past(app, "zebra", "2005", None)
    lane = result["coverage"]["lanes"]["arquivo"]
    assert (lane["status"], lane["reason"]) == ("skipped_offline", "offline")
    assert "secret" not in str(result)


def test_a_lane_that_raises_is_an_error_and_the_answer_goes_on(app: App) -> None:
    broken = FakeLane("arquivo", error=RuntimeError("http://secret.example.com/ broke"))
    good = FakeLane("local", [make_hit("http://good.example.com/", "local")])
    app.lanes = ready(good, broken)  # type: ignore[attr-defined]
    result = search_past(app, "zebra", "2005", "2005")
    assert result["ok"]
    lane = result["coverage"]["lanes"]["arquivo"]
    assert (lane["status"], lane["reason"]) == ("error", INTERNAL_REASON)
    assert len(result["data"]["hits"]) == 1
    assert "secret" not in str(result)


def test_a_value_error_from_a_lane_is_not_hidden_in_coverage(app: App) -> None:
    app.lanes = ready(FakeLane("local", error=ValueError("bad limit 999")))  # type: ignore[attr-defined]
    result = search_past(app, "zebra", "2005", "2005")
    assert not result["ok"]
    assert result["error"]["kind"] == "internal"
    assert "999" not in result["error"]["message"]


def test_a_lane_result_of_the_wrong_shape_is_an_error(app: App) -> None:
    other = FakeLane("arquivo", [make_hit("http://x.example.com/", "local")])
    app.lanes = ready(FakeLane("local"), other)  # type: ignore[attr-defined]
    result = search_past(app, "zebra", "2005", "2005")
    assert result["ok"]
    assert result["coverage"]["lanes"]["arquivo"]["status"] == "error"
    assert result["data"]["hits"] == []


def test_lane_time_is_measured_with_the_app_clock(app: App, clock: FakeClock) -> None:
    lane = FakeLane("local", [make_hit("http://a.example.com/", "local")],
                    on_search=lambda: clock.advance(0.25))  # fmt: skip
    app.lanes = ready(lane)  # type: ignore[attr-defined]
    result = search_past(app, "zebra", "2005", "2005")
    assert result["coverage"]["lanes"]["local"]["ms"] == 250


def test_lane_notes_go_to_coverage(app: App) -> None:
    lane = FakeLane("local", [make_hit("http://a.example.com/", "local")],
                    notes=[("population", "Stand-in posters, not the general public")])  # fmt: skip
    app.lanes = ready(lane)  # type: ignore[attr-defined]
    notes = search_past(app, "zebra", "2005", "2005")["coverage"]["notes"]
    assert {"kind": "population", "text": "Stand-in posters, not the general public"} in notes


def test_no_ready_lane_gives_no_hits(app: App) -> None:
    app.lanes = ready(skipped=[("arquivo", "not_enabled", "turned off in the configuration")])  # type: ignore[attr-defined]
    result = search_past(app, "zebra", "2005", "2005")
    assert result["ok"] and result["data"]["hits"] == []
    assert result["coverage"]["lanes"]["arquivo"]["status"] == "not_enabled"


# -------------------------------------------------------------- filtering


def test_excluded_and_licence_gated_hits_never_reach_the_answer(
    app: App, live: dict[str, Any]
) -> None:
    app.exclusions.add("http://private.example.org/")
    local = FakeLane("local", [
        make_hit("http://kept.example.com/", "local"),
        make_hit("http://private.example.org/diary", "local"),
        make_hit("http://bookmarked.example.net/", "local", evidence_date="2005-01-01",
                 basis="bookmark", count=2),
    ])  # fmt: skip
    hn = FakeLane("hn", [make_hit("http://story.example.com/", "hn", capture=None)])
    app.lanes = ready(local, hn)  # type: ignore[attr-defined]
    shared = search_past(app, "zebra", "2005", "2005")
    assert [h["url"] for h in shared["data"]["hits"]] == ["http://kept.example.com/"]
    local_mode = search_past(app, "zebra", "2005", "2005", mode="local", lanes=["local", "hn"])
    found = {h["url"] for h in local_mode["data"]["hits"]}
    assert "http://private.example.org/diary" not in found
    assert {"http://story.example.com/", "http://bookmarked.example.net/"} <= found


# ----------------------------------------------------------------- limits


def test_limit_and_per_lane(app: App) -> None:
    hits = [make_hit(f"http://site{i}.example.com/", "local", 10.0 - i / 10) for i in range(12)]
    lane = FakeLane("local", hits)
    app.lanes = ready(lane)  # type: ignore[attr-defined]
    result = search_past(app, "  zebra  ", "2005", "2005-06", limit=3)
    assert len(result["data"]["hits"]) == 3
    assert lane.calls[-1] == ("zebra", "2005", "2005-06", 6)
    search_past(app, "zebra", "2005", None, limit=80)
    assert lane.calls[-1][3] == 100
    assert result["data"]["query"] == "zebra"


def test_the_lanes_argument_picks_lanes(app: App) -> None:
    fakes = ready(FakeLane("local"), FakeLane("arquivo"))
    app.lanes = fakes  # type: ignore[attr-defined]
    result = search_past(app, "zebra", "2005", "2005", lanes=["arquivo"])
    assert fakes.calls[-1] == ("shared", ["arquivo"])
    assert set(result["coverage"]["lanes"]) == {"arquivo", "live_check"}
    assert result["request"]["lanes"] == ["arquivo"]
    search_past(app, "zebra", "2005", "2005", lanes=[])
    assert fakes.calls[-1] == ("shared", None)


def test_rank_mode_reaches_the_ranking(app: App) -> None:
    p3 = make_hit("http://p3.example.com/", "local", dateline="2005-03-01",
                  capture="2009-01-01T00:00:00Z")  # fmt: skip
    e = make_hit("http://e.example.org/", "local", dateline="2004-01-01")
    app.lanes = ready(FakeLane("local", [p3, e]))  # type: ignore[attr-defined]
    gated = search_past(app, "zebra", "2005", "2005")
    brief = search_past(app, "zebra", "2005", "2005", rank_mode="brief")
    assert [h["label"] for h in gated["data"]["hits"]] == ["E", "P3"]
    assert [h["label"] for h in brief["data"]["hits"]] == ["P3", "E"]
    assert brief["request"]["rank_mode"] == "brief"


# -------------------------------------------------------- shared snippets


def test_shared_mode_cuts_remote_snippets_to_25_words(app: App, live: dict[str, Any]) -> None:
    original = "  " + words(40) + " …"
    hit = make_hit("http://far.example.org/", "arquivo", snippet=original)
    app.lanes = ready(FakeLane("arquivo", [hit]))  # type: ignore[attr-defined]
    shared = search_past(app, "zebra", "2005", "2005")["data"]["hits"][0]["snippet"]
    assert len(shared.split()) == 25
    assert original.startswith(shared) and shared.endswith("word24")
    local = search_past(app, "zebra", "2005", "2005", mode="local", lanes=["arquivo"])
    assert local["data"]["hits"][0]["snippet"] == original


def test_a_stored_page_caps_its_snippet_at_a_tenth_of_its_words(app: App) -> None:
    page_id = add_page(
        app, "http://stored.example.com/", words(100), capture_ts="2005-02-01T00:00:00Z"
    )
    snippet = words(30)
    hit = make_hit(
        "http://stored.example.com/", "local", snippet=snippet, extra={"page_id": page_id}
    )
    app.lanes = ready(FakeLane("local", [hit]))  # type: ignore[attr-defined]
    cut = search_past(app, "zebra", "2005", "2005")["data"]["hits"][0]["snippet"]
    assert cut == words(10) and snippet.startswith(cut)
    short_id = add_page(
        app, "http://short.example.com/", "tiny page", capture_ts="2005-02-01T00:00:00Z"
    )
    short = make_hit(
        "http://short.example.com/", "local", snippet="tiny page", extra={"page_id": short_id}
    )
    app.lanes = ready(FakeLane("local", [short]))  # type: ignore[attr-defined]
    assert search_past(app, "zebra", "2005", "2005")["data"]["hits"][0]["snippet"] == "tiny"


def test_quotes_per_voice_leaves_later_hits_of_a_voice_as_pointers(
    cfg: Config, clock: FakeClock, made: list[App]
) -> None:
    app, _ = make_app(dataclasses.replace(cfg, quotes_per_voice=1), clock, no_requests)
    made.append(app)
    hits = [
        make_hit("http://one.example.com/a", "local", 3.0, snippet="first snippet here"),
        make_hit("http://one.example.com/b", "local", 2.0, snippet="second snippet here"),
        make_hit("http://two.example.org/", "local", 1.0, snippet="other voice"),
    ]
    app.lanes = ready(FakeLane("local", hits))  # type: ignore[attr-defined]
    result = search_past(app, "zebra", "2005", "2005")["data"]["hits"]
    assert [(h["url"], h["snippet"]) for h in result] == [
        ("http://one.example.com/a", "first snippet here"),
        ("http://one.example.com/b", None),
        ("http://two.example.org/", "other voice"),
    ]


# -------------------------------------------------------- coverage record


def test_the_coverage_record_names_the_ledger_and_thin_evidence(app: App) -> None:
    app.exclusions.add("http://gone.example.net/")
    app.lanes = ready(FakeLane("local", [make_hit("http://a.example.com/", "local")]))  # type: ignore[attr-defined]
    one = search_past(app, "zebra", "2005", "2005")
    cov = one["coverage"]
    assert cov["exclusions"]["version"] == app.exclusions.version()
    assert cov["exclusions"]["freshness"]["active"] == 1
    assert cov["evidence_thin"] is True
    assert cov["window"] == {"from": "2005", "to": "2005"}
    assert cov["remote"] == {"used": 0, "left_undone": 0, "undone": []}
    two = [make_hit("http://a.example.com/", "local"), make_hit("http://b.example.org/", "local")]
    app.lanes = ready(FakeLane("local", two))  # type: ignore[attr-defined]
    assert search_past(app, "zebra", "2005", "2005")["coverage"]["evidence_thin"] is False
    later = [make_hit("http://a.example.com/", "local", capture="2010-01-01T00:00:00Z"),
             make_hit("http://b.example.org/", "local", capture="2010-01-01T00:00:00Z")]  # fmt: skip
    app.lanes = ready(FakeLane("local", later))  # type: ignore[attr-defined]
    assert search_past(app, "zebra", "2005", "2005")["coverage"]["evidence_thin"] is True


# ------------------------------------------------------------- dead pages


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """search._live_check replaced: ``state["answers"][url]`` -> its result; calls recorded."""
    state: dict[str, Any] = {"answers": {}, "calls": []}

    def fake(app: App, url: str) -> dict[str, Any]:
        state["calls"].append(url)
        return state["answers"].get(url, {"url": url, "status": 200, "alive": True, "reason": ""})

    monkeypatch.setattr(search_module, "_live_check", fake)
    return state


def dead(url: str, status: int = 404, reason: str = "HTTP 404") -> dict[str, Any]:
    return {"url": url, "status": status, "alive": False, "reason": reason}


def test_dead_pages_and_their_archived_copies_in_local_mode(
    cfg: Config, clock: FakeClock, made: list[App], live: dict[str, Any]
) -> None:
    gone, parked = "http://gone.example.com/2005", "http://parked.example.org/"
    app, server = make_app(cfg, clock, availability_server({gone: "20050601000000"}))
    made.append(app)
    app.wayback = FakeWayback(app)  # type: ignore[attr-defined]
    live["answers"] = {gone: dead(gone), parked: dead(parked, 200, "parked domain")}
    hits = [
        make_hit(gone, "local", 3.0),
        make_hit("http://alive.example.net/", "local", 2.0),
        make_hit(parked, "local", 1.5),
        make_hit("http://fetched.example.com/", "local", 1.0, source="live"),
    ]
    app.lanes = ready(FakeLane("local", hits))  # type: ignore[attr-defined]
    result = search_past(app, "zebra", "2005", "2005", mode="local")
    assert result["ok"], result["error"]
    data = result["data"]
    assert data["dead_pages"] == [
        {"url": gone, "status": 404, "reason": "HTTP 404"},
        {"url": parked, "status": 200, "reason": "parked domain"},
    ]
    assert data["archived_of_dead"] == [{
        "url": gone, "capture_ts": "2005-06-01T00:00:00Z",
        "replay_url": f"https://web.archive.org/web/20050601000000/{gone}",
    }]  # fmt: skip
    assert "http://fetched.example.com/" not in live["calls"]  # a live page is not re-checked
    assert len(live["calls"]) == 3
    assert app.wayback.calls == [(gone, "2005"), (parked, "2005")]  # type: ignore[attr-defined]
    lanes = result["coverage"]["lanes"]
    assert (lanes["live_check"]["status"], lanes["live_check"]["hits"]) == ("searched", 3)
    assert (lanes["wayback"]["status"], lanes["wayback"]["hits"]) == ("searched", 1)
    assert result["coverage"]["remote"]["used"] == archive_requests(server) == 2
    assert app.store.answers.has(data["answer_id"], gone)


def test_the_dead_page_check_stops_at_its_limit(
    cfg: Config, clock: FakeClock, made: list[App], live: dict[str, Any]
) -> None:
    app, _ = make_app(dataclasses.replace(cfg, check_dead_limit=2), clock, no_requests)
    made.append(app)
    hits = [make_hit(f"http://site{i}.example.com/", "local", 5.0 - i) for i in range(5)]
    app.lanes = ready(FakeLane("local", hits))  # type: ignore[attr-defined]
    result = search_past(app, "zebra", "2005", "2005", mode="local")
    assert live["calls"] == ["http://site0.example.com/", "http://site1.example.com/"]
    assert result["data"]["dead_pages"] == []
    assert "wayback" not in result["coverage"]["lanes"]  # no lookup was needed


def test_shared_mode_never_checks_the_live_web(app: App, live: dict[str, Any]) -> None:
    app.lanes = ready(FakeLane("local", [make_hit("http://a.example.com/", "local")]))  # type: ignore[attr-defined]
    live["answers"] = {"http://a.example.com/": dead("http://a.example.com/")}
    result = search_past(app, "zebra", "2005", "2005", mode="shared")
    assert live["calls"] == []
    assert (result["data"]["dead_pages"], result["data"]["archived_of_dead"]) == ([], [])


def test_the_cap_stops_the_archive_lookups_at_six(
    cfg: Config, clock: FakeClock, made: list[App], live: dict[str, Any]
) -> None:
    urls = [f"http://dead{i}.example.com/" for i in range(8)]
    app, server = make_app(cfg, clock, availability_server(dict.fromkeys(urls, "20050601000000")))
    made.append(app)
    app.wayback = FakeWayback(app)  # type: ignore[attr-defined]
    live["answers"] = {url: dead(url) for url in urls}
    hits = [make_hit(url, "local", 10.0 - i / 10) for i, url in enumerate(urls)]
    app.lanes = ready(FakeLane("local", hits))  # type: ignore[attr-defined]
    result = search_past(app, "zebra", "2005", "2005", mode="local", limit=10)
    assert result["ok"]
    assert archive_requests(server) == 6
    assert len(result["data"]["dead_pages"]) == 8
    assert len(result["data"]["archived_of_dead"]) == 6
    wayback = result["coverage"]["lanes"]["wayback"]
    assert (wayback["status"], wayback["reason"]) == (
        "skipped_cap",
        "per-answer request cap reached",
    )
    assert wayback["hits"] == 6  # partly searched, then stopped
    assert result["coverage"]["remote"] == {"used": 6, "left_undone": 2, "undone": []}


def test_an_outer_budget_is_shared(
    cfg: Config, clock: FakeClock, made: list[App], live: dict[str, Any]
) -> None:
    urls = [f"http://dead{i}.example.com/" for i in range(3)]
    app, server = make_app(cfg, clock, availability_server({}))
    made.append(app)
    app.wayback = FakeWayback(app)  # type: ignore[attr-defined]
    live["answers"] = {url: dead(url) for url in urls}
    app.lanes = ready(FakeLane("local", [make_hit(url, "local") for url in urls]))  # type: ignore[attr-defined]
    with net.ensure_budget(6) as outer:
        for _ in range(4):
            app.wayback.availability("http://other.example.com/")  # type: ignore[attr-defined]
        result = search_past(app, "zebra", "2005", "2005", mode="local")
        assert outer.used == 6
    assert archive_requests(server) == 6
    assert result["coverage"]["lanes"]["wayback"]["status"] == "skipped_cap"
    assert result["coverage"]["remote"]["left_undone"] == 1


# ------------------------------------------------------------ answer, shape


def test_the_answer_log_holds_every_returned_url(app: App) -> None:
    hits = [make_hit(f"http://site{i}.example.com/", "local", 5.0 - i) for i in range(4)]
    app.lanes = ready(FakeLane("local", hits))  # type: ignore[attr-defined]
    data = search_past(app, "zebra", "2005", "2005")["data"]
    assert ANSWER_ID.match(data["answer_id"])
    for hit in data["hits"]:
        assert app.store.answers.has(data["answer_id"], hit["url"])
        assert app.store.answers.url_of(data["answer_id"], hit["hit_id"]) == hit["url"]
    assert not app.store.answers.has(data["answer_id"], "http://never.example.com/")
    assert app.store.asks.count() == 1


def test_the_data_keys_and_their_order(app: App) -> None:
    hit = make_hit("http://a.example.com/", "local", dateline="2005-01-02")
    app.lanes = ready(FakeLane("local", [hit]))  # type: ignore[attr-defined]
    result = search_past(app, "zebra crossings", "2005", "2005")
    assert list(result) == [
        "ok",
        "data",
        "error",
        "coverage",
        "warnings",
        "request",
        "api",
        "version",
    ]
    data = result["data"]
    assert list(data) == DATA_KEYS
    assert data["window"] == {"from": "2005-01-01", "to": "2005-12-31"}
    assert data["query"] == "zebra crossings"
    assert data["hits"][0]["label"] == "P1"
    assert set(data["hits"][0]) >= {"url", "lane", "score", "label", "voice", "hit_id", "extra"}
    assert data["voices"] == [{"voice": "a.example.com", "kind": "unknown", "hits": 1,
                               "labels": {"P1": 1}}]  # fmt: skip
    assert result["request"] == {
        "tool": "search_past", "query": "zebra crossings",
        "window": {"from": "2005-01-01", "to": "2005-12-31"}, "limit": 30, "lanes": None,
        "mode": "shared", "rank_mode": "gated",
    }  # fmt: skip


def test_voices_are_summarised_most_hits_first(app: App) -> None:
    hits = [
        make_hit("http://b.example.org/1", "local", 5.0, dateline="2005-01-01"),
        make_hit("http://b.example.org/2", "local", 4.0),
        make_hit("http://geocities.com/athens/1234/", "local", 3.0, capture="2009-01-01T00:00:00Z"),
    ]
    app.lanes = ready(FakeLane("local", hits))  # type: ignore[attr-defined]
    voices = search_past(app, "zebra", "2005", "2005")["data"]["voices"]
    assert voices == [
        {"voice": "b.example.org", "kind": "unknown", "hits": 2, "labels": {"P1": 1, "P2": 1}},
        {"voice": "geocities.com/athens/1234", "kind": "personal", "hits": 1, "labels": {"L": 1}},
    ]
    # The order is by hits, then voice, not by where a voice's first hit ranks.
    later = [
        make_hit("http://z.example.net/", "local", 9.0, dateline="2005-01-01"),
        make_hit("http://y.example.org/1", "local", 5.0),
        make_hit("http://y.example.org/2", "local", 4.0),
        make_hit("http://c.example.com/", "local", 3.0),
    ]
    app.lanes = ready(FakeLane("local", later))  # type: ignore[attr-defined]
    voices = search_past(app, "zebra", "2005", "2005")["data"]["voices"]
    assert [(v["voice"], v["hits"]) for v in voices] == [
        ("y.example.org", 2), ("c.example.com", 1), ("z.example.net", 1),
    ]  # fmt: skip


def test_the_timeline_counts_the_ranked_hits_before_the_limit(app: App) -> None:
    hits = [make_hit("http://a.example.com/", "local", 3.0, capture="2005-03-01T00:00:00Z"),
            make_hit("http://b.example.org/", "local", 2.0, capture="2006-03-01T00:00:00Z"),
            make_hit("http://c.example.net/", "local", 1.0, capture="2007-03-01T00:00:00Z")]  # fmt: skip
    app.lanes = ready(FakeLane("local", hits))  # type: ignore[attr-defined]
    data = search_past(app, "zebra", "2005", "2007", limit=2)["data"]  # each lane is asked for 4
    assert len(data["hits"]) == 2
    assert [(b["start"], b["total"]) for b in data["timeline"]] == [
        ("2005", 1), ("2006", 1), ("2007", 1),
    ]  # fmt: skip


def test_the_timeline_is_by_month_for_short_windows(app: App) -> None:
    hits = [make_hit("http://a.example.com/", "local", capture="2005-03-01T00:00:00Z"),
            make_hit("http://b.example.org/", "local", capture="2010-01-01T00:00:00Z")]  # fmt: skip
    app.lanes = ready(FakeLane("local", hits))  # type: ignore[attr-defined]
    short = search_past(app, "zebra", "2005-01", "2006-12")["data"]["timeline"]
    assert len(short) == 24 and short[0]["start"] == "2005-01"
    assert short[2] == {"start": "2005-03", "total": 1, "counts": {
        "P1": 0, "P2": 1, "E": 0, "P3": 0, "B": 0, "L": 0, "U": 0}}  # fmt: skip
    long = search_past(app, "zebra", "2005", "2007-01")["data"]["timeline"]
    assert [b["start"] for b in long] == ["2005", "2006", "2007"]
    open_side = search_past(app, "zebra", "2004", None)["data"]["timeline"]
    assert [b["start"] for b in open_side] == [str(y) for y in range(2004, 2011)]
    open_start = search_past(app, "zebra", None, "2012")["data"]["timeline"]
    assert [b["start"] for b in open_start] == [str(y) for y in range(2005, 2013)]
    none = search_past(app, "zebra", "2001", "2002")["data"]["timeline"]
    assert none == []


def test_a_timeline_too_long_to_draw_is_left_out_with_a_note(app: App) -> None:
    app.lanes = ready(FakeLane("local", [make_hit("http://a.example.com/", "local")]))  # type: ignore[attr-defined]
    result = search_past(app, "zebra", "1200", "2005")
    assert result["ok"] and result["data"]["timeline"] == []
    assert {"kind": "timeline", "text": "the window is too long for a timeline"} in result[
        "coverage"
    ]["notes"]


@pytest.mark.parametrize(
    ("args", "kwargs"),
    [
        (("zebra", "2005-13", None), {}),
        (("zebra", None, None), {}),
        (("zebra", "", "  "), {}),
        (("zebra", "2006", "2005"), {}),
        (("zebra", 2005.5, None), {}),
        (("", "2005", "2005"), {}),
        (("   ", "2005", "2005"), {}),
        (("z" * 501, "2005", "2005"), {}),
        ((None, "2005", "2005"), {}),
        (("zebra", "2005", "2005"), {"limit": 0}),
        (("zebra", "2005", "2005"), {"limit": 101}),
        (("zebra", "2005", "2005"), {"limit": True}),
        (("zebra", "2005", "2005"), {"mode": "LOCAL"}),
        (("zebra", "2005", "2005"), {"rank_mode": "best"}),
        (("zebra", "2005", "2005"), {"lanes": ["local", "web"]}),
        (("zebra", "2005", "2005"), {"lanes": "local"}),
    ],
)
def test_bad_input_gives_a_bad_request_envelope(
    app: App, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> None:
    def refuse(*a: object, **k: object) -> None:
        raise AssertionError("bad input must not reach the lanes")

    app.lanes = refuse  # type: ignore[attr-defined]
    result = search_past(app, *args, **kwargs)
    assert result["ok"] is False and result["data"] is None
    assert result["error"]["kind"] == "bad_request"
    assert result["request"]["tool"] == "search_past"
    assert app.store.asks.count() == 0


def test_an_unexpected_failure_is_an_internal_envelope(app: App) -> None:
    def broken(mode: str, names: Sequence[str] | None = None) -> list[LanePlan]:
        raise RuntimeError("/private/path secret")

    app.lanes = broken  # type: ignore[attr-defined]
    result = search_past(app, "zebra", "2005", "2005")
    assert result["ok"] is False and result["error"]["kind"] == "internal"
    assert "secret" not in str(result)
    assert result["coverage"]["window"] == {"from": "2005", "to": "2005"}


# --------------------------------------------------------------- search()


@pytest.fixture
def corpus(app: App) -> dict[str, int]:
    return {
        "a2005": add_page(app, "http://zebra.example.com/a", "Zebra crossings were painted.",
                          capture_ts="2005-03-01T00:00:00Z", dateline="2005-02-01"),
        "a2009": add_page(app, "https://www.zebra.example.com/a/", "Zebra crossings, repainted.",
                          capture_ts="2009-03-01T00:00:00Z"),
        "other": add_page(app, "http://other.example.org/", "A zebra in the zoo.",
                          capture_ts="2006-01-01T00:00:00Z"),
        "private": add_page(app, "http://private.example.net/z", "Zebra diary.",
                            capture_ts="2006-01-01T00:00:00Z"),
        "long": add_page(app, "http://long.example.com/", "zebra " + words(99),
                         capture_ts="2006-01-01T00:00:00Z"),
    }  # fmt: skip


def test_search_makes_no_request_and_builds_no_lane(
    app_server: tuple[App, FakeServer], corpus: dict[str, int]
) -> None:
    app, server = app_server

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("search built the lanes")

    app.lanes = refuse  # type: ignore[attr-defined]
    app.wayback = refuse  # type: ignore[attr-defined]
    for mode in ("shared", "local"):
        result = search(app, "zebra", mode=mode)
        assert result["ok"], result["error"]
        assert result["data"]["hits"]
    assert server.calls == 0
    assert result["coverage"]["lanes"]["local"]["status"] == "searched"
    assert result["coverage"]["exclusions"]["version"] == app.exclusions.version()


def test_search_drops_excluded_rows(app: App, corpus: dict[str, int]) -> None:
    app.exclusions.add("http://private.example.net/")
    found = [h["url"] for h in search(app, "zebra")["data"]["hits"]]
    assert "http://private.example.net/z" not in found
    assert "http://other.example.org/" in found


def test_search_gives_one_hit_per_address_and_logs_every_hit(
    app: App, corpus: dict[str, int]
) -> None:
    result = search(app, "zebra", mode="local")
    data = result["data"]
    keys = [h["url"].replace("https://www.", "http://").rstrip("/") for h in data["hits"]]
    assert keys.count("http://zebra.example.com/a") == 1
    assert len(data["hits"]) == 4
    for hit in data["hits"]:
        assert app.store.answers.url_of(data["answer_id"], hit["hit_id"]) == hit["url"]
        assert hit["lane"] == "local" and isinstance(hit["extra"]["page_id"], int)
    scores = [h["score"] for h in data["hits"]]
    assert scores == sorted(scores, reverse=True)
    assert result["coverage"]["lanes"]["local"]["hits"] == 4


def test_search_data_and_request(app: App, corpus: dict[str, int]) -> None:
    result = search(app, " zebra ", limit=5)
    assert list(result["data"]) == ["answer_id", "query", "hits"]
    assert ANSWER_ID.match(result["data"]["answer_id"])
    assert result["data"]["query"] == "zebra"
    assert result["request"] == {"tool": "search", "query": "zebra", "limit": 5, "mode": "shared"}
    # An open window: every capture is in it.
    assert {h["label"] for h in result["data"]["hits"]} <= {"P1", "P2"}


def test_search_cuts_snippets_in_shared_mode_only(app: App, corpus: dict[str, int]) -> None:
    def snippet_of(result: dict[str, Any]) -> str:
        return next(
            h["snippet"] for h in result["data"]["hits"] if h["url"] == "http://long.example.com/"
        )

    shared = snippet_of(search(app, "zebra"))
    local = snippet_of(search(app, "zebra", mode="local"))
    assert len(shared.split()) == 10 and local.startswith(shared)
    assert len(local.split()) > 10


@pytest.mark.parametrize(
    "kwargs",
    [
        {"query": ""},
        {"query": "  "},
        {"query": "z" * 501},
        {"query": 7},
        {"limit": 0},
        {"limit": 101},
        {"limit": 1.5},
        {"mode": "public"},
    ],  # fmt: skip
)
def test_search_bad_input(app: App, kwargs: dict[str, Any]) -> None:
    args = {"query": "zebra", "limit": 20, "mode": "shared"} | kwargs
    result = search(app, args["query"], args["limit"], args["mode"])
    assert result["ok"] is False and result["error"]["kind"] == "bad_request"
    assert result["request"]["tool"] == "search"


def test_search_on_an_empty_store(app: App) -> None:
    result = search(app, "zebra")
    assert result["ok"] and result["data"]["hits"] == []
    assert result["coverage"]["lanes"]["local"]["hits"] == 0


def test_search_records_a_store_failure_as_a_skip(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    def offline(*args: object, **kwargs: object) -> None:
        raise Offline("http://secret.example.com/")

    monkeypatch.setattr(app.store, "search_fts_ids", offline)
    result = search(app, "zebra")
    assert result["ok"]
    assert result["coverage"]["lanes"]["local"]["status"] == "skipped_offline"
    assert "secret" not in str(result)


# ------------------------------------- notes the evaluation checks read


def _note_kinds(result: dict[str, Any]) -> list[tuple[str, str]]:
    return [(note["kind"], note["text"]) for note in result["coverage"]["notes"]]


def test_a_window_past_today_is_noted(app: App, clock: FakeClock) -> None:
    app.lanes = ready(FakeLane("local", [make_hit("http://a.example.com/", "local")]))  # type: ignore[attr-defined]
    today = datetime.fromtimestamp(clock(), UTC)
    past = search_past(app, "zebra", "2005", "2005")
    assert "window_future" not in [kind for kind, _ in _note_kinds(past)]
    ahead = search_past(app, "zebra", "2005", str(today.year + 1))
    assert ("window_future", search_module.NOTE_WINDOW_FUTURE) in _note_kinds(ahead)
    # A window that ends later today reaches past this moment too; an open end does not.
    assert "window_future" in dict(_note_kinds(search_past(app, "zebra", "2005", str(today.year))))
    assert "window_future" not in dict(_note_kinds(search_past(app, "zebra", "2005", None)))


def test_a_pivot_with_one_empty_side_is_noted(app: App) -> None:
    hits = [
        make_hit("http://a.example.com/", "local", capture="2005-03-01T00:00:00Z"),
        make_hit("http://b.example.org/", "local", capture="2005-09-01T00:00:00Z"),
    ]
    app.lanes = ready(FakeLane("local", hits))  # type: ignore[attr-defined]
    assert "before_after" not in dict(_note_kinds(search_past(app, "zebra", "2005", "2005")))
    both = search_past(app, "zebra", "2005", "2005", pivot="2005-06-01")
    assert "before_after" not in dict(_note_kinds(both))
    late = search_past(app, "zebra", "2005", "2005", pivot="2005-02-01")
    assert _note_kinds(late).count(("before_after", search_module.NOTE_NOTHING_BEFORE)) == 1
    early = search_past(app, "zebra", "2005", "2005", pivot="2005-12-01")
    assert ("before_after", search_module.NOTE_NOTHING_AFTER) in _note_kinds(early)
    app.lanes = ready(FakeLane("local", []))  # type: ignore[attr-defined]
    none = [text for kind, text in _note_kinds(search_past(app, "zebra", "2005", "2005", pivot="2005-06"))
            if kind == "before_after"]  # fmt: skip
    assert none == [search_module.NOTE_NOTHING_BEFORE, search_module.NOTE_NOTHING_AFTER]


@pytest.mark.parametrize("pivot", ["not a date", 2005.5, True, "2005-13"])
def test_an_unreadable_pivot_is_a_bad_request(app: App, pivot: object) -> None:
    app.lanes = ready(FakeLane("local", []))  # type: ignore[attr-defined]
    result = search_past(app, "zebra", "2005", "2005", pivot=pivot)  # type: ignore[arg-type]
    assert result["ok"] is False and result["error"]["kind"] == "bad_request"
