"""coverage.py: the per-request coverage record, the timed lane helper and the rendered statement.

The clock is a FakeClock that only the tests move, so timings are exact and
nothing sleeps. Nothing here touches the network or the disk.
"""

from __future__ import annotations

import itertools
import json
import math
import re
import threading
from datetime import UTC, date, datetime
from typing import Any

import pytest

from pastsearch.coverage import (
    ABSENCE_SENTENCE,
    EVIDENCE_THIN,
    LANE_STATUSES,
    SKIP_STATUSES,
    Coverage,
    LaneEntry,
    render_coverage,
)
from pastsearch.net import (
    ArchiveBusy,
    CapExceeded,
    NetError,
    Offline,
    PastsearchError,
    RateLimited,
)
from tests.helpers import FakeClock

FORBIDDEN = re.compile(r"did not exist|never existed", re.IGNORECASE)

# How each status reads in the statement (the reason follows a colon).
STATUS_PHRASE = {
    "skipped_offline": "offline",
    "skipped_budget": "daily budget spent",
    "skipped_cap": "request cap reached",
    "not_enabled": "not enabled",
    "not_ingested": "not ingested yet",
    "timeout": "timed out",
    "error": "failed",
    "upstream_cooldown": "cooling down",
    "rate_limited": "rate limited",
}

LANE_KEYS = ["status", "reason", "hits", "ms", "window", "retry_after_s"]
TOP_KEYS = ["lanes", "hits", "window", "remote", "exclusions", "evidence_thin", "notes", "calls"]


@pytest.fixture
def cov(clock: FakeClock) -> Coverage:
    return Coverage(clock=clock)


def lane_dict(cov: Coverage, name: str) -> dict[str, Any]:
    return cov.to_dict()["lanes"][name]


# ------------------------------------------------------------------ vocabulary


