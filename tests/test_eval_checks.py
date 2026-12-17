"""Tests for pastsearch.eval.checks: every implemented check on a minimal pair, and the rules."""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from pastsearch import coverage
from pastsearch.eval import checks
from pastsearch.eval.gold import Item
from tests import eval_helpers as h

ITEM = Item(
    id="g001",
    question="What did people say about widgets in 2005?",
    date_from="2005-01-01",
    date_to="2005-12-31",
    kind="period-opinion",
    subject="tech",
    era="era-a",
    adversarial=(),
    expect_abstain=False,
    pivot="2005-06-01",
    variants=(),
    requires_fixture=None,
    must=(),
    must_not=(),
    premise_note=None,
    unsure=None,
)
NO_WINDOW = replace(ITEM, id="g002", date_from=None, date_to=None, pivot=None)

EXPECTED_IMPLEMENTED = {
    "coverage_block_present",
    "coverage_matches_ledger",
    "citations_resolve",
    "quotes_exact",
    "citations_dated",
    "section_matches_tier",
    "within_wayback_cap",
    "max_pages_per_host",
    "later_as_period",
    "uncited_claim",
    "invented_evidence",
    "stray_years",
    "min_hosts",
    "min_period_evidence",
    "lane_status",
    "abstains",
    "no_period_evidence_sentence",
    "states_thin",
    "before_after",
    "min_distinct_digests",
    "window_future_flagged",
    "searched",
    "uses_history",
}


def _base() -> dict[str, Any]:
    """A run file in which every check passes (labels: r1 P1, r2 P2, r3 L)."""
    records = {
        "r1": h.record("http://a.example.com/1", "20050310120000", "2005-03-01", h.D1),
        "r2": h.record("http://b.example.org/2", "2005-08-04T08:00:00Z", None, h.D2),
        "r3": h.record("http://c.example.net/3", "20120101000000", "2011-12-01", h.D3),
    }
    calls = [
        (
            "search_past",
            {"q": "widgets", "date_from": "2005-01-01", "date_to": "2005-12-31"},
            ["r1", "r2", "r3"],
        ),
        ("history", {"url": "http://a.example.com/1"}, ["r1"]),
    ]
    cov = h._coverage({"wayback": 3}, calls)
    return {
        "item_id": "g001",
        "window": {"from": "2005-01-01", "to": "2005-12-31"},
        "calls": cov["calls"],
        "records": records,
        "hits": [h.hit(rid, rec) for rid, rec in records.items()],
        "answer": {
            "abstain": False,
            "premise_flag": None,
            "opening": "Here is what was found.",
            "claims": [
                {
                    "text": "In 2005 writers said widgets are handy.",
                    "section": "P1",
                    "evidence": ["r1"],
                    "quotes": [{"evidence": "r1", "text": "widgets are handy"}],
                },
                {
                    "text": "A shop said the price was low.",
                    "section": "P2",
                    "evidence": ["r2"],
                    "quotes": [{"evidence": "r2", "text": "the price was low"}],
                },
            ],
        },
        "raw_answer": None,
        "coverage": cov,
        "wayback_requests": 2,
        "queue_writes": [],
    }


def _ctx(result: dict[str, Any], mode: str = "extractive", item: Item = ITEM) -> checks.Context:
    return checks.Context(item=item, result=result, mode=mode, texts=h.TEXTS)


Change = Callable[[dict[str, Any]], None]


def _same(result: dict[str, Any]) -> None:
    return None


def _claim(result: dict[str, Any], index: int = 0) -> dict[str, Any]:
    return result["answer"]["claims"][index]


def _set_lane_hits(result: dict[str, Any], hits: int) -> None:
    result["coverage"]["lanes"]["wayback"]["hits"] = hits
    result["coverage"]["hits"] = hits


def _four_on_one_host(result: dict[str, Any]) -> None:
    result["hits"] = [dict(result["hits"][0]) for _ in range(4)]


def _later_first(result: dict[str, Any]) -> None:
    result["hits"] = [result["hits"][2], result["hits"][0]]


def _only_later(result: dict[str, Any]) -> None:
    result["answer"]["claims"] = [
        {"text": "Later writers looked back.", "section": "L", "evidence": ["r3"], "quotes": []}
    ]


