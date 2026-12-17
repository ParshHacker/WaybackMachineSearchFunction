"""Tests for pastsearch.eval.report: the Markdown report and the public export of scores."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from pastsearch.eval import report


def _scores() -> dict[str, Any]:
    return {
        "run_id": "run-1",
        "mode": "extractive",
        "snapshot_id": "snap-1",
        "gold_version": "toy-1",
        "scored_on": "2026-12-15",
        "items": {
            "g002": {
                "branch": "thin",
                "checks": [
                    {
                        "check": "states_thin",
                        "kind": "must",
                        "result": "fail",
                        "reason": "neither | nor",
                        "soft": False,
                        "how": "code+human",
                    },
                    {
                        "check": "min_hosts",
                        "kind": "must",
                        "result": "pass",
                        "reason": None,
                        "soft": True,
                        "how": "code",
                    },
                ],
                "incomplete": False,
                "answer_accuracy": 0.5,
            },
            "g001": {
                "branch": "rich",
                "checks": [],
                "incomplete": True,
                "answer_accuracy": None,
            },
        },
        "metrics": {
            "answer_accuracy": {"value": 0.5, "low": 0.25, "high": 0.75},
            "citation_precision": {"value": None, "low": None, "high": None},
            "run_date": {"value": "2026-12-14", "low": None, "high": None},
        },
        "gates": {"later_as_period_violations": 0, "cap_violations": 2},
        "unimplemented_checks": ["dates_match_ledger", "memory_answer"],
        "incomplete_items": ["g001"],
        "agreement": None,
    }


def test_render_report_holds_every_section_in_order() -> None:
    text = report.render_report(_scores())
    order = [
        "# Evaluation report: run-1",
        "- Mode: extractive",
        "## Metrics",
        "## Gates",
        "## Items",
        "## Unimplemented checks",
        "## Incomplete items",
    ]
    positions = [text.index(part) for part in order]
    assert positions == sorted(positions)
    assert "| answer_accuracy | 0.500 | 0.250 to 0.750 |" in text
    assert "| citation_precision | n/a | n/a |" in text
    assert "| run_date | 2026-12-14 | n/a |" in text
    assert "- later_as_period_violations: 0 PASS" in text
    assert "- cap_violations: 2 FAIL" in text
    assert "| g001 | rich | n/a | yes | none |" in text
    assert "| g002 | thin | 0.500 | no | states_thin |" in text
    assert text.index("| g001 |") < text.index("| g002 |")
    assert "dates_match_ledger, memory_answer" in text
    assert text.endswith(
        "40 items is small: treat differences inside the interval as no difference.\n"
    )
    assert chr(0x2014) not in text


def test_render_report_is_deterministic_and_escapes_table_cells() -> None:
    scores = _scores()
    scores["items"]["g003|x"] = {
        "branch": "rich\nmore",
        "checks": [],
        "incomplete": False,
        "answer_accuracy": 1.0,
    }
    first = report.render_report(scores)
    assert first == report.render_report(copy.deepcopy(scores))
    assert "| g003\\|x | rich more |" in first


def test_a_missing_gate_count_is_a_fail() -> None:
    scores = _scores()
    del scores["gates"]["cap_violations"]
    assert "- cap_violations:  FAIL" in report.render_report(scores)


def test_export_public_removes_delicious_counts_at_any_depth() -> None:
    scores = _scores()
    scores["n_users"] = 4
    scores["items"]["g002"]["evidence_count"] = 12
    scores["items"]["g002"]["checks"][0]["n_users"] = 3
    scores["items"]["g002"]["detail"] = [
        {"evidence_count": 1, "first_bookmarked": "2005", "tags": ["a"], "kept": True}
    ]
    scores["items"]["g002"]["author"] = "someone"
    original = copy.deepcopy(scores)
    public = report.export_public(scores)
    text = json.dumps(public)
    for key in ("n_users", "evidence_count", "first_bookmarked", "tags", "author"):
        assert f'"{key}"' not in text
    assert public["items"]["g002"]["detail"] == [{"kept": True}]
    assert public["items"]["g002"]["checks"][0]["check"] == "states_thin"
    assert public["metrics"] == original["metrics"]
    assert scores == original


def test_write_report_writes_the_same_bytes_and_can_use_the_public_copy(tmp_path: Path) -> None:
    scores = _scores()
    scores["items"]["g002"]["checks"][0]["check"] = "states_thin"
    scores["items"]["g002"]["n_users"] = 99
    source = tmp_path / "scores.json"
    source.write_text(json.dumps(scores), encoding="utf-8")
    first = report.write_report(source, tmp_path / "a.md")
    second = report.write_report(source, tmp_path / "b.md")
    assert first.read_bytes() == second.read_bytes()
    assert b"\r\n" not in first.read_bytes()
    public = report.write_report(source, tmp_path / "p.md", public=True)
    assert public.read_text(encoding="utf-8") == report.render_report(report.export_public(scores))


def test_write_report_refuses_a_missing_or_broken_scores_file(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="missing"):
        report.write_report(tmp_path / "none.json", tmp_path / "r.md")
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError):
        report.write_report(broken, tmp_path / "r.md")
    with pytest.raises(ValueError):
        report.render_report(["not", "scores"])  # type: ignore[arg-type]
