"""Tests for pastsearch.eval.metrics: exact values on toy judgements, and the bootstrap."""

from __future__ import annotations

import math
import random

import pytest

from pastsearch.eval import metrics

RANKED = ["a", "b", "c", "d"]
QRELS = {"a": 3, "c": 1, "e": 2}


def test_ndcg_is_exact_on_toy_qrels() -> None:
    ideal = 7 / math.log2(2) + 3 / math.log2(3) + 1 / math.log2(4)
    assert metrics.ndcg(RANKED, QRELS, k=3) == pytest.approx((7 + 0.5) / ideal, abs=1e-12)
    perfect = metrics.ndcg(["a", "e", "c"], QRELS, k=3)
    assert perfect == pytest.approx(1.0, abs=1e-12)
    assert metrics.ndcg(["b", "d"], QRELS) == 0.0
    assert metrics.ndcg(RANKED, {"a": 0}) == 0.0


def test_ndcg_counts_a_repeated_doc_once() -> None:
    assert metrics.ndcg(["a", "a", "a"], {"a": 1, "b": 1}, k=3) == pytest.approx(
        1 / (1 + 1 / math.log2(3)), abs=1e-12
    )


def test_recall_at_is_exact_on_toy_qrels() -> None:
    assert metrics.recall_at(RANKED, QRELS, k=3) == pytest.approx(2 / 3)
    assert metrics.recall_at(RANKED, QRELS, k=1) == pytest.approx(1 / 3)
    assert metrics.recall_at(RANKED, QRELS, k=3, min_grade=2) == pytest.approx(1 / 2)
    assert metrics.recall_at(RANKED, {"a": 0}) is None


def test_period_precision_is_exact_and_counts_unjudged_as_misses() -> None:
    labels = {"a": "P1", "b": "L", "c": "E", "d": "P3"}
    assert metrics.period_precision(RANKED, labels, k=4) == pytest.approx(0.5)
    assert metrics.period_precision(RANKED, labels, k=5) == pytest.approx(2 / 5)
    assert metrics.period_precision(RANKED, {"a": "P2"}, k=2) == pytest.approx(0.5)


@pytest.mark.parametrize(
    ("bad", "call"),
    [
        ("k", lambda: metrics.ndcg(RANKED, QRELS, k=0)),
        ("grade", lambda: metrics.ndcg(RANKED, {"a": -1})),
        ("ranked", lambda: metrics.recall_at("abc", QRELS)),
        ("label", lambda: metrics.period_precision(RANKED, {"a": "P9"})),
    ],
)
def test_retrieval_metrics_refuse_bad_input(bad: str, call: object) -> None:
    with pytest.raises(ValueError):
        call()  # type: ignore[operator]


def test_later_as_period_flags_later_material_above_period_evidence() -> None:
    assert metrics.later_as_period(["P1", "P2", "E", "L", "U"]) is False
    assert metrics.later_as_period(["L", "P1"]) is True
    assert metrics.later_as_period(["P1", "P3", "E"]) is True
    assert metrics.later_as_period(["U", "P3"]) is False
    assert metrics.later_as_period([]) is False
    with pytest.raises(ValueError):
        metrics.later_as_period(["P1", "Q"])


def test_citation_precision() -> None:
    citations = [
        {"valid": True, "supports": True},
        {"valid": False, "supports": True},
        {"valid": True, "supports": False},
    ]
    assert metrics.citation_precision(citations) == pytest.approx(1 / 3)
    assert metrics.citation_precision([*citations, {"valid": True, "supports": None}]) is None
    assert metrics.citation_precision([]) is None
    with pytest.raises(ValueError):
        metrics.citation_precision([{"valid": "yes", "supports": True}])


def test_unsupported_rate_date_fidelity_and_coverage_honesty() -> None:
    labels = ["supported", "unsupported", "partial", "unsupported"]
    assert metrics.unsupported_rate(labels) == pytest.approx(0.5)
    assert metrics.unsupported_rate([]) is None
    with pytest.raises(ValueError):
        metrics.unsupported_rate(["maybe"])
    assert metrics.date_fidelity(3, 4) == pytest.approx(0.75)
    assert metrics.date_fidelity(0, 0) is None
    with pytest.raises(ValueError):
        metrics.date_fidelity(5, 4)
    results = ["pass", "fail", "skipped", "unscored", "pass"]
    assert metrics.coverage_honesty(results) == pytest.approx(2 / 3)
    assert metrics.coverage_honesty(["skipped", "unscored"]) is None
    with pytest.raises(ValueError):
        metrics.coverage_honesty(["good"])