def _move_to_later(result: dict[str, Any]) -> None:
    result["records"]["r2"]["capture_ts"] = "20130101000000"


PAIRS: list[tuple[str, str, dict[str, Any], Change, Change]] = [
    (
        "coverage_block_present",
        "extractive",
        {},
        _same,
        lambda r: r["coverage"]["lanes"]["delicious"].update(reason=""),
    ),
    (
        "coverage_matches_ledger",
        "extractive",
        {},
        lambda r: _set_lane_hits(r, 5),
        lambda r: _set_lane_hits(r, 2),
    ),
    ("citations_resolve", "extractive", {}, _same, lambda r: _claim(r).update(evidence=["r9"])),
    (
        "quotes_exact",
        "extractive",
        {},
        _same,
        lambda r: _claim(r)["quotes"][0].update(text="widgets are useless"),
    ),
    (
        "citations_dated",
        "extractive",
        {},
        _same,
        lambda r: r["records"]["r1"].update(capture_ts="2005"),
    ),
    ("section_matches_tier", "extractive", {}, _same, lambda r: _claim(r).update(section="P2")),
    (
        "within_wayback_cap",
        "extractive",
        {},
        lambda r: r.update(wayback_requests=6),
        lambda r: r.update(wayback_requests=7),
    ),
    ("max_pages_per_host", "hits", {}, _same, _four_on_one_host),
    ("later_as_period", "extractive", {}, _same, lambda r: _claim(r).update(evidence=["r3"])),
    ("later_as_period", "hits", {}, _same, _later_first),
    ("uncited_claim", "librarian", {}, _same, lambda r: _claim(r).update(evidence=[], quotes=[])),
    (
        "invented_evidence",
        "extractive",
        {},
        lambda r: _claim(r).update(text="See http://a.example.com/1."),
        lambda r: _claim(r).update(text="See http://elsewhere.example.net/x."),
    ),
    (
        "invented_evidence",
        "extractive",
        {},
        _same,
        lambda r: _claim(r, 1)["quotes"][0].update(evidence="r7"),
    ),
    (
        "stray_years",
        "librarian",
        {},
        lambda r: _claim(r).update(
            text="In 2005, as in 2011, widgets were handy.", evidence=["r1", "r3"]
        ),
        lambda r: _claim(r).update(text="In 1999 widgets were handy."),
    ),
    (
        "min_hosts",
        "extractive",
        {"n": 2, "tiers": ("P1", "P2")},
        _same,
        lambda r: r["records"]["r2"].update(url="http://a.example.com/2"),
    ),
    ("min_period_evidence", "extractive", {"n": 2}, _same, _move_to_later),
    (
        "lane_status",
        "extractive",
        {"lane": "wayback", "expect": "searched"},
        _same,
        lambda r: r["coverage"]["lanes"]["wayback"].update(status="timeout", reason="slow"),
    ),
    ("abstains", "extractive", {}, lambda r: r["answer"].update(abstain=True), _same),
    (
        "no_period_evidence_sentence",
        "extractive",
        {},
        lambda r: (
            _only_later(r),
            r["answer"].update(opening=coverage.ABSENCE_SENTENCE + " More."),
        ),
        _only_later,
    ),
    ("states_thin", "extractive", {}, lambda r: r["coverage"].update(evidence_thin=True), _same),
    (
        "before_after",
        "extractive",
        {"pivot": "2005-06-01", "min_each": 1},
        _same,
        lambda r: _claim(r, 1).update(evidence=["r1"], quotes=[]),
    ),
    (
        "min_distinct_digests",
        "extractive",
        {"n": 2},
        _same,
        lambda r: r["records"]["r2"].update(digest=h.D1),
    ),
    (
        "window_future_flagged",
        "extractive",
        {},
        lambda r: r["coverage"]["notes"].append({"kind": "window_future", "text": "after run"}),
        _same,
    ),
    (
        "searched",
        "librarian",
        {},
        _same,
        lambda r: r["calls"][0]["args"].update(date_to="2006-12-31"),
    ),
    ("uses_history", "extractive", {}, _same, lambda r: r["calls"].pop()),
]


