"""Timelines (pastsearch/timeline.py): buckets per year or month, split by period label."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from pastsearch.app import App
from pastsearch.config import Config
from pastsearch.dating import PERIOD_ORDER
from pastsearch.lanes import Window, finish_hits
from pastsearch.models import Hit, Page
from pastsearch.timeline import GRAINS, MAX_BUCKETS, Bucket, timeline
from pastsearch.util import sha1_b32
from tests.helpers import FakeClock


class NoNetwork:
    """A transport that fails the test on any request at all."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        raise AssertionError(f"the timeline sent a request to {request.url.host}")


@pytest.fixture
def transport() -> NoNetwork:
    return NoNetwork()


@pytest.fixture
def app(cfg: Config, clock: FakeClock, transport: NoNetwork) -> Iterator[App]:
    with App(cfg, httpx.MockTransport(transport), clock=clock, sleep=clock.sleep,
             wall_clock=clock) as made:  # fmt: skip
        yield made
    assert transport.requests == []


def hit(url: str, *, capture: str | None = None, dateline: str | None = None,
        evidence: str | None = None, lane: str = "local", label: str = "U") -> Hit:  # fmt: skip
    source = {"local": "wayback", "delicious": "delicious", "hn": "hn"}[lane]
    basis = {"delicious": "bookmark", "hn": "post"}.get(lane) if evidence else None
    page = Page(url=url, host="", source=source, capture_ts=capture, dateline=dateline)
    return Hit(page=page, lane=lane, evidence_date=evidence, evidence_basis=basis,
               evidence_count=1 if evidence else 0, label=label)  # fmt: skip


def labelled(hits: list[Hit], window: Window) -> list[Hit]:
    """Label hits as finish_hits would (the timeline counts the label as given)."""
    from dataclasses import replace

    return [replace(h, label=window.label(h.page.dateline, h.page.capture_ts)) for h in hits]


def as_table(buckets: list[Bucket]) -> dict[str, dict[str, int]]:
    return {b.start: {k: v for k, v in b.counts.items() if v} for b in buckets}


def test_counts_per_year_and_label_with_empty_years() -> None:
    window = Window.of("2003", "2007")
    hits = labelled(
        [
            hit("http://a.example.com/", dateline="2004-02-01", capture="2004-03-01T00:00:00Z"),
            hit("http://b.example.com/", capture="2004-07-01T00:00:00Z"),
            hit("http://c.example.org/", dateline="2002-01-01", capture="2006-01-01T00:00:00Z"),
            hit("http://d.example.org/", dateline="2006-05-05", capture="2006-06-01T00:00:00Z"),
            hit("http://e.example.net/", dateline="2007-01-01", capture="2012-01-01T00:00:00Z"),
        ],
        window,
    )
    buckets = timeline(hits, "2003", "2007")
    assert [b.start for b in buckets] == ["2003", "2004", "2005", "2006", "2007"]
    assert as_table(buckets) == {
        "2003": {},
        "2004": {"P1": 1, "P2": 1},
        "2005": {},
        "2006": {"E": 1, "P1": 1},
        "2007": {"P3": 1},  # placed by its dateline; its copy is later
    }
    assert [b.total for b in buckets] == [0, 2, 0, 2, 1]
    for bucket in buckets:
        assert list(bucket.counts) == list(PERIOD_ORDER)


def test_a_hit_is_placed_by_its_first_date_inside_the_window() -> None:
    # The window is 2005 to 2006. The dateline is before the window, the capture inside: placed by the capture.
    by_capture = hit("http://a.example.com/", dateline="2003-01-01",
                     capture="2006-02-01T00:00:00Z", label="E")  # fmt: skip
    # Dateline inside, capture after: placed by the dateline.
    by_dateline = hit("http://b.example.com/", dateline="2005-03-01",
                      capture="2009-01-01T00:00:00Z", label="P3")  # fmt: skip
    buckets = timeline([by_capture, by_dateline], "2005", "2006")
    assert as_table(buckets) == {"2005": {"P3": 1}, "2006": {"E": 1}}
    # Two dates inside, in different years: the first in the order wins.
    dateline_first = hit("http://c.example.com/", dateline="2005-11-01",
                         capture="2006-02-01T00:00:00Z", label="P1")  # fmt: skip
    capture_first = hit("http://d.example.com/", capture="2005-04-01T00:00:00Z",
                        evidence="2006-05-01T00:00:00Z", lane="hn", label="P2")  # fmt: skip
    assert as_table(timeline([dateline_first], "2005", "2006")) == {"2005": {"P1": 1}, "2006": {}}
    assert as_table(timeline([capture_first], "2005", "2006")) == {"2005": {"P2": 1}, "2006": {}}


