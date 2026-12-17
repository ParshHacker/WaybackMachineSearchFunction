"""Render evaluation scores as Markdown, and make the public copy of a scores file (contract 13.7).

``render_report`` turns a scores dict (``run.score_run``) into a Markdown page:
the run facts, a metric table with its intervals, the gate lines, a per-item
table, the unimplemented checks and incomplete items, and a fixed caution
about small samples. The same scores always give the same bytes.

``export_public`` is the copy that may leave the operator's machine: every
Delicious-derived key in ``DELICIOUS_KEYS`` is removed at any depth (Delicious
data is not redistributable), and every mapping goes through
``licences.scrub_identifiers``, so no per-person field survives.
``write_report`` reads a scores file and writes the report, from the public
copy when asked.
"""

from __future__ import annotations

import copy
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pastsearch import licences

__all__ = [
    "DELICIOUS_KEYS",
    "export_public",
    "render_report",
    "write_report",
]

DELICIOUS_KEYS: frozenset[str] = frozenset(
    {"n_users", "evidence_count", "first_bookmarked", "tags", "delicious"}
)

_CAUTION = "40 items is small: treat differences inside the interval as no difference."
_FACT_KEYS: tuple[tuple[str, str], ...] = (
    ("run_id", "Run"),
    ("mode", "Mode"),
    ("snapshot_id", "Snapshot"),
    ("gold_version", "Gold version"),
    ("scored_on", "Scored on"),
)
_GATES: tuple[str, ...] = ("later_as_period_violations", "cap_violations")


def _cell(value: object) -> str:
    """Table cell text: one line, pipes escaped."""
    text = "" if value is None else str(value)
    return " ".join(text.split()).replace("|", "\\|")


def _number(value: object) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, int | float):
        return f"{value:.3f}"
    return _cell(value)


def _interval(metric: Mapping[str, Any]) -> str:
    low, high = metric.get("low"), metric.get("high")
    if low is None or high is None:
        return "n/a"
    return f"{_number(low)} to {_number(high)}"


def render_report(scores: Mapping[str, Any]) -> str:
    """Deterministic Markdown for a scores dict (the shape ``run.score_run`` returns).

    Sections, in order: the run facts; a metric table with value and 95%
    interval (metrics in name order, "n/a" where there is no value); one line
    per gate, "PASS" when its count is 0 and "FAIL" otherwise; a per-item
    table (branch, answer_accuracy, whether incomplete, failed checks); the
    unimplemented checks and the incomplete items; and the sentence "40 items
    is small: treat differences inside the interval as no difference." A
    ``scores`` that is not a mapping raises ``ValueError``.
    """
    if not isinstance(scores, Mapping):
        raise ValueError("scores must be a mapping")
    lines = [f"# Evaluation report: {_cell(scores.get('run_id'))}", ""]
    for key, title in _FACT_KEYS:
        lines.append(f"- {title}: {_cell(scores.get(key))}")
    lines += ["", "## Metrics", "", "| metric | value | 95% interval |", "|---|---|---|"]
    found = scores.get("metrics")
    found = found if isinstance(found, Mapping) else {}
    for name in sorted(found, key=str):
        metric = found[name]
        metric = metric if isinstance(metric, Mapping) else {}
        lines.append(f"| {_cell(name)} | {_number(metric.get('value'))} | {_interval(metric)} |")
    lines += ["", "## Gates", ""]
    gates = scores.get("gates")
    gates = gates if isinstance(gates, Mapping) else {}
    for name in _GATES:
        count = gates.get(name)
        verdict = "PASS" if count == 0 else "FAIL"
        lines.append(f"- {name}: {_cell(count)} {verdict}")
    lines += [
        "",
        "## Items",
        "",
        "| item | branch | answer_accuracy | incomplete | failed checks |",
        "|---|---|---|---|---|",
    ]
    items = scores.get("items")
    items = items if isinstance(items, Mapping) else {}
    for item_id in sorted(items, key=str):
        entry = items[item_id]
        entry = entry if isinstance(entry, Mapping) else {}
        entries = entry.get("checks")
        failed = [
            str(check.get("check"))
            for check in (entries if isinstance(entries, list) else [])
            if isinstance(check, Mapping) and check.get("result") == "fail"
        ]
        lines.append(
            f"| {_cell(item_id)} | {_cell(entry.get('branch'))} "
            f"| {_number(entry.get('answer_accuracy'))} "
            f"| {'yes' if entry.get('incomplete') else 'no'} "
            f"| {_cell(', '.join(failed)) or 'none'} |"
        )
    for title, key in (
        ("Unimplemented checks", "unimplemented_checks"),
        ("Incomplete items", "incomplete_items"),
    ):
        values = scores.get(key)
        names = [str(value) for value in values] if isinstance(values, list) else []
        lines += ["", f"## {title}", "", _cell(", ".join(names)) or "None."]
    lines += ["", _CAUTION, ""]
    return "\n".join(lines)


def _strip(value: object) -> object:
    if isinstance(value, Mapping):
        scrubbed = licences.scrub_identifiers(value)
        return {key: _strip(item) for key, item in scrubbed.items() if key not in DELICIOUS_KEYS}
    if isinstance(value, list | tuple):
        return [_strip(item) for item in value]
    return value


def export_public(scores: Mapping[str, Any]) -> dict[str, Any]:
    """A deep copy of ``scores`` fit to publish.

    Every key in ``DELICIOUS_KEYS`` is removed at any depth, and every mapping
    goes through ``licences.scrub_identifiers`` (per-person keys removed).
    The input is never changed. A ``scores`` that is not a mapping raises
    ``ValueError``.
    """
    if not isinstance(scores, Mapping):
        raise ValueError("scores must be a mapping")
    result = _strip(copy.deepcopy(dict(scores)))
    assert isinstance(result, dict)
    return result


def _local(value: object, what: str) -> Path:
    if not isinstance(value, str | os.PathLike):
        raise ValueError(f"{what} must be a path, got {type(value).__name__}")
    text = os.fspath(value)
    if "://" in text:
        raise ValueError(f"remote inputs are refused: {text[:80]}")
    return Path(text)


def write_report(
    scores_path: str | os.PathLike[str], out_path: str | os.PathLike[str], *, public: bool = False
) -> Path:
    """Read a scores file and write its Markdown report atomically; returns the report path.

    With ``public`` the report is rendered from ``export_public(scores)``. A
    missing or malformed scores file raises ``ValueError``.
    """
    source = _local(scores_path, "the scores path")
    target = _local(out_path, "the report path")
    try:
        scores = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"missing scores file: {source.name}") from None
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError(f"{source.name} is not a JSON scores file") from None
    if not isinstance(scores, dict):
        raise ValueError(f"{source.name} is not a JSON scores file")
    text = render_report(export_public(scores) if public else scores)
    tmp = target.with_name(f"{target.name}.tmp-{os.getpid()}")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()
    return target