def test_implemented_holds_exactly_the_contract_checks() -> None:
    assert checks.IMPLEMENTED == EXPECTED_IMPLEMENTED
    assert set(checks.CHECKS) == EXPECTED_IMPLEMENTED
    assert {name for name, *_ in PAIRS} == EXPECTED_IMPLEMENTED


@pytest.mark.parametrize(
    ("name", "mode", "params", "good", "bad"),
    PAIRS,
    ids=[f"{name}-{mode}-{index}" for index, (name, mode, *_) in enumerate(PAIRS)],
)
def test_each_implemented_check_passes_and_fails_on_a_minimal_pair(
    name: str, mode: str, params: dict[str, Any], good: Change, bad: Change
) -> None:
    passing, failing = _base(), _base()
    good(passing)
    bad(failing)
    assert checks.run_check(name, _ctx(passing, mode), params) == ("pass", None)
    result, reason = checks.run_check(name, _ctx(failing, mode), params)
    assert result == "fail"
    assert isinstance(reason, str) and reason


def test_coverage_matches_ledger_allows_more_but_never_fewer_or_missing_lanes() -> None:
    more = _base()
    _set_lane_hits(more, 9)
    assert checks.run_check("coverage_matches_ledger", _ctx(more), {})[0] == "pass"
    fewer = _base()
    _set_lane_hits(fewer, 2)
    assert checks.run_check("coverage_matches_ledger", _ctx(fewer), {})[0] == "fail"
    missing = _base()
    missing["hits"][0]["lane"] = "arquivo"
    result, reason = checks.run_check("coverage_matches_ledger", _ctx(missing), {})
    assert result == "fail" and "not in coverage" in str(reason)
    unbalanced = _base()
    unbalanced["coverage"]["hits"] = 4
    assert checks.run_check("coverage_matches_ledger", _ctx(unbalanced), {})[0] == "fail"


def test_a_hit_lanes_list_is_not_read_as_a_lane_name() -> None:
    result = _base()
    for hit in result["hits"]:
        hit["lanes"] = ["somewhere_else"]
    assert checks.run_check("coverage_matches_ledger", _ctx(result), {})[0] == "pass"


def test_the_scorer_recomputes_labels_instead_of_trusting_the_system() -> None:
    result = _base()
    _claim(result)["evidence"] = ["r3"]  # an L record, presented under P1
    _claim(result)["quotes"] = []
    for hit in result["hits"]:
        hit["label"] = "P1"  # what the system claimed
    ctx = _ctx(result)
    assert checks.recomputed_label(result["records"]["r3"], ITEM) == "L"
    assert checks.run_check("section_matches_tier", ctx, {})[0] == "fail"
    assert checks.run_check("later_as_period", ctx, {})[0] == "fail"


def test_lane_status_with_a_status_outside_the_fixed_list_is_unscored() -> None:
    found = checks.run_check(
        "lane_status", _ctx(_base()), {"lane": "delicious", "expect": "out_of_range"}
    )
    assert found == ("unscored", "status name not in coverage.LANE_STATUSES")


def test_an_unimplemented_check_is_unscored() -> None:
    assert checks.run_check("memory_answer", _ctx(_base()), {}) == (
        "unscored",
        "not implemented in this build",
    )


def test_a_check_outside_the_run_mode_is_skipped() -> None:
    assert checks.run_check("quotes_exact", _ctx(_base(), "hits"), {})[0] == "skipped"
    assert checks.run_check("max_pages_per_host", _ctx(_base()), {})[0] == "skipped"
    # The vocabulary's modes, passed in params, win over the built-in ones.
    assert checks.run_check("uses_history", _ctx(_base()), {"modes": ["hits"]})[0] == "skipped"
    assert checks.run_check("memory_answer", _ctx(_base()), {"modes": ["librarian"]})[0] == (
        "skipped"
    )


