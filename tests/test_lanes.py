"""The lanes core (pastsearch/lanes/__init__.py): Window, finish_hits, lane results and plans."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import math
import re
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest

from pastsearch import lanes
from pastsearch.app import App
from pastsearch.config import Config
from pastsearch.coverage import LANE_STATUSES
from pastsearch.dating import period_label
from pastsearch.lanes import (
    LANE_CLASSES,
    LANE_TIMEOUT_S,
    REASON_DISABLED,
    REASON_LICENCE,
    REASON_NOT_INGESTED,
    LanePlan,
    LaneResult,
    Window,
    build,
    check_search_args,
    finish_hits,
    gate_context,
    hit_id_for,
    hit_key,
    result_from_exception,
)
from pastsearch.ledger import ExclusionLedger
from pastsearch.licences import load_sources
from pastsearch.models import Hit, Page
from pastsearch.net import NetError, Offline, PastsearchError, RateLimited
from pastsearch.store import Store
from pastsearch.util import in_window, url_key
from tests.helpers import FakeClock, FakeServer

HIT_ID = re.compile(r"^h[a-z2-7]{16}$")


def utc(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=UTC)  # type: ignore[misc]


class StubApp:
    """What finish_hits and build read from an App: store, exclusions, sources, cfg. No net."""

    def __init__(self, cfg: Config, store: Store, clock: FakeClock) -> None:
        self.cfg = cfg
        self.store = store
        self.sources = load_sources(cfg.sources_path)
        self.exclusions = ExclusionLedger(cfg.ledger_path, clock=clock)

    def close(self) -> None:
        self.exclusions.close()


@pytest.fixture
def app(cfg: Config, store: Store, clock: FakeClock) -> Iterator[StubApp]:
    stub = StubApp(cfg, store, clock)
    yield stub
    stub.close()


def page(url: str, *, capture_ts: str | None = None, dateline: str | None = None,
         source: str = "wayback") -> Page:  # fmt: skip
    return Page(url=url, host="", source=source, capture_ts=capture_ts, dateline=dateline)


# --------------------------------------------------------------------- Window


def test_a_year_window() -> None:
    window = Window.of("2005", "2005")
    assert (window.raw_from, window.raw_to) == ("2005", "2005")
    assert window.start == utc(2005, 1, 1) and window.end == utc(2005, 12, 31, 23, 59, 59)
    assert window.to_dict() == {"from": "2005-01-01", "to": "2005-12-31"}
    assert window.ts14() == ("20050101000000", "20051231235959")
    assert window.epoch() == (
        int(utc(2005, 1, 1).timestamp()),
        int(utc(2005, 12, 31, 23, 59, 59).timestamp()),
    )
    assert window.epoch() == (1104537600, 1136073599)
    assert not window.is_open


@pytest.mark.parametrize(
    ("date_from", "date_to", "expected"),
    [
        ("2005-02", "2005-02", {"from": "2005-02-01", "to": "2005-02-28"}),
        ("2004-02", "2004-02", {"from": "2004-02-01", "to": "2004-02-29"}),
        ("2005-06-15", "2005-06-15", {"from": "2005-06-15", "to": "2005-06-15"}),
        ("2005", None, {"from": "2005-01-01", "to": None}),
        (None, "2005-06", {"from": None, "to": "2005-06-30"}),
        ("20050615123000", "2005-06-16T08:00:00Z", {"from": "2005-06-15", "to": "2005-06-16"}),
        (None, None, {"from": None, "to": None}),
    ],
)
def test_to_dict_gives_the_days_of_start_and_end(
    date_from: str | None, date_to: str | None, expected: dict[str, str | None]
) -> None:
    assert Window.of(date_from, date_to).to_dict() == expected


def test_month_and_day_bounds_in_ts14_and_epoch() -> None:
    window = Window.of("2005-02", "2005-03-10")
    assert window.ts14() == ("20050201000000", "20050310235959")
    start, end = window.epoch()
    assert start == int(utc(2005, 2, 1).timestamp())
    assert end == int(utc(2005, 3, 10, 23, 59, 59).timestamp())
    assert Window.of("2005-06-15T12:30:45Z", None).ts14() == ("20050615123045", None)
    assert Window.of(None, "2005-06-15T12:30:45Z").epoch() == (
        None,
        int(utc(2005, 6, 15, 12, 30, 45).timestamp()),
    )


def test_epoch_rounds_down_to_whole_seconds() -> None:
    window = Window.of(datetime(1969, 12, 31, 23, 59, 59, 500000, tzinfo=UTC), None)
    assert window.start is not None
    # to_iso keeps whole seconds, so the bound is 23:59:59 and its epoch is -1.
    assert window.epoch() == (-1, None)
    # A bound written with a fraction of a second keeps it; epoch() still floors it.
    fraction = Window.of("1969-12-31T23:59:59.5Z", "2005-06-15T12:00:00.75Z")
    assert fraction.epoch() == (-1, int(utc(2005, 6, 15, 12).timestamp()))
    assert fraction.ts14() == ("19691231235959", "20050615120000")
    assert all(isinstance(side, int) for side in Window.of("1960", "2005").epoch())


def test_an_open_window() -> None:
    for blank in (None, "", "   "):
        window = Window.of(blank, blank)
        assert window == Window(None, None, None, None)
        assert window.is_open
        assert window.ts14() == (None, None) and window.epoch() == (None, None)
        assert window.to_dict() == {"from": None, "to": None}
        assert window.contains("2005-06-15") and not window.contains("garbage")


def test_bounds_are_normalised_to_text() -> None:
    assert Window.of(" 2005 ", "\t2006\n").raw_from == "2005"
    assert Window.of(" 2005 ", "\t2006\n").raw_to == "2006"
    assert Window.of(2005, 200506).raw_from == "2005"
    assert Window.of(2005, 200506).raw_to == "200506"
    moment = datetime(2005, 6, 15, 14, 30, tzinfo=UTC)
    assert Window.of(moment, None).raw_from == "2005-06-15T14:30:00Z"
    assert Window.of(None, date(2005, 6, 15)).raw_to == "2005-06-15"
    assert Window.of(None, date(2005, 6, 15)).end == utc(2005, 6, 15, 23, 59, 59)


def test_an_upper_bound_at_midnight_means_that_whole_day() -> None:
    window = Window.of(None, "2005-06-15T00:00:00Z")
    assert window.end == utc(2005, 6, 15, 23, 59, 59)
    assert window.to_dict()["to"] == "2005-06-15"
    assert window.contains("2005-06-15T18:00:00Z")
    assert in_window("2005-06-15T18:00:00Z", None, "2005-06-15T00:00:00Z")
    assert Window.of("2005-06-15T00:00:00Z", "2005-06-15T00:00:00Z").ts14() == (
        "20050615000000",
        "20050615235959",
    )


@pytest.mark.parametrize(
    ("date_from", "date_to", "require"),
    [
        ("2005-13", None, False),
        (None, "2005-02-30", False),
        ("yesterday", None, False),
        ("2005/06/15", None, False),
        (2005.0, None, False),
        (None, 1136073599, False),  # Unix seconds are not a date
        (True, None, False),
        (None, False, False),
        (["2005"], None, False),
        (None, b"2005", False),
        ("2006", "2005", False),
        ("2005-06-15T12:00:00Z", "2005-06-15T11:59:59Z", False),
        (None, None, True),
        ("", "  ", True),
    ],
)
def test_bad_windows_raise_value_error(date_from: Any, date_to: Any, require: bool) -> None:
    with pytest.raises(ValueError):
        Window.of(date_from, date_to, require=require)


def test_require_accepts_one_bound_and_same_instant_windows_are_fine() -> None:
    assert Window.of("2005", None, require=True).raw_from == "2005"
    assert Window.of(None, "2005", require=True).raw_to == "2005"
    same = Window.of("2005-06-15T12:00:00Z", "2005-06-15T12:00:00Z")
    assert same.start == same.end == utc(2005, 6, 15, 12)


def test_a_window_built_directly_must_agree_with_its_bounds() -> None:
    good = Window.of("2005", "2006")
    assert Window(good.raw_from, good.raw_to, good.start, good.end) == good
    with pytest.raises(ValueError):
        Window("2005", "2006", utc(2005, 1, 1), utc(2006, 1, 1))  # end is not 2006's end
    with pytest.raises(ValueError):
        Window("2005", None, None, None)
    with pytest.raises(ValueError):
        Window(None, None, utc(2005, 1, 1), None)
    with pytest.raises(ValueError):
        Window(" ", None, None, None)
    with pytest.raises(ValueError):
        Window(2005, None, utc(2005, 1, 1), None)  # type: ignore[arg-type]
    with pytest.raises(dataclasses.FrozenInstanceError):
        good.raw_from = "1999"  # type: ignore[misc]


WINDOWS = [
    (None, None),
    ("2005", "2005"),
    ("2005-06", "2005-08"),
    ("2005-06-15", "2005-06-15"),
    (None, "2005-06-15T00:00:00Z"),
    ("2005-06-15T12:00:00Z", None),
]
PAGE_DATES = [
    None,
    "",
    "garbage",
    "2005",
    "2005-06",
    "2005-06-15",
    "2005-06-15T23:59:59Z",
    "2005-06-16T00:00:00Z",
    "2004-12-31T23:59:59Z",
    "20050615120000",
    "2009-01-01T00:00:00Z",
    "2005-02-30",
]


@pytest.mark.parametrize(("date_from", "date_to"), WINDOWS)
def test_contains_and_label_read_the_window_as_util_and_dating_do(
    date_from: str | None, date_to: str | None
) -> None:
    window = Window.of(date_from, date_to)
    for value in PAGE_DATES:
        assert window.contains(value) == in_window(value, date_from, date_to), value
        for capture in PAGE_DATES:
            expected = period_label(value, capture, date_from, date_to)
            assert window.label(value, capture) == expected, (value, capture)


def test_label_gives_the_period_labels() -> None:
    window = Window.of("2005", "2005")
    assert window.label("2005-06-01", "2005-07-01T00:00:00Z") == "P1"
    assert window.label(None, None) == "U"
    assert window.label("not a date", "not a date either") == "U"
    assert window.label(None, "2009-01-01T00:00:00Z") != "P1"


# ------------------------------------------------------------- gate and ids


def test_gate_context() -> None:
    assert gate_context("shared") == "serve_shared"
    assert gate_context("local") == "serve_local"
    for bad in ("export", "Shared", "", None, 1):
        with pytest.raises(ValueError):
            gate_context(bad)  # type: ignore[arg-type]


def test_hit_key() -> None:
    hit = Hit(page=page("http://example.com/a", capture_ts="2005-06-15T00:00:00Z"), lane="local")
    assert hit_key(hit) == ("http://example.com/a", "2005-06-15T00:00:00Z")
    assert hit_key(Hit(page=page("http://example.com/b"), lane="hn")) == (
        "http://example.com/b",
        None,
    )


def _expected_hit_id(url: str, capture_ts: str | None) -> str:
    digest = hashlib.sha1((url_key(url) + "|" + (capture_ts or "")).encode("utf-8")).digest()
    return "h" + base64.b32encode(digest).decode("ascii")[:16].lower()


def test_hit_id_for_is_stable_across_lanes_and_spellings() -> None:
    capture = "2005-06-15T10:00:00Z"
    first = hit_id_for(page("http://www.example.com/a", capture_ts=capture, source="wayback"))
    again = hit_id_for(page("http://example.com/a", capture_ts=capture, source="arquivo"))
    assert first == again == _expected_hit_id("http://example.com/a", capture)
    assert HIT_ID.match(first)
    assert hit_id_for(page("http://example.com/a", capture_ts="2005-06-15T10:00:01Z")) != first
    assert hit_id_for(page("http://example.com/b", capture_ts=capture)) != first
    undated = hit_id_for(page("http://example.com/a"))
    assert HIT_ID.match(undated) and undated == _expected_hit_id("http://example.com/a", None)
    assert undated != first
    for bad in (None, "http://example.com/a", {"url": "http://example.com/a"}):
        with pytest.raises(ValueError):
            hit_id_for(bad)  # type: ignore[arg-type]


# ----------------------------------------------------------------- finish_hits


def _hits() -> list[Hit]:
    return [
        Hit(page=page("http://blog.example.com/2005/06/zebra.html", dateline="2005-06-01",
                      capture_ts="2005-07-01T00:00:00Z"), lane="local", score=3.0),
        Hit(page=page("http://excluded.example.org/page", dateline="2005-06-01",
                      capture_ts="2005-07-01T00:00:00Z"), lane="arquivo", score=2.5),
        Hit(page=page("http://bookmarked.example.net/", source="delicious"), lane="delicious",
            score=2.0, evidence_date="2005-03-01T00:00:00Z", evidence_basis="bookmark"),
        Hit(page=page("http://www.example.com/later", capture_ts="2009-01-01T00:00:00Z",
                      source="arquivo"), lane="arquivo", score=1.0),
        Hit(page=page("http://www.geocities.com/athens/1234/", capture_ts="2005-03-03T00:00:00Z"),
            lane="local", score=0.5),
    ]  # fmt: skip


def test_finish_hits_step_by_step_in_shared_mode(app: StubApp) -> None:
    window = Window.of("2005", "2005")
    hits = _hits()
    # Without an exclusion and in local mode, every hit is kept and finished.
    every = finish_hits(app, hits, window, "local")  # type: ignore[arg-type]
    assert [h.page.url for h in every] == [h.page.url for h in hits]

    app.exclusions.add("http://excluded.example.org/")
    finished = finish_hits(app, hits, window, "shared")  # type: ignore[arg-type]
    # 1. the excluded hit is dropped; 2. the Delicious hit is dropped in shared mode;
    # the order of the rest is kept.
    assert [h.page.url for h in finished] == [
        "http://blog.example.com/2005/06/zebra.html",
        "http://www.example.com/later",
        "http://www.geocities.com/athens/1234/",
    ]
    # 3. labels, voices and ids are filled.
    assert [h.label for h in finished] == [
        window.label(h.page.dateline, h.page.capture_ts) for h in finished
    ]
    assert finished[0].label == "P1" and finished[1].label != "P1"
    assert [h.voice for h in finished] == [
        "blog.example.com",
        "example.com",
        "geocities.com/athens/1234",
    ]
    assert [h.hit_id for h in finished] == [hit_id_for(h.page) for h in finished]
    assert all(HIT_ID.match(h.hit_id or "") for h in finished)
    # Everything else is the hit as the lane made it.
    for done in finished:
        original = next(h for h in hits if h.page.url == done.page.url)
        assert done.page == original.page and done.score == original.score
        assert done.lane == original.lane and done.extra == original.extra
    # The hits passed in are not changed.
    assert all(h.hit_id == "" and h.voice == "" and h.label == "U" for h in hits)


def test_finish_hits_in_local_mode_keeps_delicious_but_never_an_excluded_hit(
    app: StubApp,
) -> None:
    app.exclusions.add("http://excluded.example.org/")
    app.exclusions.add("http://bookmarked.example.net/", reason="operator")
    finished = finish_hits(app, _hits(), Window.of(None, None), "local")  # type: ignore[arg-type]
    assert [h.page.url for h in finished] == [
        "http://blog.example.com/2005/06/zebra.html",
        "http://www.example.com/later",
        "http://www.geocities.com/athens/1234/",
    ]
    app.exclusions.add("http://www.geocities.com/athens/1234/", "2005-03-01", "2005-03-31")
    finished = finish_hits(app, _hits(), Window.of(None, None), "local")  # type: ignore[arg-type]
    assert "http://www.geocities.com/athens/1234/" not in [h.page.url for h in finished]
    delicious = Hit(page=page("http://bookmarked.example.org/", source="delicious"),
                    lane="delicious")  # fmt: skip
    assert len(finish_hits(app, [delicious], Window.of(None, None), "local")) == 1  # type: ignore[arg-type]
    assert finish_hits(app, [delicious], Window.of(None, None), "shared") == []  # type: ignore[arg-type]


def test_finish_hits_drops_a_hit_whose_address_has_no_host(app: StubApp) -> None:
    hits = [Hit(page=page("not a url"), lane="local"), Hit(page=page("http://a.example.com/"),
                                                            lane="local")]  # fmt: skip
    finished = finish_hits(app, hits, Window.of(None, None), "local")  # type: ignore[arg-type]
    assert [h.page.url for h in finished] == ["http://a.example.com/"]


def test_finish_hits_gives_an_empty_voice_when_voice_key_refuses(
    app: StubApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(url: str) -> str:
        raise ValueError("no voice")

    monkeypatch.setattr(lanes, "voice_key", refuse)
    hit = Hit(page=page("http://a.example.com/"), lane="local")
    (finished,) = finish_hits(app, [hit], Window.of(None, None), "local")  # type: ignore[arg-type]
    assert finished.voice == "" and HIT_ID.match(finished.hit_id or "")


def test_finish_hits_is_idempotent_and_takes_any_iterable(app: StubApp) -> None:
    window = Window.of("2005-06", "2005-12")
    once = finish_hits(app, iter(_hits()), window, "shared")  # type: ignore[arg-type]
    twice = finish_hits(app, once, window, "shared")  # type: ignore[arg-type]
    assert twice == once
    relabelled = finish_hits(app, once, Window.of("2009", "2009"), "shared")  # type: ignore[arg-type]
    assert [h.label for h in relabelled] != [h.label for h in once]
    assert finish_hits(app, [], window, "shared") == []  # type: ignore[arg-type]


def test_finish_hits_refuses_bad_arguments(app: StubApp) -> None:
    hit = Hit(page=page("http://a.example.com/"), lane="local")
    window = Window.of(None, None)
    for bad_mode in ("public", None, ""):
        with pytest.raises(ValueError):
            finish_hits(app, [hit], window, bad_mode)  # type: ignore[arg-type]
    for bad_window in (None, ("2005", "2005"), {"from": "2005"}):
        with pytest.raises(ValueError):
            finish_hits(app, [hit], bad_window, "local")  # type: ignore[arg-type]
    for bad_hits in (hit, "http://a.example.com/", [hit, {"url": "http://b.example.com/"}],
                     {"url": "http://a.example.com/"}, None):  # fmt: skip
        with pytest.raises(ValueError):
            finish_hits(app, bad_hits, window, "local")  # type: ignore[arg-type]


def test_finish_hits_never_touches_the_network(cfg: Config, clock: FakeClock) -> None:
    server = FakeServer(clock)
    with App(cfg, httpx.MockTransport(server), clock=clock, sleep=clock.sleep,
             wall_clock=clock) as real:  # fmt: skip
        finished = finish_hits(real, _hits(), Window.of("2005", "2005"), "shared")
        assert len(finished) == 4
    assert server.calls == 0


# ----------------------------------------------------------------- LaneResult


def test_lane_result_defaults_and_copies() -> None:
    hit = Hit(page=page("http://a.example.com/"), lane="local")
    result = LaneResult((hit,), "searched", window=["2005-01-01", None], ms=3,  # type: ignore[arg-type]
                        notes=[["terms", "not read"]])  # type: ignore[list-item]  # fmt: skip
    assert result.hits == [hit] and isinstance(result.hits, list)
    assert result.window == ("2005-01-01", None)
    assert result.ms == 3.0 and isinstance(result.ms, float)
    assert result.notes == [("terms", "not read")]
    assert result.reason == "" and result.retry_after_s is None
    empty = LaneResult([], "searched")
    assert empty.window is None and empty.notes == [] and empty.ms == 0.0
    for status in LANE_STATUSES:
        assert LaneResult([], status, "why").status == status
    assert LaneResult([], "rate_limited", retry_after_s=30).retry_after_s == 30.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"status": "done"},
        {"status": None},
        {"status": "skipped_offline", "hits": "one"},
        {"hits": [{"url": "http://a.example.com/"}]},
        {"hits": None},
        {"hits": "abc"},
        {"ms": -0.1},
        {"ms": math.nan},
        {"ms": math.inf},
        {"ms": True},
        {"ms": "3"},
        {"reason": None},
        {"window": ("2005-01-01",)},
        {"window": ("2005-01-01", None, None)},
        {"window": "2005-01-01"},
        {"window": (2005, None)},
        {"window": {"from": None, "to": None}},
        {"notes": [("terms",)]},
        {"notes": [("terms", 5)]},
        {"notes": "terms"},
        {"notes": None},
        {"retry_after_s": -1},
        {"retry_after_s": math.nan},
        {"retry_after_s": False},
        {"retry_after_s": "30"},
    ],
)
def test_lane_result_validation(kwargs: dict[str, Any]) -> None:
    hit = Hit(page=page("http://a.example.com/"), lane="local")
    values: dict[str, Any] = {"hits": [], "status": "searched"}
    values.update(kwargs)
    if values.get("hits") == "one":
        values["hits"] = [hit]
    with pytest.raises(ValueError):
        LaneResult(**values)


def test_hits_come_only_with_searched() -> None:
    hit = Hit(page=page("http://a.example.com/"), lane="local")
    for status in LANE_STATUSES:
        if status == "searched":
            assert LaneResult([hit], status).hits == [hit]
        else:
            with pytest.raises(ValueError):
                LaneResult([hit], status)


def test_lane_plan_validation() -> None:
    lane = object()
    assert LanePlan("local", lane, "ready", "").lane is lane  # type: ignore[arg-type]
    assert LanePlan("hn", None, "not_enabled", REASON_LICENCE).reason == REASON_LICENCE
    for bad in (
        ("local", None, "ready", ""),
        ("local", lane, "not_enabled", "why"),
        ("local", None, "searched", ""),
        ("", None, "not_enabled", "why"),
        ("local", None, "not_ingested", None),
    ):
        with pytest.raises(ValueError):
            LanePlan(*bad)  # type: ignore[arg-type]


def test_the_constants() -> None:
    assert LANE_TIMEOUT_S == 15.0
    assert REASON_DISABLED == "turned off in the configuration"
    assert REASON_NOT_INGESTED == "no data ingested yet"
    assert REASON_LICENCE == "not served in shared mode (licence)"
    assert LANE_CLASSES == {
        "local": "pastsearch.lanes.local:LocalLane",
        "delicious": "pastsearch.lanes.delicious:DeliciousLane",
        "arquivo": "pastsearch.lanes.arquivo:ArquivoLane",
        "hn": "pastsearch.lanes.hn:HNLane",
    }


def test_check_search_args() -> None:
    text, window, limit = check_search_args("  zebra crossing ", "2005", None, 10)
    assert text == "zebra crossing" and window == Window.of("2005", None) and limit == 10
    assert check_search_args("x" * 500, None, None, 500)[2] == 500
    for query in ("", "   ", "x" * 501, None, 5, b"zebra"):
        with pytest.raises(ValueError):
            check_search_args(query, None, None, 10)
    for limit_ in (0, 501, -1, 1.0, True, "10", None):
        with pytest.raises(ValueError):
            check_search_args("zebra", None, None, limit_)
    with pytest.raises(ValueError):
        check_search_args("zebra", "2006", "2005", 10)


# ---------------------------------------------------------------------- build

BUILT: list[tuple[str, object]] = []


class _StandIn:
    """A lane with the exact signatures of the Lane protocol; no network."""

    name = ""
    source_id = ""
    remote = True
    answer: tuple[bool, str] = (True, "")

    def __init__(self, app: object) -> None:
        self.app = app
        BUILT.append((self.name, app))

    def available(self, app: object) -> tuple[bool, str]:
        assert app is self.app
        return self.answer

    def search(self, query: str, date_from: object, date_to: object, limit: int) -> LaneResult:
        return LaneResult([], "searched")


class StandInLocal(_StandIn):
    name = source_id = "local"
    remote = False


class StandInDelicious(_StandIn):
    name = source_id = "delicious"
    remote = False
    answer = (False, REASON_NOT_INGESTED)


class StandInArquivo(_StandIn):
    name = source_id = "arquivo"
    answer = (False, REASON_DISABLED)


class StandInHN(_StandIn):
    name = source_id = "hn"
    answer = (False, "no network allowed here")


@pytest.fixture
def stand_ins(monkeypatch: pytest.MonkeyPatch) -> Mapping[str, str]:
    BUILT.clear()
    registry = {
        "local": f"{__name__}:StandInLocal",
        "delicious": f"{__name__}:StandInDelicious",
        "arquivo": f"{__name__}:StandInArquivo",
        "hn": f"{__name__}:StandInHN",
    }
    for name, spec in registry.items():
        monkeypatch.setitem(LANE_CLASSES, name, spec)
    return registry


def _plans(plans: list[LanePlan]) -> list[tuple[str, str, str]]:
    return [(plan.name, plan.status, plan.reason) for plan in plans]


def test_build_plans_every_lane_in_order(app: StubApp, stand_ins: Mapping[str, str]) -> None:
    shared = build(app, "shared")  # type: ignore[arg-type]
    assert _plans(shared) == [
        ("local", "ready", ""),
        ("delicious", "not_enabled", REASON_LICENCE),  # licence first, before availability
        ("arquivo", "not_enabled", REASON_DISABLED),
        ("hn", "not_enabled", REASON_LICENCE),
    ]
    assert isinstance(shared[0].lane, StandInLocal) and shared[0].lane.app is app
    assert all(plan.lane is None for plan in shared[1:])
    assert [name for name, _ in BUILT] == ["local", "delicious", "arquivo", "hn"]
    assert all(built is app for _, built in BUILT)

    local = build(app, "local")  # type: ignore[arg-type]
    assert _plans(local) == [
        ("local", "ready", ""),
        ("delicious", "not_ingested", REASON_NOT_INGESTED),
        ("arquivo", "not_enabled", REASON_DISABLED),
        ("hn", "not_enabled", "no network allowed here"),
    ]


def test_build_with_names(
    app: StubApp, stand_ins: Mapping[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(StandInHN, "answer", (True, ""))
    plans = build(app, "local", ["hn", "local", "hn"])  # type: ignore[arg-type]
    assert _plans(plans) == [("hn", "ready", ""), ("local", "ready", "")]
    assert isinstance(plans[0].lane, StandInHN)
    assert build(app, "local", []) == []  # type: ignore[arg-type]
    assert _plans(build(app, "shared", ("hn",))) == [("hn", "not_enabled", REASON_LICENCE)]  # type: ignore[arg-type]


def test_build_refuses_bad_arguments_before_building_anything(
    app: StubApp, stand_ins: Mapping[str, str]
) -> None:
    for mode in ("public", None, "Local"):
        with pytest.raises(ValueError):
            build(app, mode)  # type: ignore[arg-type]
    for names in (["local", "wayback"], ["local", None], "local", 5):
        with pytest.raises(ValueError):
            build(app, "local", names)  # type: ignore[arg-type]
    assert BUILT == []


def test_an_import_error_of_a_registered_lane_propagates(
    app: StubApp, stand_ins: Mapping[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(LANE_CLASSES, "arquivo", "pastsearch.lanes.no_such_lane:ArquivoLane")
    with pytest.raises(ImportError):
        build(app, "local")  # type: ignore[arg-type]
    with pytest.raises(ImportError):
        build(app, "local", ["arquivo"])  # type: ignore[arg-type]
    assert _plans(build(app, "local", ["local"])) == [("local", "ready", "")]  # type: ignore[arg-type]
    monkeypatch.setitem(LANE_CLASSES, "arquivo", f"{__name__}:NoSuchClass")
    with pytest.raises(ImportError, match="NoSuchClass"):
        build(app, "local", ["arquivo"])  # type: ignore[arg-type]


def test_build_with_the_real_registry_and_the_local_lane(cfg: Config, clock: FakeClock) -> None:
    from pastsearch.lanes.local import LocalLane

    server = FakeServer(clock)
    with App(cfg, httpx.MockTransport(server), clock=clock, sleep=clock.sleep,
             wall_clock=clock) as real:  # fmt: skip
        for mode in ("shared", "local"):
            (plan,) = build(real, mode, ["local"])
            assert (plan.name, plan.status, plan.reason) == ("local", "ready", "")
            assert isinstance(plan.lane, LocalLane)
            assert plan.lane.search("zebra", None, None, 5).status == "searched"
    assert server.calls == 0


# ------------------------------------------------------- result_from_exception

SECRET_URL = "http://private.example.com/secret?q=my+private+question"


class StandInBudgetExhausted(PastsearchError):
    error_kind = "budget_exhausted"

    def __init__(self, message: str, *, retry_after_s: float) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class StandInServerRateLimit(PastsearchError):
    error_kind = "rate_limited"

    def __init__(self, message: str, *, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class StandInCap(PastsearchError):
    error_kind = "cap_exceeded"


class StandInOffline(PastsearchError):
    error_kind = "offline"


class StandInTimeout(PastsearchError):
    error_kind = "timeout"


class StandInUpstream(PastsearchError):
    error_kind = "upstream_rate_limited"

    def __init__(self, message: str, *, retry_after_s: float, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s
        self.retry_after = retry_after


class StandInNotFound(PastsearchError):
    error_kind = "not_found"


@pytest.mark.parametrize(
    ("exc", "status", "reason", "retry"),
    [
        (StandInOffline(SECRET_URL), "skipped_offline", "offline", None),
        (StandInCap(SECRET_URL), "skipped_cap", "per-answer request cap reached", None),
        (StandInBudgetExhausted(SECRET_URL, retry_after_s=3600), "skipped_budget",
         "daily request limit reached", 3600.0),
        (StandInUpstream(SECRET_URL, retry_after_s=60, retry_after=900), "upstream_cooldown",
         "rate limited by the remote", 60.0),
        (StandInServerRateLimit(SECRET_URL, retry_after=12.5), "rate_limited",
         "rate limited by the remote", 12.5),
        (StandInTimeout(SECRET_URL), "timeout", "timed out", None),
        (StandInNotFound(SECRET_URL), "error", "the remote answer could not be used", None),
        (Offline(SECRET_URL), "skipped_offline", "offline", None),
        (RateLimited(SECRET_URL, retry_after=900, host="private.example.com"),
         "upstream_cooldown", "rate limited by the remote", 900.0),
        (NetError(SECRET_URL, url=SECRET_URL, timed_out=True), "timeout", "timed out", None),
        (NetError(SECRET_URL, url=SECRET_URL), "error", "the remote answer could not be used",
         None),
        (PastsearchError(SECRET_URL), "error", "the remote answer could not be used", None),
        (ValueError(SECRET_URL), "error", "the remote answer could not be used", None),
        (RuntimeError(SECRET_URL), "error", "the remote answer could not be used", None),
    ],
)  # fmt: skip
def test_result_from_exception(
    exc: BaseException, status: str, reason: str, retry: float | None
) -> None:
    result = result_from_exception(exc)
    assert (result.hits, result.status, result.reason) == ([], status, reason)
    assert result.retry_after_s == retry
    assert result.ms == 0.0 and result.window is None and result.notes == []
    for leak in ("private", "example.com", "secret", "question"):
        assert leak not in result.reason


def test_result_from_exception_keeps_ms_and_ignores_unusable_waits() -> None:
    assert result_from_exception(StandInOffline("x"), ms=12.5).ms == 12.5
    for wait in (math.nan, -1.0, math.inf, True, "60", None):
        exc = StandInServerRateLimit("x", retry_after=0)
        exc.retry_after = wait  # type: ignore[assignment]
        assert result_from_exception(exc).retry_after_s is None
    zero = StandInServerRateLimit("x", retry_after=0)
    assert result_from_exception(zero).retry_after_s == 0.0
    # retry_after_s is preferred; an unusable one falls back to retry_after.
    both = StandInUpstream("x", retry_after_s=math.nan, retry_after=30)
    assert result_from_exception(both).retry_after_s == 30.0
    with pytest.raises(ValueError):
        result_from_exception(StandInOffline("x"), ms=-1)
    with pytest.raises(ValueError):
        result_from_exception("offline")  # type: ignore[arg-type]


def test_result_from_exception_maps_the_real_budget_error_when_net_has_it() -> None:
    from pastsearch import net

    budget_cls = getattr(net, "BudgetExhausted", None)
    if budget_cls is None:  # Phase 1: net-core adds it in the same phase
        pytest.skip("net.BudgetExhausted does not exist yet")
    exc = budget_cls(SECRET_URL, name="arquivo", retry_after_s=120)
    result = result_from_exception(exc)
    assert (result.status, result.reason, result.retry_after_s) == (
        "skipped_budget",
        "daily request limit reached",
        120.0,
    )