def test_a_bookmark_places_a_hit_without_changing_its_label() -> None:
    bookmark = hit("http://z.example.com/", lane="delicious", evidence="2005-04-01T00:00:00Z")
    [finished] = labelled([bookmark], Window.of("2005", "2005"))
    assert finished.label == "U"
    assert as_table(timeline([finished], "2005", "2005")) == {"2005": {"U": 1}}


def test_a_hit_with_no_date_in_the_window_is_not_counted() -> None:
    hits = [
        hit("http://a.example.com/", capture="2009-01-01T00:00:00Z", label="L"),
        hit("http://b.example.com/", lane="hn", evidence="2001-01-01T00:00:00Z"),
        hit("http://c.example.com/"),
        hit("http://d.example.com/", capture="2005-01-01T00:00:00Z", label="P2"),
    ]
    buckets = timeline(hits, "2005", "2005")
    assert sum(b.total for b in buckets) == 1
    assert as_table(buckets) == {"2005": {"P2": 1}}


def test_the_month_grain() -> None:
    hits = [
        hit("http://a.example.com/", capture="2005-01-31T23:59:59Z", label="P2"),
        hit("http://b.example.com/", capture="2005-03-01T00:00:00Z", label="P2"),
        hit("http://c.example.com/", dateline="2005-03-15", capture="2005-03-16T00:00:00Z",
            label="P1"),
    ]  # fmt: skip
    buckets = timeline(hits, "2004-12", "2005-04", grain="month")
    assert [b.start for b in buckets] == ["2004-12", "2005-01", "2005-02", "2005-03", "2005-04"]
    assert as_table(buckets) == {
        "2004-12": {}, "2005-01": {"P2": 1}, "2005-02": {}, "2005-03": {"P1": 1, "P2": 1},
        "2005-04": {},
    }  # fmt: skip


def test_an_open_side_takes_the_placed_dates() -> None:
    hits = [
        hit("http://a.example.com/", capture="2003-05-01T00:00:00Z", label="P2"),
        hit("http://b.example.com/", capture="2005-05-01T00:00:00Z", label="P2"),
    ]
    assert [b.start for b in timeline(hits, None, "2006")] == ["2003", "2004", "2005", "2006"]
    assert [b.start for b in timeline(hits, "2004", None)] == ["2004", "2005"]
    assert [b.start for b in timeline(hits, None, None)] == ["2003", "2004", "2005"]
    assert timeline([], None, "2006") == []
    assert timeline([], None, None) == []
    # Both sides bounded: every bucket, even with nothing placed.
    assert [b.total for b in timeline([], "2004", "2005")] == [0, 0]


def test_the_bucket_limit() -> None:
    assert len(timeline([], "1500", "2099")) == MAX_BUCKETS
    with pytest.raises(ValueError, match="buckets"):
        timeline([], "1500", "2100")
    assert len(timeline([], "1980-01", "2029-12", grain="month")) == MAX_BUCKETS
    with pytest.raises(ValueError):
        timeline([], "1980-01", "2030-01", grain="month")
    wide = [hit("http://a.example.com/", capture="1200-01-01T00:00:00Z"),
            hit("http://b.example.com/", capture="2005-01-01T00:00:00Z")]  # fmt: skip
    with pytest.raises(ValueError):
        timeline(wide, None, None)