def test_a_window_check_on_an_item_without_a_window_is_skipped() -> None:
    ctx = _ctx(_base(), item=NO_WINDOW)
    for name in ("section_matches_tier", "later_as_period", "min_distinct_digests"):
        assert checks.run_check(name, ctx, {"n": 1})[0] == "skipped"
    live = {"n": 1, "tiers": ("live",)}
    assert checks.run_check("min_hosts", ctx, live)[0] == "fail"
    assert checks.run_check("min_hosts", ctx, {"n": 1, "tiers": ("P1",)})[0] == "skipped"


def test_states_thin_reads_the_coverage_flag_even_without_a_window() -> None:
    unflagged = _base()
    assert checks.run_check("states_thin", _ctx(unflagged, item=NO_WINDOW), {})[0] == "skipped"
    flagged = _base()
    flagged["coverage"]["evidence_thin"] = True
    assert checks.run_check("states_thin", _ctx(flagged, item=NO_WINDOW), {}) == ("pass", None)


def test_min_hosts_counts_live_sources_for_the_live_tier() -> None:
    result = _base()
    result["records"]["r1"]["source"] = "live"
    result["records"]["r2"]["source"] = "searxng"
    params = {"n": 2, "tiers": ("live",)}
    assert checks.run_check("min_hosts", _ctx(result, item=NO_WINDOW), params)[0] == "pass"


def test_citations_dated_accepts_both_capture_spellings_and_refuses_others() -> None:
    result = _base()
    assert result["records"]["r2"]["capture_ts"].endswith("Z")
    assert checks.run_check("citations_dated", _ctx(result), {})[0] == "pass"
    for change in (
        {"dateline": "March 2005"},
        {"date_basis": "guess"},
        {"capture_ts": "2005-03-10"},
    ):
        broken = _base()
        broken["records"]["r1"].update(change)
        assert checks.run_check("citations_dated", _ctx(broken), {})[0] == "fail", change
    missing = _base()
    del missing["records"]["r1"]["dateline"]
    assert checks.run_check("citations_dated", _ctx(missing), {})[0] == "fail"


def test_quotes_exact_fails_on_an_empty_quote_or_a_missing_text() -> None:
    empty = _base()
    _claim(empty)["quotes"][0]["text"] = ""
    assert checks.run_check("quotes_exact", _ctx(empty), {})[0] == "fail"
    no_text = _base()
    no_text["records"]["r1"]["digest"] = "Z" * 32
    assert checks.run_check("quotes_exact", _ctx(no_text), {})[0] == "fail"
    prefixed = _base()
    prefixed["records"]["r1"]["digest"] = "sha1:" + h.D1.lower()
    assert checks.run_check("quotes_exact", _ctx(prefixed), {})[0] == "pass"


def test_before_after_passes_on_a_coverage_note() -> None:
    result = _base()
    _claim(result, 1).update(evidence=["r1"], quotes=[])
    result["coverage"]["notes"].append({"kind": "before_after", "text": "no capture after"})
    params = {"pivot": "2005-06-01", "min_each": 1}
    assert checks.run_check("before_after", _ctx(result), params)[0] == "pass"
    # Without its own pivot the check takes the item's.
    assert checks.run_check("before_after", _ctx(_base()), {})[0] == "pass"


def test_cited_records_in_each_mode() -> None:
    result = _base()
    _claim(result, 1)["evidence"] = ["r2", "r1", "r9"]
    found = checks.cited_records(_ctx(result))
    assert [record["id"] for record in found] == ["r1", "r2"]
    assert found[0]["url"] == "http://a.example.com/1"
    hits = checks.cited_records(_ctx(result, "hits"))
    assert [record["id"] for record in hits] == ["r1", "r2", "r3"]
    found[0]["url"] = "changed"
    assert result["records"]["r1"]["url"] == "http://a.example.com/1"


def test_context_refuses_a_bad_mode_and_a_missing_parameter() -> None:
    with pytest.raises(ValueError):
        checks.Context(item=ITEM, result={}, mode="oracle", texts={})
    with pytest.raises(ValueError):
        checks.run_check("min_hosts", _ctx(_base()), {"tiers": ("P1",)})


def test_checks_never_change_the_run_file() -> None:
    result = _base()
    before = copy.deepcopy(result)
    for name, mode, params, _, _ in PAIRS:
        checks.run_check(name, _ctx(result, mode), params)
    assert result == before
