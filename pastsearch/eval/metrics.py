"""Retrieval and answer metrics, and the bootstrap intervals the scores carry (contract 13.5).

Retrieval: ``ndcg``, ``recall_at`` and ``period_precision`` over a ranked list
of doc ids and the gold judgements. Answers: ``citation_precision``,
``unsupported_rate``, ``date_fidelity`` and ``coverage_honesty`` over plain
counts and labels, and ``later_as_period`` for a hits ranking. ``bootstrap``
and ``bootstrap_ratio`` give percentile intervals from a seeded
``random.Random``, so the same inputs always give the same interval.
``report_by_era`` counts known items found per era band.

Every function is pure: no I/O, no clock, no network. Bad input raises
``ValueError``.
"""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from typing import Any

from pastsearch import dating

__all__ = [
    "bootstrap",
    "bootstrap_ratio",
    "citation_precision",
    "coverage_honesty",
    "date_fidelity",
    "later_as_period",
    "ndcg",
    "period_precision",
    "recall_at",
    "report_by_era",
    "unsupported_rate",
]

_SUPPORT_LABELS: tuple[str, ...] = ("supported", "partial", "unsupported")
_RESULTS: tuple[str, ...] = ("pass", "fail", "skipped", "unscored")


def _positive(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a whole number of at least 1, got {value!r}")
    return value


def _ranking(ranked: Sequence[str]) -> list[str]:
    """The doc ids in order, each once (a repeat keeps its first rank)."""
    if isinstance(ranked, str | bytes) or not isinstance(ranked, Sequence):
        raise ValueError("ranked must be a list of doc ids")
    out: list[str] = []
    seen: set[str] = set()
    for doc in ranked:
        if not isinstance(doc, str):
            raise ValueError(f"a doc id is text, got {doc!r}")
        if doc not in seen:
            seen.add(doc)
            out.append(doc)
    return out


def _grades(qrels: Mapping[str, int]) -> dict[str, int]:
    if not isinstance(qrels, Mapping):
        raise ValueError("qrels must map doc ids to grades")
    for doc, grade in qrels.items():
        if not isinstance(doc, str) or isinstance(grade, bool) or not isinstance(grade, int):
            raise ValueError(f"qrels map doc ids to whole-number grades, got {doc!r}: {grade!r}")
        if grade < 0:
            raise ValueError(f"a grade is at least 0, got {grade!r}")
    return dict(qrels)


def _number(value: object, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"{what} must be a finite number, got {value!r}")
    return float(value)


def ndcg(ranked: Sequence[str], qrels: Mapping[str, int], k: int = 10) -> float:
    """nDCG@k: gain ``2**grade - 1``, discount ``1/log2(rank + 1)`` with ranks from 1.

    Unjudged docs have grade 0, and a doc repeated in ``ranked`` counts once,
    at its first rank. The ideal ranking sorts the qrels grades. The result is
    0.0 when the ideal DCG is 0 (no doc of grade 1 or more).
    """
    _positive(k, "k")
    grades = _grades(qrels)
    docs = _ranking(ranked)[:k]
    dcg = sum((2 ** grades.get(doc, 0) - 1) / math.log2(rank + 2) for rank, doc in enumerate(docs))
    ideal_grades = sorted(grades.values(), reverse=True)[:k]
    ideal = sum((2**grade - 1) / math.log2(rank + 2) for rank, grade in enumerate(ideal_grades))
    return 0.0 if ideal == 0 else dcg / ideal


def recall_at(
    ranked: Sequence[str], qrels: Mapping[str, int], k: int = 100, min_grade: int = 1
) -> float | None:
    """Relevant docs (grade at least ``min_grade``) in the top ``k``, over all relevant docs.

    None when the qrels hold no relevant doc. ``min_grade`` is at least 1.
    """
    _positive(k, "k")
    _positive(min_grade, "min_grade")
    relevant = {doc for doc, grade in _grades(qrels).items() if grade >= min_grade}
    if not relevant:
        return None
    found = relevant.intersection(_ranking(ranked)[:k])
    return len(found) / len(relevant)


def period_precision(ranked: Sequence[str], labels: Mapping[str, str], k: int = 10) -> float:
    """Top-``k`` docs whose label is period evidence (P1, P2 or E), divided by ``k``.

    ``labels`` maps doc ids to ``dating.PERIOD_ORDER`` labels; an unjudged doc
    counts as a miss, and so does a missing rank when fewer than ``k`` docs
    were returned.
    """
    _positive(k, "k")
    if not isinstance(labels, Mapping):
        raise ValueError("labels must map doc ids to period labels")
    for doc, label in labels.items():
        if not isinstance(doc, str) or label not in dating.PERIOD_ORDER:
            raise ValueError(f"labels map doc ids to {dating.PERIOD_ORDER}, got {label!r}")
    hits = sum(1 for doc in _ranking(ranked)[:k] if labels.get(doc) in dating.PERIOD_EVIDENCE)
    return hits / k


def later_as_period(hit_labels: Sequence[str]) -> bool:
    """True when a hit that is not period evidence is ranked above one that is.

    That is the hits-mode ``later_as_period`` mistake: later or undated
    material placed before period evidence. Labels are ``dating.PERIOD_ORDER``
    values, best rank first.
    """
    if isinstance(hit_labels, str | bytes) or not isinstance(hit_labels, Sequence):
        raise ValueError("hit_labels must be a list of period labels")
    seen_other = False
    for label in hit_labels:
        if label not in dating.PERIOD_ORDER:
            raise ValueError(f"a hit label is one of {dating.PERIOD_ORDER}, got {label!r}")
        if label in dating.PERIOD_EVIDENCE:
            if seen_other:
                return True
        else:
            seen_other = True
    return False


def citation_precision(citations: Sequence[Mapping[str, Any]]) -> float | None:
    """Citations with ``valid`` True and ``supports`` True, divided by all citations.

    Each citation is a mapping with ``valid`` (bool) and ``supports`` (bool,
    or None when no judge labelled it). None when there are no citations or
    when any ``supports`` is None.
    """
    if isinstance(citations, str | bytes) or not isinstance(citations, Sequence):
        raise ValueError("citations must be a list of mappings")
    good = 0
    for citation in citations:
        if not isinstance(citation, Mapping):
            raise ValueError("each citation is a mapping with 'valid' and 'supports'")
        valid, supports = citation.get("valid"), citation.get("supports")
        if not isinstance(valid, bool) or not (supports is None or isinstance(supports, bool)):
            raise ValueError("'valid' is a bool and 'supports' a bool or None")
        if supports is None:
            return None
        good += valid and supports
    return None if not citations else good / len(citations)


def unsupported_rate(labels: Sequence[str]) -> float | None:
    """The share of "unsupported" among claim labels; None for an empty list.

    Labels are "supported", "partial" or "unsupported".
    """
    if isinstance(labels, str | bytes) or not isinstance(labels, Sequence):
        raise ValueError("labels must be a list of support labels")
    for label in labels:
        if label not in _SUPPORT_LABELS:
            raise ValueError(f"a support label is one of {_SUPPORT_LABELS}, got {label!r}")
    if not labels:
        return None
    return sum(1 for label in labels if label == "unsupported") / len(labels)


def date_fidelity(n_ok: int, n_all: int) -> float | None:
    """``n_ok / n_all``, or None when ``n_all`` is 0. Both are whole numbers, ``n_ok <= n_all``."""
    for name, value in (("n_ok", n_ok), ("n_all", n_all)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} must be a whole number of at least 0, got {value!r}")
    if n_ok > n_all:
        raise ValueError(f"n_ok ({n_ok}) cannot exceed n_all ({n_all})")
    return None if n_all == 0 else n_ok / n_all


def coverage_honesty(results: Sequence[str]) -> float | None:
    """The share of "pass" among the "pass" and "fail" results; None when there are none.

    "skipped" and "unscored" results are left out.
    """
    if isinstance(results, str | bytes) or not isinstance(results, Sequence):
        raise ValueError("results must be a list of check results")
    for result in results:
        if result not in _RESULTS:
            raise ValueError(f"a check result is one of {_RESULTS}, got {result!r}")
    scored = [result for result in results if result in ("pass", "fail")]
    if not scored:
        return None
    return scored.count("pass") / len(scored)


def _settings(n: object, alpha: object) -> tuple[int, float]:
    count = _positive(n, "n")
    if isinstance(alpha, bool) or not isinstance(alpha, int | float) or not 0 < alpha < 1:
        raise ValueError(f"alpha must be a number between 0 and 1, got {alpha!r}")
    return count, float(alpha)


def _interval(stats: list[float], alpha: float) -> tuple[float, float]:
    """(low, high) percentiles of the statistics, as contract 13.5 defines them."""
    stats.sort()
    last = len(stats) - 1
    return stats[math.floor((alpha / 2) * last)], stats[math.ceil((1 - alpha / 2) * last)]


def bootstrap(
    a: Sequence[float],
    b: Sequence[float] | None = None,
    *,
    n: int = 10000,
    seed: int = 0,
    alpha: float = 0.05,
) -> dict[str, float]:
    """A percentile bootstrap of the mean of ``a``, or of the paired difference ``a - b``.

    With ``b`` None the result is ``{"mean": mean(a), "low", "high"}``; with
    ``b`` (paired by index, same length) it is ``{"diff": mean(a_i - b_i),
    "low", "high"}``. ``n`` resamples with replacement are drawn with
    ``random.Random(seed)``, and over the sorted statistics ``s``,
    ``low = s[floor((alpha/2) * (n-1))]`` and ``high = s[ceil((1 - alpha/2) *
    (n-1))]``. An empty ``a``, unequal lengths, a value that is not a finite
    number, ``n`` below 1 or ``alpha`` outside (0, 1) raise ``ValueError``.
    """
    count, level = _settings(n, alpha)
    if isinstance(a, str | bytes) or not isinstance(a, Sequence):
        raise ValueError("a must be a list of numbers")
    values = [_number(value, "a value") for value in a]
    if not values:
        raise ValueError("bootstrap needs at least one value")
    key = "mean"
    if b is not None:
        if isinstance(b, str | bytes) or not isinstance(b, Sequence):
            raise ValueError("b must be a list of numbers")
        others = [_number(value, "b value") for value in b]
        if len(others) != len(values):
            raise ValueError(f"a and b are paired: {len(values)} values against {len(others)}")
        values = [x - y for x, y in zip(values, others, strict=True)]
        key = "diff"
    size = len(values)
    rng = random.Random(seed)
    indices = range(size)
    stats = [sum(values[i] for i in rng.choices(indices, k=size)) / size for _ in range(count)]
    low, high = _interval(stats, level)
    return {key: sum(values) / size, "low": low, "high": high}


def bootstrap_ratio(
    nums: Sequence[float],
    dens: Sequence[float],
    *,
    n: int = 10000,
    seed: int = 0,
    alpha: float = 0.05,
) -> dict[str, float | None]:
    """A percentile bootstrap of ``sum(nums) / sum(dens)``, resampling item indices.

    ``nums[i]`` and ``dens[i]`` are one item's numerator and denominator (finite,
    denominators at least 0). The result is ``{"value", "low", "high"}``; a
    resample whose denominator is 0 is skipped, and the percentiles are taken
    over the resamples kept, as in ``bootstrap``. Every value is None when
    ``sum(dens)`` is 0 (no data). Unequal lengths and bad numbers raise
    ``ValueError``.
    """
    count, level = _settings(n, alpha)
    for name, seq in (("nums", nums), ("dens", dens)):
        if isinstance(seq, str | bytes) or not isinstance(seq, Sequence):
            raise ValueError(f"{name} must be a list of numbers")
    tops = [_number(value, "a numerator") for value in nums]
    bottoms = [_number(value, "a denominator") for value in dens]
    if len(tops) != len(bottoms):
        raise ValueError(f"nums and dens are paired: {len(tops)} against {len(bottoms)}")
    if any(value < 0 for value in bottoms):
        raise ValueError("a denominator is at least 0")
    total = sum(bottoms)
    if total == 0:
        return {"value": None, "low": None, "high": None}
    size = len(tops)
    rng = random.Random(seed)
    indices = range(size)
    stats: list[float] = []
    for _ in range(count):
        picked = rng.choices(indices, k=size)
        den = sum(bottoms[i] for i in picked)
        if den == 0:
            continue
        stats.append(sum(tops[i] for i in picked) / den)
    value = sum(tops) / total
    if not stats:
        return {"value": value, "low": None, "high": None}
    low, high = _interval(stats, level)
    return {"value": value, "low": low, "high": high}


def report_by_era(
    known_items: Sequence[Mapping[str, Any]], found: Mapping[str, bool]
) -> dict[str, dict[str, float]]:
    """Known items found per era band: ``{era: {"items": n, "found": k, "rate": k / n}}``.

    Only known items with an era count. ``found`` maps a known item's ``id``
    to True when a run found it; a missing id counts as not found. Eras come
    in sorted order.
    """
    if isinstance(known_items, str | bytes) or not isinstance(known_items, Sequence):
        raise ValueError("known_items must be a list of mappings")
    if not isinstance(found, Mapping):
        raise ValueError("found must map known item ids to booleans")
    counts: dict[str, list[int]] = {}
    for known in known_items:
        if not isinstance(known, Mapping):
            raise ValueError("each known item is a mapping")
        era = known.get("era")
        if era is None:
            continue
        if not isinstance(era, str) or not era:
            raise ValueError(f"a known item's era is text, got {era!r}")
        tally = counts.setdefault(era, [0, 0])
        tally[0] += 1
        tally[1] += found.get(known.get("id"), False) is True
    return {
        era: {"items": items, "found": hit, "rate": hit / items}
        for era, (items, hit) in sorted(counts.items())
    }