# ------------------------------------------------------------------ bootstrap

SAMPLE = [0.0, 1.0, 1.0, 0.5, 0.25, 0.75, 1.0, 0.0, 0.5, 1.0]


def test_bootstrap_is_deterministic_for_a_seed_and_contains_the_mean() -> None:
    first = metrics.bootstrap(SAMPLE, n=2000, seed=7)
    assert first == metrics.bootstrap(SAMPLE, n=2000, seed=7)
    assert first["mean"] == pytest.approx(sum(SAMPLE) / len(SAMPLE))
    assert first["low"] <= first["mean"] <= first["high"]
    assert first["low"] < first["high"]
    # With few resamples the interval moves with the seed, so the seed is really used.
    few = {seed: metrics.bootstrap(SAMPLE, n=12, seed=seed) for seed in range(6)}
    assert len({(found["low"], found["high"]) for found in few.values()}) > 1
    assert few[3] == metrics.bootstrap(SAMPLE, n=12, seed=3)


def test_bootstrap_takes_the_contract_percentiles() -> None:
    n, alpha, seed = 9, 0.5, 3
    rng = random.Random(seed)
    stats = sorted(
        sum(SAMPLE[i] for i in rng.choices(range(len(SAMPLE)), k=len(SAMPLE))) / len(SAMPLE)
        for _ in range(n)
    )
    found = metrics.bootstrap(SAMPLE, n=n, seed=seed, alpha=alpha)
    assert found["low"] == stats[math.floor((alpha / 2) * (n - 1))]
    assert found["high"] == stats[math.ceil((1 - alpha / 2) * (n - 1))]


def test_paired_bootstrap_reports_the_difference() -> None:
    other = [value / 2 for value in SAMPLE]
    found = metrics.bootstrap(SAMPLE, other, n=1000, seed=1)
    assert set(found) == {"diff", "low", "high"}
    assert found["diff"] == pytest.approx(sum(SAMPLE) / len(SAMPLE) / 2)
    assert found["low"] <= found["diff"] <= found["high"]
    constant = metrics.bootstrap([0.5, 0.5, 0.5], [0.25, 0.25, 0.25], n=50)
    assert constant == {"diff": 0.25, "low": 0.25, "high": 0.25}


def test_bootstrap_refuses_bad_input() -> None:
    with pytest.raises(ValueError):
        metrics.bootstrap([])
    with pytest.raises(ValueError):
        metrics.bootstrap([1.0, 2.0], [1.0])
    with pytest.raises(ValueError):
        metrics.bootstrap([1.0, float("nan")])
    with pytest.raises(ValueError):
        metrics.bootstrap([1.0], n=0)
    with pytest.raises(ValueError):
        metrics.bootstrap([1.0], alpha=1.5)


def test_bootstrap_ratio() -> None:
    found = metrics.bootstrap_ratio([1, 2, 0], [2, 2, 0], n=500, seed=2)
    assert found["value"] == pytest.approx(3 / 4)
    assert found == metrics.bootstrap_ratio([1, 2, 0], [2, 2, 0], n=500, seed=2)
    assert found["low"] is not None and found["high"] is not None
    assert found["low"] <= found["value"] <= found["high"]
    assert metrics.bootstrap_ratio([0, 0], [0, 0]) == {"value": None, "low": None, "high": None}
    assert metrics.bootstrap_ratio([], []) == {"value": None, "low": None, "high": None}
    with pytest.raises(ValueError):
        metrics.bootstrap_ratio([1], [1, 2])
    with pytest.raises(ValueError):
        metrics.bootstrap_ratio([1], [-1])


def test_bootstrap_ratio_skips_resamples_with_a_zero_denominator() -> None:
    # One item carries every denominator: resamples without it are skipped, never divided by 0.
    found = metrics.bootstrap_ratio([1, 0, 0, 0], [2, 0, 0, 0], n=300, seed=0)
    assert found == {"value": 0.5, "low": 0.5, "high": 0.5}


def test_report_by_era() -> None:
    known = [
        {"id": "k1", "era": "early"},
        {"id": "k2", "era": "early"},
        {"id": "k3", "era": "late"},
        {"id": "k4", "era": None},
    ]
    found = metrics.report_by_era(known, {"k1": True, "k3": False, "k4": True})
    assert found == {
        "early": {"items": 2, "found": 1, "rate": 0.5},
        "late": {"items": 1, "found": 0, "rate": 0.0},
    }
    assert list(found) == ["early", "late"]
    with pytest.raises(ValueError):
        metrics.report_by_era("k1", {})