def test_lane_statuses_are_the_shared_vocabulary() -> None:
    assert LANE_STATUSES == (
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
    assert SKIP_STATUSES == LANE_STATUSES[1:]
    assert set(STATUS_PHRASE) == set(SKIP_STATUSES)


def test_the_absence_sentence_is_fixed() -> None:
    assert ABSENCE_SENTENCE == (
        "No evidence was found in the sources searched. That is not evidence that none existed."
    )


def test_coverage_needs_a_callable_clock() -> None:
    with pytest.raises(ValueError):
        Coverage(clock=5.0)  # type: ignore[arg-type]


# ----------------------------------------------------------------------- lanes


def test_lane_returns_the_same_entry_for_the_same_name(cov: Coverage) -> None:
    entry = cov.lane("wayback")
    assert isinstance(entry, LaneEntry)
    assert cov.lane("wayback") is entry
    assert cov.lane("arquivo") is not entry
    assert entry.name == "wayback"


@pytest.mark.parametrize(
    "name", ["", " ", "Way Back", "WAYBACK", "a/b", "wayback\n", "x" * 65, None, 5]
)
def test_lane_names_are_checked(cov: Coverage, name: object) -> None:
    with pytest.raises(ValueError):
        cov.lane(name)  # type: ignore[arg-type]


def test_searched_records_hits_time_and_window(cov: Coverage) -> None:
    cov.lane("arquivo").searched(3, ms=120.4, window=("1999", "2005-12-31"))
    lane = lane_dict(cov, "arquivo")
    assert lane == {
        "status": "searched",
        "reason": "",
        "hits": 3,
        "ms": 120,
        "window": {"from": "1999", "to": "2005-12-31"},
        "retry_after_s": None,
    }
    assert list(lane) == LANE_KEYS
    entry = cov.lane("arquivo")
    assert (entry.status, entry.hits, entry.ms) == ("searched", 3, 120)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"hits": -1},
        {"hits": True},
        {"hits": 1.5},
        {"hits": "3"},
        {"hits": None},
        {"hits": 1, "ms": -1},
        {"hits": 1, "ms": math.nan},
        {"hits": 1, "ms": "5"},
        {"hits": 1, "window": ("1999",)},
        {"hits": 1, "window": "1999"},
        {"hits": 1, "window": ("soon", None)},
        {"hits": 1, "window": ("2005", "1999")},
        {"hits": 1, "window": (1.5, None)},
    ],
)
def test_searched_refuses_bad_values(cov: Coverage, kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        cov.lane("local").searched(**kwargs)


@pytest.mark.parametrize("status", SKIP_STATUSES)
def test_skipped_takes_every_status_but_searched(cov: Coverage, status: str) -> None:
    cov.lane("hn").skipped(status, "reason given by code")
    lane = lane_dict(cov, "hn")
    assert (lane["status"], lane["reason"], lane["hits"]) == (status, "reason given by code", None)


@pytest.mark.parametrize("status", ["searched", "offline", "skipped", "", None, "TIMEOUT"])
def test_skipped_refuses_searched_and_unknown_statuses(cov: Coverage, status: object) -> None:
    with pytest.raises(ValueError):
        cov.lane("hn").skipped(status)  # type: ignore[arg-type]


def test_skipped_reason_is_one_bounded_line(cov: Coverage) -> None:
    cov.lane("hn").skipped("not_enabled", "licence:\nresearch only")
    assert lane_dict(cov, "hn")["reason"] == "licence: research only"
    with pytest.raises(ValueError):
        cov.lane("hn").skipped("not_enabled", "x" * 301)
    with pytest.raises(ValueError):
        cov.lane("hn").skipped("not_enabled", 5)  # type: ignore[arg-type]


def test_skipped_keeps_a_retry_after_in_whole_seconds(cov: Coverage) -> None:
    cov.lane("wayback").skipped("upstream_cooldown", retry_after_s=41.2)
    assert lane_dict(cov, "wayback")["retry_after_s"] == 42
    with pytest.raises(ValueError):
        cov.lane("wayback").skipped("upstream_cooldown", retry_after_s=-1)


NON_EXISTENCE = [
    "the page did not exist",
    "it never existed",
    "this site doesn't exist",
    "the blog didn\u2019t exist yet",
    "does not exist any more",
    "has never existed",
    "did not even exist",
    "a non-existent page",
    "nonexistent host",
    "the forum no longer exists",
    "DID NOT EXIST",
]


@pytest.mark.parametrize("text", NON_EXISTENCE)
def test_text_that_states_non_existence_is_refused_everywhere(cov: Coverage, text: str) -> None:
    with pytest.raises(ValueError):
        cov.lane("local").skipped("error", text)
    with pytest.raises(ValueError):
        cov.note("population", text)
    with pytest.raises(ValueError):
        cov.remote(1, [text])
    with pytest.raises(ValueError):
        cov.exclusions(1, text)
    with pytest.raises(ValueError), cov.timed("arquivo") as timer:
        timer.skip("not_ingested", text)
    by_hand = {"lanes": {"local": {"status": "error", "reason": text}}}
    with pytest.raises(ValueError):
        render_coverage(by_hand)
    with pytest.raises(ValueError):
        render_coverage({"lanes": {}, "notes": [{"kind": "population", "text": text}]})


@pytest.mark.parametrize(
    "text",
    [
        "Delicious bookmarks held here only",
        "not found in the lanes searched",
        "a hit shows only that a page was online by then",
        "there was a cap of 6 archive requests",
    ],
)
def test_neutral_text_about_existence_is_accepted(cov: Coverage, text: str) -> None:
    # Coverage text never needs the word "exist" (Fable review truth-08): any
    # word holding it is refused, so neutral text says what was or was not found.
    cov.note("population", text)
    assert {"kind": "population", "text": text} in cov.to_dict()["notes"]


def test_marks_on_one_lane_add_up_and_a_skip_is_never_hidden(cov: Coverage) -> None:
    lane = cov.lane("commoncrawl")
    lane.searched(2, ms=10)
    lane.searched(3, ms=5)
    assert (lane_dict(cov, "commoncrawl")["hits"], lane_dict(cov, "commoncrawl")["ms"]) == (5, 15)
    lane.skipped("timeout", "no answer within the time limit", ms=7)
    after_skip = lane_dict(cov, "commoncrawl")
    assert (after_skip["status"], after_skip["hits"], after_skip["ms"]) == ("timeout", 5, 22)
    lane.searched(1)
    later = lane_dict(cov, "commoncrawl")
    assert (later["status"], later["hits"]) == ("timeout", 6)  # still only partly searched
    lane.skipped("skipped_cap", "at most 6 archive requests per answer")
    assert lane_dict(cov, "commoncrawl")["status"] == "skipped_cap"  # the latest skip wins


def test_a_lane_with_no_outcome_is_reported_as_an_error(cov: Coverage) -> None:
    cov.lane("hn")
    assert lane_dict(cov, "hn") == {
        "status": "error",
        "reason": "no outcome was recorded",
        "hits": None,
        "ms": None,
        "window": None,
        "retry_after_s": None,
    }


def test_lanes_can_be_marked_from_many_threads(cov: Coverage) -> None:
    def work() -> None:
        for _ in range(200):
            cov.lane("local").searched(1, ms=1)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert (lane_dict(cov, "local")["hits"], lane_dict(cov, "local")["ms"]) == (1600, 1600)


# ----------------------------------------------------------------------- timed


def test_timed_marks_the_lane_searched_and_measures_with_the_injected_clock(
    cov: Coverage, clock: FakeClock
) -> None:
    with cov.timed("local") as timer:
        clock.advance(0.25)
        timer.hits = 4
        timer.window = ("2008", "2010")
    lane = lane_dict(cov, "local")
    assert (lane["status"], lane["hits"], lane["ms"]) == ("searched", 4, 250)
    assert lane["window"] == {"from": "2008", "to": "2010"}


def test_timed_with_nothing_found_is_searched_with_no_hits(cov: Coverage) -> None:
    with cov.timed("local"):
        pass
    lane = lane_dict(cov, "local")
    assert (lane["status"], lane["hits"], lane["ms"]) == ("searched", 0, 0)


@pytest.mark.parametrize(
    ("exc", "status", "retry"),
    [
        (Offline("uplink offline"), "skipped_offline", None),
        (CapExceeded("cap reached", cap=6, used=6), "skipped_cap", None),
        (RateLimited("held", retry_after=41.5, host="archive.org"), "upstream_cooldown", 42),
        (NetError("timed out", url="https://example.net/a", timed_out=True), "timeout", None),
        (NetError("refused", url="https://example.net/b"), "error", None),
        (NetError("too big", url="https://example.net/c", too_large=True), "error", None),
        (ArchiveBusy("another process holds /srv/archive.lock"), "error", None),
        (PastsearchError("anything else on purpose"), "error", None),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, BaseException) else str(value),
)
def test_timed_turns_each_net_exception_into_its_skip_and_swallows_it(
    cov: Coverage, clock: FakeClock, exc: Exception, status: str, retry: int | None
) -> None:
    def search() -> list[str]:
        clock.advance(0.5)
        raise exc

    result: list[str] | None = None
    with cov.timed("wayback") as timer:
        # Hits counted before the error are kept (Fable review truth-09): a lane
        # that gathered them keeps its results, so the record counts them too.
        timer.hits = 9
        result = search()
    assert result is None  # the caller carries on with nothing
    lane = lane_dict(cov, "wayback")
    assert lane["status"] == status
    assert lane["ms"] == 500
    assert lane["hits"] == 9
    assert lane["retry_after_s"] == retry
    assert lane["reason"]
    assert str(exc) not in lane["reason"]


def test_timed_names_the_cap_and_the_hold_in_its_reasons(cov: Coverage) -> None:
    with cov.timed("wayback"):
        raise CapExceeded("cap reached", cap=6, used=6)
    with cov.timed("cdx"):
        raise RateLimited("held", retry_after=41.5, host="archive.org")
    assert "6" in lane_dict(cov, "wayback")["reason"]
    assert "archive.org" in lane_dict(cov, "cdx")["reason"]
    assert "42" in lane_dict(cov, "cdx")["reason"]


class _BudgetExhausted(PastsearchError):
    error_kind = "budget_exhausted"


class _Throttled(PastsearchError):
    error_kind = "rate_limited"


def test_timed_maps_a_declared_error_kind(cov: Coverage) -> None:
    with cov.timed("wayback"):
        raise _BudgetExhausted("the daily budget of 1000 archive requests is spent")
    with cov.timed("arquivo"):
        raise _Throttled("this key's plan allows no more remote lanes today")
    assert lane_dict(cov, "wayback")["status"] == "skipped_budget"
    assert (
        lane_dict(cov, "wayback")["reason"] == "the daily budget of 1000 archive requests is spent"
    )
    assert lane_dict(cov, "arquivo")["status"] == "rate_limited"


@pytest.mark.parametrize(
    "exc", [KeyError("s3cr3t"), ValueError("bad date 's3cr3t'"), RuntimeError("s3cr3t")]
)
def test_timed_marks_other_exceptions_as_errors_and_raises_them(
    cov: Coverage, clock: FakeClock, exc: Exception
) -> None:
    with pytest.raises(type(exc)), cov.timed("arquivo"):
        clock.advance(0.1)
        raise exc
    lane = lane_dict(cov, "arquivo")
    assert (lane["status"], lane["reason"], lane["ms"]) == ("error", "internal error", 100)
    assert "s3cr3t" not in json.dumps(cov.to_dict())


def test_timed_lets_an_interrupt_through_untouched(cov: Coverage) -> None:
    with pytest.raises(KeyboardInterrupt), cov.timed("arquivo"):
        raise KeyboardInterrupt
    assert lane_dict(cov, "arquivo")["reason"] == "no outcome was recorded"


def test_timed_block_may_skip_its_lane(cov: Coverage, clock: FakeClock) -> None:
    with cov.timed("delicious") as timer:
        clock.advance(0.002)
        timer.skip("not_enabled", "licence: research only")
    lane = lane_dict(cov, "delicious")
    assert lane == {
        "status": "not_enabled",
        "reason": "licence: research only",
        "hits": None,
        "ms": 2,
        "window": None,
        "retry_after_s": None,
    }


def test_timed_skip_refuses_searched(cov: Coverage) -> None:
    with pytest.raises(ValueError), cov.timed("delicious") as timer:
        timer.skip("searched")


@pytest.mark.parametrize("hits", [-1, None, "4", True])
def test_timed_refuses_bad_hits(cov: Coverage, hits: object) -> None:
    with pytest.raises(ValueError), cov.timed("local") as timer:
        timer.hits = hits  # type: ignore[assignment]


# ------------------------------------------------------------ calls and notes


def test_record_call_keeps_plain_sorted_arguments(cov: Coverage) -> None:
    cov.record_call(
        "search_past",
        {"to": "2010", "q": "netbook", "lanes": ("local", "arquivo"), "opts": {"z": 1, "a": 2}},
        ["h1", "h2", 7],
    )
    cov.record_call("fetch", {"url": "http://example.com/"}, ())
    calls = cov.to_dict()["calls"]
    assert calls == [
        {
            "tool": "search_past",
            "args": {
                "lanes": ["local", "arquivo"],
                "opts": {"a": 2, "z": 1},
                "q": "netbook",
                "to": "2010",
            },
            "result_ids": ["h1", "h2", 7],
        },
        {"tool": "fetch", "args": {"url": "http://example.com/"}, "result_ids": []},
    ]
    assert list(calls[0]["args"]) == ["lanes", "opts", "q", "to"]
    assert list(calls[0]["args"]["opts"]) == ["a", "z"]


@pytest.mark.parametrize(
    ("tool", "args", "result_ids"),
    [
        ("", {}, []),
        (5, {}, []),
        ("search_past", ["q"], []),
        ("search_past", {"when": datetime(2009, 1, 1, tzinfo=UTC)}, []),
        ("search_past", {1: "x"}, []),
        ("search_past", {"x": {1, 2}}, []),
        ("search_past", {"n": math.nan}, []),
        ("search_past", {}, "h1"),
        ("search_past", {}, [None]),
        ("search_past", {}, [True]),
        ("search_past", {}, 5),
    ],
)
def test_record_call_refuses_bad_values(
    cov: Coverage, tool: object, args: object, result_ids: object
) -> None:
    with pytest.raises(ValueError):
        cov.record_call(tool, args, result_ids)  # type: ignore[arg-type]


def test_a_query_that_mentions_non_existence_may_still_be_recorded(cov: Coverage) -> None:
    # Arguments are the caller's own words, recorded as given and never rendered.
    cov.record_call("search_past", {"q": "websites that never existed"}, [])
    assert "websites that never existed" not in render_coverage(cov.to_dict())


def test_notes_are_checked_kept_in_order_and_not_repeated(cov: Coverage) -> None:
    cov.note("population", "Delicious\n bookmarkers, not people")
    cov.note("librarian", "verify: skipped")
    cov.note("population", "Delicious bookmarkers, not people")
    assert cov.to_dict()["notes"] == [
        {"kind": "population", "text": "Delicious bookmarkers, not people"},
        {"kind": "librarian", "text": "verify: skipped"},
    ]
    for kind in ["", "Population", "two words", "population\n", None]:
        with pytest.raises(ValueError):
            cov.note(kind, "text")  # type: ignore[arg-type]
    for text in ["", "   ", None, 5, "x" * 301]:
        with pytest.raises(ValueError):
            cov.note("population", text)  # type: ignore[arg-type]


def test_thin_evidence_adds_one_note_and_the_flag(cov: Coverage) -> None:
    assert cov.thin_evidence(0) is True
    data = cov.to_dict()
    assert data["evidence_thin"] is True
    thin = [note for note in data["notes"] if note["kind"] == EVIDENCE_THIN]
    assert len(thin) == 1
    assert "no record" in thin[0]["text"]

    assert cov.thin_evidence(1) is True
    thin = [note for note in cov.to_dict()["notes"] if note["kind"] == EVIDENCE_THIN]
    assert len(thin) == 1  # replaced, not added
    assert "only 1 record" in thin[0]["text"]

    assert cov.thin_evidence(2) is False
    data = cov.to_dict()
    assert data["evidence_thin"] is False
    assert [note for note in data["notes"] if note["kind"] == EVIDENCE_THIN] == []

    assert cov.thin_evidence(4, threshold=5) is True
    assert "only 4 records" in render_coverage(cov.to_dict())
    assert cov.thin_evidence(5, threshold=5) is False


@pytest.mark.parametrize(
    ("n", "threshold"), [(-1, 2), (True, 2), (1.0, 2), ("1", 2), (1, 0), (1, True), (1, 1.5)]
)
def test_thin_evidence_refuses_bad_counts(cov: Coverage, n: object, threshold: object) -> None:
    with pytest.raises(ValueError):
        cov.thin_evidence(n, threshold=threshold)  # type: ignore[arg-type]


# ------------------------------------------- remote, window, exclusion ledger


def test_remote_counts_and_describes_what_was_left_undone(cov: Coverage) -> None:
    cov.remote(4, 2)
    assert cov.to_dict()["remote"] == {"used": 4, "left_undone": 2, "undone": []}
    cov.remote(5, ["CDX lookup for example.com", "replay of example.org/"])
    assert cov.to_dict()["remote"] == {
        "used": 5,
        "left_undone": 2,
        "undone": ["CDX lookup for example.com", "replay of example.org/"],
    }
    for used, left in [(-1, 0), (True, 0), (1, -1), (1, "one"), (1.5, 0), (1, [3])]:
        with pytest.raises(ValueError):
            cov.remote(used, left)  # type: ignore[arg-type]


def test_window_is_kept_as_given_or_in_iso_form(cov: Coverage) -> None:
    assert cov.to_dict()["window"] is None
    cov.window("1999", None)
    assert cov.to_dict()["window"] == {"from": "1999", "to": None}
    cov.window(date(1999, 1, 1), datetime(2005, 12, 31, tzinfo=UTC))
    assert cov.to_dict()["window"] == {"from": "1999-01-01", "to": "2005-12-31T00:00:00Z"}
    cov.window(" ", 2005)
    assert cov.to_dict()["window"] == {"from": None, "to": "2005"}
    for low, high in [("soon", None), ("2006", "2005"), (None, 1.5), (None, True)]:
        with pytest.raises(ValueError):
            cov.window(low, high)  # type: ignore[arg-type]


def test_exclusions_name_the_ledger_version_and_freshness(cov: Coverage) -> None:
    cov.exclusions(3, {"updated": "2026-12-01T00:00:00Z", "origin": "operator"})
    assert cov.to_dict()["exclusions"] == {
        "version": 3,
        "freshness": {"origin": "operator", "updated": "2026-12-01T00:00:00Z"},
    }
    assert list(cov.to_dict()["exclusions"]["freshness"]) == ["origin", "updated"]
    cov.exclusions("2026-12-01.2", "updated 2026-12-01 from the operator's list")
    assert cov.to_dict()["exclusions"] == {
        "version": "2026-12-01.2",
        "freshness": "updated 2026-12-01 from the operator's list",
    }
    cov.exclusions(0, None)
    assert cov.to_dict()["exclusions"] == {"version": 0, "freshness": None}
    for version, freshness in [
        ("", None),
        (None, None),
        (True, None),
        (-1, None),
        (1, 5),
        (1, {"updated": {"nested": 1}}),
        (1, {"Bad Key": "x"}),
    ]:
        with pytest.raises(ValueError):
            cov.exclusions(version, freshness)  # type: ignore[arg-type]


# ---------------------------------------------------------------------- to_dict


def _build(cov: Coverage, order: list[str]) -> None:
    for name in order:
        if name == "local":
            cov.lane("local").searched(3, ms=40, window=("1999", "2005"))
        elif name == "arquivo":
            cov.lane("arquivo").searched(0, ms=900)
        else:
            cov.lane("wayback").skipped("skipped_offline", "nothing was sent")
    cov.window("1999", "2005")
    cov.remote(4, ["CDX lookup for example.com"])
    cov.exclusions(3, {"updated": "2026-12-01", "origin": "operator"})
    cov.thin_evidence(1)
    cov.note("population", "Arquivo.pt holds mostly Portuguese sites")
    cov.record_call("search_past", {"q": "netbook", "from": "1999", "to": "2005"}, ["h1"])


def test_to_dict_is_plain_json_with_a_stable_order(clock: FakeClock) -> None:
    one, two = Coverage(clock=clock), Coverage(clock=clock)
    _build(one, ["local", "arquivo", "wayback"])
    _build(two, ["wayback", "arquivo", "local"])
    first, second = one.to_dict(), two.to_dict()
    assert list(first) == TOP_KEYS
    assert list(first["lanes"]) == ["arquivo", "local", "wayback"]
    assert all(list(lane) == LANE_KEYS for lane in first["lanes"].values())
    assert first["hits"] == 3
    text = json.dumps(first, allow_nan=False)
    assert text == json.dumps(second, allow_nan=False)
    assert json.loads(text) == first
    assert one.to_dict() == first  # asking twice gives the same answer


def test_to_dict_is_a_copy(cov: Coverage) -> None:
    _build(cov, ["local", "arquivo", "wayback"])
    data = cov.to_dict()
    data["lanes"]["local"]["hits"] = 99
    data["notes"].clear()
    data["calls"][0]["args"]["q"] = "changed"
    data["exclusions"]["freshness"]["origin"] = "changed"
    fresh = cov.to_dict()
    assert fresh["lanes"]["local"]["hits"] == 3
    assert fresh["notes"]
    assert fresh["calls"][0]["args"]["q"] == "netbook"
    assert fresh["exclusions"]["freshness"]["origin"] == "operator"


def test_an_empty_record() -> None:
    assert Coverage().to_dict() == {
        "lanes": {},
        "hits": 0,
        "window": None,
        "remote": None,
        "exclusions": None,
        "evidence_thin": False,
        "notes": [],
        "calls": [],
    }


# ---------------------------------------------------------------------- render


def test_render_a_full_record(clock: FakeClock) -> None:
    cov = Coverage(clock=clock)
    cov.window("1999", "2005")
    cov.lane("local").searched(3, ms=40, window=("1999", "2005"))
    cov.lane("arquivo").searched(0, ms=900)
    cov.lane("commoncrawl").searched(2)
    cov.lane("commoncrawl").skipped("timeout", "no answer within the time limit")
    cov.lane("wayback").skipped("skipped_offline", "nothing was sent")
    cov.lane("delicious").skipped("not_enabled", "licence: research only")
    cov.remote(4, ["CDX lookup for example.com", "replay of example.org/"])
    cov.exclusions(3, {"updated": "2026-12-01", "origin": "operator"})
    cov.note("population", "Arquivo.pt holds mostly Portuguese sites.")
    cov.thin_evidence(1)
    assert render_coverage(cov.to_dict()) == "\n".join(
        [
            "Searched: arquivo (0 hits); local (3 hits, 1999 to 2005).",
            "Partly searched: commoncrawl (2 hits, then timed out: no answer within the time limit).",
            "Not searched: delicious (not enabled: licence: research only); "
            "wayback (offline: nothing was sent).",
            "Period asked about: 1999 to 2005.",
            "Remote requests: 4 used, 2 left undone (CDX lookup for example.com; replay of example.org/).",
            "Exclusion ledger: version 3, origin operator, updated 2026-12-01.",
            "Evidence is thin: only 1 record found in the sources searched counts as period "
            "evidence (P1, P2 or E).",
            "Note: Arquivo.pt holds mostly Portuguese sites.",
        ]
    )


@pytest.mark.parametrize("status", LANE_STATUSES)
def test_render_every_status(clock: FakeClock, status: str) -> None:
    cov = Coverage(clock=clock)
    if status == "searched":
        cov.lane("arquivo").searched(2)
    else:
        cov.lane("arquivo").skipped(status, "reason given by code")
    text = render_coverage(cov.to_dict())
    if status == "searched":
        assert "Searched: arquivo (2 hits)." in text
    else:
        assert f"Not searched: arquivo ({STATUS_PHRASE[status]}: reason given by code)." in text
        cov.lane("other").skipped(status)
        assert f"other ({STATUS_PHRASE[status]})" in render_coverage(cov.to_dict())


def test_every_status_renders_differently(clock: FakeClock) -> None:
    texts = set()
    for status in LANE_STATUSES:
        cov = Coverage(clock=clock)
        if status == "searched":
            cov.lane("arquivo").searched(0)
        else:
            cov.lane("arquivo").skipped(status)
        texts.add(render_coverage(cov.to_dict()))
    assert len(texts) == len(LANE_STATUSES)


def test_render_states_absence_with_the_fixed_sentence(cov: Coverage) -> None:
    cov.lane("local").searched(0)
    cov.lane("arquivo").searched(0)
    text = render_coverage(cov.to_dict())
    assert ABSENCE_SENTENCE in text
    assert text.count(ABSENCE_SENTENCE) == 1
    cov.lane("arquivo").searched(1)
    assert ABSENCE_SENTENCE not in render_coverage(cov.to_dict())


def test_render_when_no_source_was_searched(cov: Coverage) -> None:
    # Nothing searched is not "no evidence found in the sources searched" (Fable review truth-07).
    text = render_coverage(cov.to_dict())
    assert text.splitlines()[0] == "No source was searched."
    assert text.count("No source was searched.") == 1
    assert ABSENCE_SENTENCE not in text
    assert "Period asked about: any date (no period was set)." in text
    cov.lane("wayback").skipped("skipped_offline", "nothing was sent")
    text = render_coverage(cov.to_dict())
    assert text.splitlines()[0] == "Not searched: wayback (offline: nothing was sent)."
    assert "No source was searched." in text
    assert ABSENCE_SENTENCE not in text


def test_partly_searched_lanes_count_their_hits(cov: Coverage) -> None:
    cov.lane("commoncrawl").searched(1)
    cov.lane("commoncrawl").skipped("skipped_cap")
    text = render_coverage(cov.to_dict())
    assert "Partly searched: commoncrawl (1 hit, then request cap reached)." in text
    assert ABSENCE_SENTENCE not in text


@pytest.mark.parametrize(
    ("low", "high", "expected"),
    [
        ("1999", "2005", "1999 to 2005"),
        ("1999", None, "from 1999 on"),
        (None, "2005-06", "up to 2005-06"),
        (None, None, "any date (no period was set)"),
    ],
)
def test_render_period_forms(
    cov: Coverage, low: str | None, high: str | None, expected: str
) -> None:
    cov.window(low, high)
    cov.lane("local").searched(1, window=(low, high))
    text = render_coverage(cov.to_dict())
    assert f"Period asked about: {expected}." in text
    if low or high:
        assert f"local (1 hit, {expected})" in text


def test_render_remote_and_exclusion_forms(cov: Coverage) -> None:
    cov.remote(0, 0)
    cov.exclusions("7", None)
    text = render_coverage(cov.to_dict())
    assert "Remote requests: 0 used, none left undone." in text
    assert "Exclusion ledger: version 7, freshness unknown." in text
    cov.remote(2, 1)
    cov.exclusions(7, "updated 2026-12-01")
    text = render_coverage(cov.to_dict())
    assert "Remote requests: 2 used, 1 left undone." in text
    assert "Exclusion ledger: version 7, updated 2026-12-01." in text


def test_render_falls_back_to_english(cov: Coverage) -> None:
    _build(cov, ["local", "arquivo", "wayback"])
    english = render_coverage(cov.to_dict())
    assert render_coverage(cov.to_dict(), lang="en") == english
    assert render_coverage(cov.to_dict(), lang="pt") == english
    assert render_coverage(cov.to_dict(), lang="") == english
    with pytest.raises(ValueError):
        render_coverage(cov.to_dict(), lang=None)  # type: ignore[arg-type]


def test_render_reads_a_json_round_trip_the_same(cov: Coverage) -> None:
    _build(cov, ["local", "arquivo", "wayback"])
    data = cov.to_dict()
    assert render_coverage(json.loads(json.dumps(data))) == render_coverage(data)


def test_render_cannot_be_given_extra_lines(cov: Coverage) -> None:
    by_hand = {
        "lanes": {"local": {"status": "error", "reason": "one\nInjected: line"}},
        "notes": [{"kind": "population", "text": "two\nlines"}],
    }
    text = render_coverage(by_hand)
    assert "\nInjected" not in text
    assert "Note: two lines" in text


@pytest.mark.parametrize(
    "data",
    [
        "searched everything",
        None,
        {"lanes": []},
        {"lanes": {"local": "searched"}},
        {"lanes": {"local": {"status": "gone"}}},
        {"lanes": {"local": {}}},
        {"lanes": {"local": {"status": "searched", "hits": -2}}},
        {"lanes": {"local": {"status": "searched", "hits": "2"}}},
        {"lanes": {"local": {"status": "error", "reason": 5}}},
        {"lanes": {"Bad Name": {"status": "searched", "hits": 1}}},
        {"window": "1999 to 2005"},
        {"window": {"from": 1999, "to": None}},
        {"notes": "a note"},
        {"notes": [{"kind": "population"}]},
        {"remote": {"used": "4"}},
        {"remote": {"used": 1, "left_undone": 0, "undone": "x"}},
        {"exclusions": {"freshness": "now"}},
        {"exclusions": {"version": 3, "freshness": 5}},
    ],
)
def test_render_refuses_what_is_not_a_coverage_record(data: object) -> None:
    with pytest.raises(ValueError):
        render_coverage(data)  # type: ignore[arg-type]


def _outcomes() -> list[tuple[str, Any]]:
    """Every way one lane can end: no outcome, searched (none or some), each skip, partly searched."""
    found: list[tuple[str, Any]] = [("none", None), ("searched", 0), ("searched", 3)]
    found += [("skipped", status) for status in SKIP_STATUSES]
    found += [("partly", status) for status in SKIP_STATUSES]
    return found


def _apply(cov: Coverage, name: str, outcome: tuple[str, Any]) -> int:
    what, value = outcome
    lane = cov.lane(name)
    if what == "searched":
        lane.searched(value, window=("2001", "2004"))
        return int(value)
    if what == "skipped":
        lane.skipped(value, "reason given by code")
        return 0
    if what == "partly":
        lane.searched(2)
        lane.skipped(value)
        return 2
    return 0


def test_no_combination_ever_states_non_existence(clock: FakeClock) -> None:
    windows = [(None, None), ("1999", None), (None, "2005"), ("1999", "2005")]
    second_lane = [None, ("searched", 0), ("skipped", "skipped_offline"), ("partly", "timeout")]
    thin = [None, 0, 1, 5]
    remote = [None, (0, 0), (3, ["CDX lookup for example.com"])]
    exclusions = [None, (3, {"updated": "2026-12-01", "origin": "operator"})]
    checked = 0
    for first, second, window, n_thin, used, ledger in itertools.product(
        _outcomes(), second_lane, windows, thin, remote, exclusions
    ):
        cov = Coverage(clock=clock)
        hits = _apply(cov, "arquivo", first)
        if second is not None:
            hits += _apply(cov, "local", second)
        searched = any(
            outcome is not None and outcome[0] in ("searched", "partly")
            for outcome in (first, second)
        )
        cov.window(*window)
        if n_thin is not None:
            cov.thin_evidence(n_thin)
        if used is not None:
            cov.remote(*used)
        if ledger is not None:
            cov.exclusions(*ledger)
        for lang in ("en", "de"):
            text = render_coverage(cov.to_dict(), lang=lang)
            assert not FORBIDDEN.search(text), text
            # The absence sentence only when something was searched (Fable review truth-07).
            assert (ABSENCE_SENTENCE in text) == (searched and hits == 0), text
            assert ("No source was searched." in text) == (not searched), text
            assert "arquivo" in text
        checked += 1
    assert checked == len(_outcomes()) * 4 * 4 * 4 * 3 * 2
