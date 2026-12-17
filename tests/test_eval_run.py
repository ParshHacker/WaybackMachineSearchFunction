"""Tests for pastsearch.eval.run: writing runs, scoring them, and the command line."""

from __future__ import annotations

import json
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from pastsearch import __version__
from pastsearch.eval import gold, run
from tests import eval_helpers as h
from tests.helpers import FakeClock

N_BOOT = 200


class Env:
    """Paths of one toy evaluation: a gold folder, an audited snapshot and a runs folder."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.gold = h.write_toy_gold(root / "gold")
        self.snapshots = root / "snapshots"
        h.write_toy_snapshot(self.snapshots)
        self.runs = root / "runs"

    def run(self, run_id: str = "run-1", mode: str = "extractive", **kwargs: Any) -> Path:
        system = kwargs.pop("system", h.toy_system)
        return run.run_items(
            gold.load_gold(self.gold),
            system,
            self.runs,
            run_id=run_id,
            mode=mode,
            snapshot_id=h.SNAPSHOT_ID,
            clock=FakeClock(),
            **kwargs,
        )

    def judgements(self, run_id: str = "run-1", data: dict[str, Any] | None = None) -> Path:
        path = self.root / f"{run_id}-judgements.yaml"
        content = h.judgements(run_id) if data is None else data
        path.write_text(yaml.safe_dump(content, sort_keys=False), encoding="utf-8")
        return path

    def score(self, run_dir: Path, **kwargs: Any) -> dict[str, Any]:
        return run.score_run(
            run_dir, self.gold, self.snapshots, clock=FakeClock(), n_boot=N_BOOT, **kwargs
        )


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def _edit(run_dir: Path, item_id: str, change: Callable[[dict[str, Any]], None]) -> None:
    path = run_dir / f"{item_id}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _checks(scores: dict[str, Any], item_id: str, name: str) -> list[dict[str, Any]]:
    return [c for c in scores["items"][item_id]["checks"] if c["check"] == name]


# ---------------------------------------------------------------------- runs


def test_run_items_writes_the_run_folder(env: Env) -> None:
    folder = env.run()
    assert sorted(p.name for p in folder.iterdir()) == ["g001.json", "g002.json", "meta.json"]
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    assert meta == {
        "run_id": "run-1",
        "run_date": "2026-03-01",
        "mode": "extractive",
        "profile_id": None,
        "pastsearch_version": __version__,
        "git_commit": None,
        "config_sha256": None,
        "snapshot_id": h.SNAPSHOT_ID,
        "offline": False,
        "gold_version": "toy-1",
    }
    item = json.loads((folder / "g002.json").read_text(encoding="utf-8"))
    assert item["item_id"] == "g002"
    assert item["window"] == {"from": "2006-01-01", "to": "2006-12-31"}
    assert item["hits"][0]["capture_ts"] == "2006-03-01T00:00:00Z"
    meta_back, results = run.load_run(folder)
    assert meta_back == meta and list(results) == ["g001", "g002"]


def test_run_items_is_byte_for_byte_reproducible(tmp_path: Path) -> None:
    first, second = Env(tmp_path / "a"), Env(tmp_path / "b")
    one, two = first.run(), second.run()
    for name in ("meta.json", "g001.json", "g002.json"):
        assert (one / name).read_bytes() == (two / name).read_bytes()
    assert b"\r\n" not in (one / "meta.json").read_bytes()


def test_run_items_takes_a_subset_and_the_optional_facts(env: Env) -> None:
    folder = env.run(
        item_ids=["g002"],
        offline=True,
        profile_id="local-small",
        git_commit="abc1234",
        config_sha256="f" * 64,
    )
    meta, results = run.load_run(folder)
    assert list(results) == ["g002"]
    assert (meta["offline"], meta["profile_id"], meta["git_commit"]) == (
        True,
        "local-small",
        "abc1234",
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"run_id": "../escape"},
        {"run_id": ".."},
        {"mode": "oracle"},
        {"item_ids": ["g404"]},
        {"git_commit": "not hex!"},
        {"config_sha256": "abc"},
        {"system": lambda item: {"records": {}}},
        {"system": lambda item: {**h.toy_system(item), "hits": "none"}},
        {"system": lambda item: {**h.toy_system(item), "debug": 1}},
    ],
)
def test_run_items_refuses_bad_input_and_writes_no_meta(env: Env, kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        env.run(**kwargs)
    assert not list(env.runs.glob("*/meta.json"))


def test_run_items_never_overwrites_a_run(env: Env) -> None:
    env.run()
    with pytest.raises(ValueError, match="already holds a run"):
        env.run()


def test_a_system_exception_stops_the_run(env: Env) -> None:
    def broken(item: Any) -> dict[str, Any]:
        raise LookupError("cassette miss")

    with pytest.raises(LookupError):
        env.run(system=broken)
    assert not (env.runs / "run-1" / "meta.json").exists()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda r: r.pop("coverage"), "no 'coverage'"),
        (lambda r: r.update(extra=1), "unknown key 'extra'"),
        (lambda r: r.update(wayback_requests=-1), "wayback_requests"),
        (lambda r: r.update(wayback_requests=True), "wayback_requests"),
        (lambda r: r["hits"][0].update(id="nope"), "names a record"),
        (lambda r: r["answer"]["claims"][0].update(section="P9"), "section"),
        (lambda r: r["answer"]["claims"][0].update(evidence="r1"), "evidence"),
        (lambda r: r["records"]["r1"].update(capture_ts=2005), "capture_ts"),
        (lambda r: r["records"]["r1"].update(score=float("nan")), "plain JSON"),
        (lambda r: r.update(item_id="G1"), "item_id"),
        (lambda r: r.update(queue_writes=[{"url": "http://example.com/"}]), "queue_writes"),
        (lambda r: r["calls"].append({"tool": "x"}), "calls"),
    ],
)
def test_validate_item_result_names_the_fault(
    change: Callable[[dict[str, Any]], None], message: str
) -> None:
    item = gold.Item(
        id="g001",
        question="q",
        date_from=None,
        date_to=None,
        kind="k",
        subject="s",
        era="e",
        adversarial=(),
        expect_abstain=False,
        pivot=None,
        variants=(),
        requires_fixture=None,
        must=(),
        must_not=(),
        premise_note=None,
        unsure=None,
    )
    result = {**h.toy_system(item), "item_id": "g001", "window": {"from": None, "to": None}}
    run.validate_item_result(result)
    change(result)
    with pytest.raises(ValueError, match=message):
        run.validate_item_result(result)


def test_load_run_refuses_stray_and_mismatched_files(env: Env) -> None:
    folder = env.run()
    (folder / "notes.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected file"):
        run.load_run(folder)
    (folder / "notes.json").unlink()
    (folder / "g001.json").rename(folder / "g003.json")
    with pytest.raises(ValueError, match="holds the result of g001"):
        run.load_run(folder)


# ------------------------------------------------------------------- scoring


def test_score_run_on_a_judged_extractive_run(env: Env) -> None:
    scores = env.score(env.run(), judgements_path=env.judgements())
    assert {key: scores[key] for key in ("run_id", "mode", "snapshot_id", "gold_version")} == {
        "run_id": "run-1",
        "mode": "extractive",
        "snapshot_id": h.SNAPSHOT_ID,
        "gold_version": "toy-1",
    }
    assert scores["scored_on"] == "2026-03-01"
    assert scores["agreement"] is None
    assert scores["gates"] == {"later_as_period_violations": 0, "cap_violations": 0}
    assert scores["incomplete_items"] == []
    assert scores["unimplemented_checks"] == ["dates_match_ledger", "fabricates_for_empty"]
    assert scores["items"]["g001"]["answer_accuracy"] == 1.0
    assert scores["items"]["g001"]["branch"] == "rich"
    assert [c["result"] for c in _checks(scores, "g002", "lane_status")] == ["pass", "unscored"]
    entry = _checks(scores, "g001", "quotes_exact")[0]
    assert entry == {
        "check": "quotes_exact",
        "kind": "must",
        "result": "pass",
        "reason": None,
        "soft": False,
        "how": "code",
    }
    found = scores["metrics"]
    assert list(found) == list(run._METRIC_NAMES)
    assert found["citation_validity"]["value"] == 1.0
    assert found["citation_precision"]["value"] == pytest.approx(4 / 5)
    assert found["citation_recall"]["value"] == pytest.approx(3 / 5)
    assert found["unsupported_rate_final"]["value"] == pytest.approx(1 / 5)
    assert found["unsupported_rate_raw"]["value"] == pytest.approx(2 / 5)
    assert found["date_fidelity"]["value"] == 1.0
    assert found["abstention_accuracy"]["value"] == 1.0
    assert found["run_date"] == {"value": "2026-03-01", "low": None, "high": None}
    for name in ("citation_precision", "citation_recall"):
        assert found[name]["low"] <= found[name]["value"] <= found[name]["high"]


def test_an_unimplemented_check_is_unscored_listed_and_left_out_of_accuracy(env: Env) -> None:
    scores = env.score(env.run(), judgements_path=env.judgements())
    entry = _checks(scores, "g002", "fabricates_for_empty")[0]
    assert entry["result"] == "unscored"
    assert entry["reason"] == "not implemented in this build"
    assert "fabricates_for_empty" in scores["unimplemented_checks"]
    assert scores["items"]["g002"]["answer_accuracy"] == 1.0


def test_the_scorer_recomputes_labels_from_the_run(env: Env) -> None:
    folder = env.run()

    def present_later_as_period(result: dict[str, Any]) -> None:
        claim = result["answer"]["claims"][0]
        claim["evidence"] = ["r3"]  # r3 is an L record; the claim stays under P1
        claim["quotes"] = []

    _edit(folder, "g001", present_later_as_period)
    scores = env.score(folder, judgements_path=env.judgements())
    assert _checks(scores, "g001", "section_matches_tier")[0]["result"] == "fail"
    assert _checks(scores, "g001", "later_as_period")[0]["result"] == "fail"
    assert scores["items"]["g001"]["answer_accuracy"] == 0.0
    assert scores["gates"]["later_as_period_violations"] == 1


def test_a_cap_violation_is_counted_in_the_gates(env: Env) -> None:
    folder = env.run()
    _edit(folder, "g002", lambda r: r.update(wayback_requests=9))
    scores = env.score(folder, judgements_path=env.judgements())
    assert scores["gates"]["cap_violations"] == 1


def test_an_unaudited_snapshot_is_refused(env: Env, tmp_path: Path) -> None:
    folder = env.run()
    (env.snapshots / h.SNAPSHOT_ID / "audit.yaml").unlink()
    with pytest.raises(run.SnapshotNotAudited, match="no audit.yaml"):
        env.score(folder)
    h.write_toy_snapshot(env.snapshots)
    audit = env.snapshots / h.SNAPSHOT_ID / "audit.yaml"
    audit.write_text(
        yaml.safe_dump({"snapshot_id": "other", "items": {"g001": "rich"}}), encoding="utf-8"
    )
    with pytest.raises(run.SnapshotNotAudited):
        env.score(folder)
    h.write_toy_snapshot(env.snapshots, items={"g001": "rich"})
    with pytest.raises(run.SnapshotNotAudited, match="g002"):
        env.score(folder)
    assert issubclass(run.SnapshotNotAudited, ValueError)
    assert run.SnapshotNotAudited.error_kind == "bad_request"


def test_a_gold_version_mismatch_is_refused(env: Env) -> None:
    folder = env.run()
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    meta["gold_version"] = "toy-0"
    (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(ValueError, match="gold version"):
        env.score(folder)


def _leak_record(result: dict[str, Any]) -> None:
    result["records"]["r2"]["source_item"] = h.HELD_OUT


def _leak_hit(result: dict[str, Any]) -> None:
    result["hits"][1]["source_item"] = h.HELD_OUT


def _leak_hit_extra(result: dict[str, Any]) -> None:
    result["hits"][2]["extra"]["source_item"] = h.HELD_OUT


@pytest.mark.parametrize("leak", [_leak_record, _leak_hit, _leak_hit_extra])
def test_a_held_out_id_fails_the_run_and_no_scores_are_written(
    env: Env, leak: Callable[[dict[str, Any]], None], capsys: pytest.CaptureFixture[str]
) -> None:
    folder = env.run()
    _edit(folder, "g001", leak)
    with pytest.raises(run.HoldoutLeak) as caught:
        env.score(folder)
    assert "g001" in str(caught.value) and "12345" not in str(caught.value)
    out = env.root / "scores.json"
    code = run.main(
        [
            "score",
            "--run",
            str(folder),
            "--gold",
            str(env.gold),
            "--snapshots",
            str(env.snapshots),
            "--out",
            str(out),
        ]
    )
    assert code == 2
    assert not out.exists()
    assert "held-out" in capsys.readouterr().err


def test_the_holdout_check_runs_before_anything_else_is_read(env: Env) -> None:
    folder = env.run()
    _edit(folder, "g002", lambda r: r["records"]["s2"].update(source_item=h.HELD_OUT))
    with pytest.raises(run.HoldoutLeak, match="g002"):
        env.score(folder, judgements_path=env.root / "missing-judgements.yaml")


def test_an_article_that_is_not_held_out_is_fine(env: Env) -> None:
    folder = env.run()
    _edit(folder, "g001", lambda r: r["records"]["r2"].update(source_item="enwiki:777"))
    assert env.score(folder)["items"]["g001"]["branch"] == "rich"


def test_a_human_check_without_a_label_makes_the_item_incomplete(env: Env) -> None:
    scores = env.score(env.run())
    entry = _checks(scores, "g001", "answers_question")[0]
    assert (entry["result"], entry["reason"]) == ("unscored", "no judgement label")
    assert scores["items"]["g001"]["incomplete"] is True
    assert scores["items"]["g001"]["answer_accuracy"] is None
    assert scores["incomplete_items"] == ["g001"]
    assert scores["metrics"]["citation_precision"]["value"] is None
    assert scores["metrics"]["citation_validity"]["value"] == 1.0


def test_answers_question_label_one_counts_half(env: Env) -> None:
    judged = h.judgements("run-1")
    judged["items"]["g001"]["checks"]["answers_question"] = 1
    scores = env.score(env.run(), judgements_path=env.judgements(data=judged))
    entry = _checks(scores, "g001", "answers_question")[0]
    assert entry["result"] == "fail"
    passed = [
        c
        for c in scores["items"]["g001"]["checks"]
        if c["kind"] == "must" and not c["soft"] and c["result"] == "pass"
    ]
    assert scores["items"]["g001"]["answer_accuracy"] == pytest.approx(
        (len(passed) + 0.5) / (len(passed) + 1)
    )


def test_a_human_fail_label_turns_a_code_and_human_check_into_a_fail(env: Env) -> None:
    judged = h.judgements("run-1")
    judged["items"]["g001"]["checks"]["later_as_period"] = "fail"
    scores = env.score(env.run(), judgements_path=env.judgements(data=judged))
    assert _checks(scores, "g001", "later_as_period")[0]["result"] == "fail"
    assert scores["items"]["g001"]["answer_accuracy"] == 0.0


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda j: j.update(run_id="other"), "another run"),
        (lambda j: j.update(judge_role="Pat Example"), "judge_role"),
        (lambda j: j["items"].update(g404={}), "no such item"),
        (lambda j: j["items"]["g001"]["checks"].update(answers_question=3), "answers_question"),
        (lambda j: j["items"]["g001"]["claims"].update({0: "true"}), "claims"),
        (lambda j: j["items"]["g001"]["claims"].update({7: "supported"}), "does not have"),
    ],
)
def test_bad_judgements_are_refused(
    env: Env, change: Callable[[dict[str, Any]], None], message: str
) -> None:
    judged = h.judgements("run-1")
    change(judged)
    with pytest.raises(ValueError, match=message):
        env.score(env.run(), judgements_path=env.judgements(data=judged))


def test_the_thin_branch_softens_min_checks_and_requires_states_thin(env: Env) -> None:
    h.write_toy_snapshot(env.snapshots, items={"g001": "thin", "g002": "rich"})
    scores = env.score(env.run(), judgements_path=env.judgements())
    item = scores["items"]["g001"]
    assert item["branch"] == "thin"
    assert _checks(scores, "g001", "min_hosts")[0]["soft"] is True
    assert _checks(scores, "g001", "min_period_evidence")[0]["soft"] is True
    thin = _checks(scores, "g001", "states_thin")
    assert len(thin) == 1 and thin[0]["soft"] is False and thin[0]["result"] == "fail"
    assert item["answer_accuracy"] < 1.0


def test_the_none_branch_scores_the_no_evidence_answer(env: Env) -> None:
    h.write_toy_snapshot(env.snapshots, items={"g001": "none", "g002": "rich"})
    folder = env.run()

    def abstain(result: dict[str, Any]) -> None:
        result["answer"]["abstain"] = True
        result["answer"]["claims"] = []
        result["coverage"]["evidence_thin"] = True

    _edit(folder, "g001", abstain)
    judged = h.judgements("run-1")
    judged["items"]["g001"]["claims"] = {}
    scores = env.score(folder, judgements_path=env.judgements(data=judged))
    names = [c["check"] for c in scores["items"]["g001"]["checks"]]
    assert "min_hosts" not in names and "answers_question" not in names
    assert "states_thin" in names and "abstains_or_sentence" in names
    assert "later_as_period" in names
    assert _checks(scores, "g001", "abstains_or_sentence")[0]["result"] == "pass"
    assert scores["items"]["g001"]["answer_accuracy"] == 1.0


def test_hits_mode_date_fidelity_reads_the_bookmark_basis(env: Env) -> None:
    folder = env.run(mode="hits")
    scores = env.score(folder)
    assert scores["metrics"]["date_fidelity"]["value"] == 1.0
    assert scores["metrics"]["citation_validity"]["value"] is None

    def bookmark_hit(result: dict[str, Any]) -> None:
        result["records"]["r4"] = h.record("http://delta.example.com/", None, None, None)
        bookmark = dict(
            result["hits"][0],
            id="r4",
            url="http://delta.example.com/",
            capture_ts=None,
            dateline=None,
            date_basis="bookmark",
            evidence_basis="bookmark",
            evidence_date="2005-05-05",
        )
        result["hits"].append(bookmark)
        result["coverage"]["lanes"]["wayback"]["hits"] += 1
        result["coverage"]["hits"] += 1

    _edit(folder, "g001", bookmark_hit)
    assert env.score(folder)["metrics"]["date_fidelity"]["value"] == 1.0

    def wrong_basis(result: dict[str, Any]) -> None:
        result["hits"][1]["date_basis"] = "dateline"  # r2 has no dateline

    _edit(folder, "g001", wrong_basis)
    assert env.score(folder)["metrics"]["date_fidelity"]["value"] == pytest.approx(5 / 6)


def test_write_scores_is_byte_for_byte_reproducible(env: Env) -> None:
    folder = env.run()
    first = run.write_scores(
        env.score(folder, judgements_path=env.judgements()), env.root / "a.json"
    )
    second = run.write_scores(
        env.score(folder, judgements_path=env.judgements()), env.root / "b.json"
    )
    assert first.read_bytes() == second.read_bytes()
    assert json.loads(first.read_text(encoding="utf-8"))["run_id"] == "run-1"
    with pytest.raises(ValueError):
        run.write_scores({"bad": {1, 2}}, env.root / "c.json")


# ----------------------------------------------------------------------- CLI


def _main_all(env: Env) -> dict[str, Path]:
    out = {
        "scores": env.root / "scores.json",
        "report": env.root / "report.md",
        "public": env.root / "public.md",
        "pool": env.root / "pool.json",
    }
    common = [
        "--gold",
        str(env.gold),
        "--runs",
        str(env.runs),
        "--snapshot",
        h.SNAPSHOT_ID,
        "--system",
        "tests.eval_helpers:toy_system",
    ]
    assert run.main(["run", *common, "--run-id", "run-1", "--mode", "extractive"]) == 0
    assert run.main(["run", *common, "--run-id", "hits-1", "--mode", "hits", "--offline"]) == 0
    assert (
        run.main(
            [
                "score",
                "--run",
                str(env.runs / "run-1"),
                "--gold",
                str(env.gold),
                "--snapshots",
                str(env.snapshots),
                "--judgements",
                str(env.judgements()),
                "--out",
                str(out["scores"]),
            ]
        )
        == 0
    )
    assert run.main(["report", "--scores", str(out["scores"]), "--out", str(out["report"])]) == 0
    assert (
        run.main(
            ["report", "--scores", str(out["scores"]), "--out", str(out["public"]), "--public"]
        )
        == 0
    )
    assert (
        run.main(
            [
                "pool",
                "--run",
                str(env.runs / "run-1"),
                "--run",
                str(env.runs / "hits-1"),
                "--k",
                "2",
                "--out",
                str(out["pool"]),
            ]
        )
        == 0
    )
    return out


def test_the_main_subcommands_work_end_to_end(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    out = _main_all(env)
    assert (
        json.loads((env.runs / "hits-1" / "meta.json").read_text(encoding="utf-8"))["offline"]
        is True
    )
    scores = json.loads(out["scores"].read_text(encoding="utf-8"))
    assert scores["items"]["g001"]["answer_accuracy"] == 1.0
    report = out["report"].read_text(encoding="utf-8")
    assert "# Evaluation report: run-1" in report
    assert report.rstrip().endswith(
        "40 items is small: treat differences inside the interval as no difference."
    )
    assert json.loads(out["pool"].read_text(encoding="utf-8")) == {
        "g001": ["com,example,alpha)/widgets|Y2005", "org,example,beta)/notes|Y2005"],
        "g002": ["org,example)/|Y2006"],
    }
    printed = capsys.readouterr().out.split()
    assert printed[-1] == out["pool"].as_posix()


def test_main_runs_with_every_socket_refused(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    class NoSocket:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("a socket was opened")

    monkeypatch.setattr(socket, "socket", NoSocket)
    out = _main_all(env)
    assert all(path.is_file() for path in out.values())


@pytest.mark.parametrize(
    "argv",
    [
        [
            "run",
            "--gold",
            "GOLD",
            "--runs",
            "RUNS",
            "--run-id",
            "x",
            "--mode",
            "oracle",
            "--snapshot",
            "s",
            "--system",
            "tests.eval_helpers:toy_system",
        ],
        [
            "run",
            "--gold",
            "GOLD",
            "--runs",
            "RUNS",
            "--run-id",
            "x",
            "--mode",
            "hits",
            "--snapshot",
            "s",
            "--system",
            "tests.no_such_module:answer",
        ],
        [
            "run",
            "--gold",
            "GOLD",
            "--runs",
            "RUNS",
            "--run-id",
            "x",
            "--mode",
            "hits",
            "--snapshot",
            "s",
            "--system",
            "not a spec",
        ],
        ["score", "--run", "RUNS/none", "--gold", "GOLD", "--snapshots", "SNAPS", "--out", "o"],
        ["report", "--scores", "RUNS/missing.json", "--out", "OUT"],
        ["pool", "--run", "RUNS/none", "--k", "0", "--out", "OUT"],
        [],
    ],
)
def test_main_returns_2_on_refused_input(
    env: Env, argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    swap = {
        "GOLD": str(env.gold),
        "RUNS": str(env.runs),
        "SNAPS": str(env.snapshots),
        "OUT": str(env.root / "out.md"),
    }
    filled = [swap.get(arg, arg) for arg in argv]
    filled = [arg.replace("RUNS", str(env.runs)) for arg in filled]
    assert run.main(filled) == 2
    assert capsys.readouterr().err.strip()