@pytest.mark.parametrize(
    ("args", "kwargs"),
    [
        (([], "2005", "2005"), {"grain": "week"}),
        (([], "2005", "2005"), {"grain": None}),
        (([], "2005", "2005"), {"mode": "public"}),
        (([], "2005", "2005"), {"limit": 0}),
        (([], "2005", "2005"), {"limit": 501}),
        (([], "2005", "2005"), {"limit": True}),
        (([], "2006", "2005"), {}),
        (([], "2005-13", None), {}),
        (("zebra", "2005", "2005"), {}),  # a query string needs the app
        ((["not a hit"], "2005", "2005"), {}),
        ((b"zebra", "2005", "2005"), {}),
        (({"a": 1}, "2005", "2005"), {}),
    ],
)
def test_bad_arguments_raise_value_error(args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        timeline(*args, **kwargs)


def test_bucket_to_dict_and_checks() -> None:
    counts = dict.fromkeys(PERIOD_ORDER, 0) | {"P1": 2, "L": 1}
    bucket = Bucket("2005", counts, 3)
    assert bucket.to_dict() == {"start": "2005", "total": 3, "counts": counts}
    assert list(bucket.to_dict()) == ["start", "total", "counts"]
    assert list(bucket.to_dict()["counts"]) == list(PERIOD_ORDER)
    counts["P1"] = 99  # the bucket keeps its own copy
    assert bucket.counts["P1"] == 2
    assert Bucket("2005-07", dict.fromkeys(PERIOD_ORDER, 0), 0).start == "2005-07"
    good = dict.fromkeys(PERIOD_ORDER, 0)
    for bad in (
        lambda: Bucket("05", good, 0),
        lambda: Bucket("2005-13", good, 0),
        lambda: Bucket("2005", {"P1": 0}, 0),
        lambda: Bucket("2005", good | {"P1": -1}, -1),
        lambda: Bucket("2005", good | {"P1": True}, 1),
        lambda: Bucket("2005", good, 1),
    ):
        with pytest.raises(ValueError):
            bad()
    assert GRAINS == ("year", "month")


# ------------------------------------------------------- a query string


def add(app: App, url: str, text: str, *, capture_ts: str, dateline: str | None = None) -> int:
    raw = f"<html><body>{text}</body></html>".encode()
    page = Page(url=url, host="", source="wayback", capture_ts=capture_ts, dateline=dateline,
                digest=sha1_b32(raw))  # fmt: skip
    page_id, created = app.store.add_page(page, text, raw=raw)
    assert created
    return page_id


def test_a_query_string_reads_the_local_store_only(app: App, transport: NoNetwork) -> None:
    add(app, "http://zebra.example.com/a", "Zebra crossings painted.", capture_ts="2005-03-01T00:00:00Z",
        dateline="2005-02-01")  # fmt: skip
    add(
        app,
        "http://zebra.example.org/b",
        "A zebra crossing again.",
        capture_ts="2006-07-01T00:00:00Z",
    )
    add(app, "http://horse.example.net/", "Horses only.", capture_ts="2005-03-01T00:00:00Z")

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the timeline built a remote lane")

    app.lanes = refuse  # type: ignore[attr-defined]
    buckets = timeline("zebra", "2005", "2006", app=app)
    assert as_table(buckets) == {"2005": {"P1": 1}, "2006": {"P2": 1}}
    assert transport.requests == []
    # The same through finish_hits by hand gives the same counts.
    from pastsearch.lanes.local import LocalLane

    window = Window.of("2005", "2006")
    finished = finish_hits(app, LocalLane(app).search("zebra", "2005", "2006", 500).hits,
                           window, "shared")  # fmt: skip
    assert timeline(finished, "2005", "2006") == buckets


def test_a_query_string_drops_excluded_rows(app: App) -> None:
    add(app, "http://zebra.example.com/a", "Zebra crossings.", capture_ts="2005-03-01T00:00:00Z")
    add(app, "http://private.example.org/z", "Zebra notes.", capture_ts="2005-04-01T00:00:00Z")
    assert sum(b.total for b in timeline("zebra", "2005", "2005", app=app)) == 2
    app.exclusions.add("http://private.example.org/z")
    assert sum(b.total for b in timeline("zebra", "2005", "2005", app=app, mode="local")) == 1


def test_a_query_string_with_an_open_window_and_no_match_is_empty(app: App) -> None:
    assert timeline("unicorn", None, None, app=app) == []
    with pytest.raises(ValueError):
        timeline("   ", "2005", "2005", app=app)
