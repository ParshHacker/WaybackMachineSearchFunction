"""Write evaluation runs and score them (contract 13.3 and 13.7); ``python -m pastsearch.eval.run``.

A run is one system configuration answering gold items against one frozen
snapshot. ``run_items`` calls the system once per item and writes the run
folder ``<runs>/<run_id>/``: ``<item_id>.json`` per item and ``meta.json``
last. ``score_run`` reads a run folder, the gold folder and the snapshot's
``audit.yaml`` and ``texts.jsonl``, refuses an unaudited snapshot
(``SnapshotNotAudited``) and any run that cites a held-out Wikipedia article
(``HoldoutLeak``, raised before anything is scored), applies the audit branch
of every item, runs every check, merges the judgements and computes the
metrics with bootstrap intervals. ``write_scores`` writes the result.

The command line::

    python -m pastsearch.eval.run run --gold DIR --system MODULE:FUNC --runs DIR \\
        --run-id ID --mode M --snapshot ID [--offline]
    python -m pastsearch.eval.run score --run DIR --gold DIR --snapshots DIR \\
        [--judgements FILE] --out FILE
    python -m pastsearch.eval.run report --scores FILE --out FILE [--public]
    python -m pastsearch.eval.run pool --run DIR [--run DIR ...] --k N --out FILE

``main`` returns 0, or 2 with the message on stderr when the input is
refused (``ValueError``). Scoring never makes a network call; the system under
test is the caller's code.
"""

from __future__ import annotations

import argparse
import importlib
import json
import math
import os
import re
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from pastsearch import __version__, coverage, dating, models, util
from pastsearch.eval import checks, gold, metrics, report
from pastsearch.eval.gold import Gold, Item

__all__ = [
    "MODES",
    "HoldoutLeak",
    "SnapshotNotAudited",
    "load_run",
    "main",
    "run_items",
    "score_run",
    "validate_item_result",
    "write_scores",
]

MODES: tuple[str, ...] = ("hits", "extractive", "librarian")


class SnapshotNotAudited(ValueError):
    """The run's snapshot has no audit, another snapshot's audit, or no audit value for an item."""

    error_kind = "bad_request"


class HoldoutLeak(ValueError):
    """A run cites a held-out Wikipedia article; the message names the item, never the article."""

    error_kind = "bad_request"


_ANSWER_MODES = ("extractive", "librarian")
_RUN_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_ITEM_ID_RE = re.compile(r"g[0-9]{3}")
_HEX_RE = re.compile(r"[0-9a-f]+")
_ROLE_RE = re.compile(r"[a-z][a-z0-9 _-]{0,39}")
_SYSTEM_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_]*")
_META_KEYS: tuple[str, ...] = (
    "run_id",
    "run_date",
    "mode",
    "profile_id",
    "pastsearch_version",
    "git_commit",
    "config_sha256",
    "snapshot_id",
    "offline",
    "gold_version",
)
_RESULT_KEYS: tuple[str, ...] = (
    "item_id",
    "window",
    "calls",
    "records",
    "hits",
    "answer",
    "raw_answer",
    "coverage",
    "wayback_requests",
    "queue_writes",
)
_RECORD_TEXT_KEYS: tuple[str, ...] = (
    "capture_ts",
    "dateline",
    "digest",
    "source_item",
    "urlkey",
    "title",
)
_ANSWER_KEYS = frozenset({"abstain", "premise_flag", "opening", "claims"})
_CLAIM_KEYS = frozenset({"text", "section", "evidence", "quotes"})
_AUDIT_KEYS = frozenset({"snapshot_id", "audited_on", "items"})
_BRANCHES: tuple[str, ...] = ("rich", "thin", "none")
_JUDGEMENT_KEYS = frozenset({"run_id", "judge_role", "date", "items"})
_JUDGED_ITEM_KEYS = frozenset({"checks", "claims", "raw_claims", "second_judge"})
_SECOND_JUDGE_KEYS = frozenset({"checks", "claims"})
_SUPPORT_LABELS: tuple[str, ...] = ("supported", "partial", "unsupported")
_NUMERIC_CHECK = "answers_question"
_COMBINED = "abstains_or_sentence"
_NOT_IMPLEMENTED = "not implemented in this build"
_HONESTY_CHECKS = frozenset(
    {
        "coverage_block_present",
        "coverage_matches_ledger",
        "lane_status",
        "states_thin",
        "window_future_flagged",
    }
)
_METRIC_NAMES: tuple[str, ...] = (
    "answer_accuracy",
    "strict_pass_rate",
    "citation_validity",
    "citation_precision",
    "citation_recall",
    "unsupported_rate_final",
    "unsupported_rate_raw",
    "date_fidelity",
    "coverage_honesty",
    "abstention_accuracy",
    "run_date",
)


# ------------------------------------------------------------------- files


def _path(value: object, what: str) -> Path:
    if not isinstance(value, str | os.PathLike):
        raise ValueError(f"{what} must be a path, got {type(value).__name__}")
    text = os.fspath(value)
    if "://" in text:
        raise ValueError(f"remote inputs are refused: {text[:80]}")
    return Path(text)


def _folder(value: object, what: str) -> Path:
    path = _path(value, what)
    if not path.is_dir():
        raise ValueError(f"{what} does not exist: {path.name}")
    return path


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ValueError(f"missing file: {path.name}") from None
    except UnicodeDecodeError:
        raise ValueError(f"{path.name} is not UTF-8 text") from None


def _read_json(path: Path) -> Any:
    try:
        return json.loads(_read_text(path))
    except json.JSONDecodeError:
        raise ValueError(f"{path.name} is not valid JSON") from None


def _read_yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(_read_text(path))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        raise ValueError(f"{path.name} is not valid YAML{where}") from None


def _document(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"


def _write_atomic(path: Path, text: str) -> None:
    """Write ``text`` to a temporary file next to ``path`` and move it into place."""
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _day(clock: Callable[[], float]) -> str:
    """The UTC day of a clock reading (Unix seconds), as "YYYY-MM-DD" (contract 3.2)."""
    now = clock()
    if isinstance(now, bool) or not isinstance(now, int | float) or not math.isfinite(now):
        raise ValueError(f"the clock must give Unix seconds, got {now!r}")
    iso = util.to_iso(datetime.fromtimestamp(now, UTC))
    if iso is None:
        raise ValueError("the clock reading is not a date")
    return iso[:10]


def _run_id(value: object, what: str) -> str:
    if not isinstance(value, str) or not _RUN_ID_RE.fullmatch(value) or value in (".", ".."):
        raise ValueError(f"{what} must match ^[A-Za-z0-9._-]{{1,64}}$, got {value!r}")
    return value


# ---------------------------------------------------------------- validation


def _text_or_none(value: object, where: str) -> None:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{where} must be text or null")


def _whole(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{where} must be a whole number of at least 0")
    return value


def _check_answer(answer: object, where: str) -> None:
    if answer is None:
        return
    if not isinstance(answer, Mapping):
        raise ValueError(f"{where} must be an object or null")
    extra = sorted(set(answer) - _ANSWER_KEYS)
    if extra:
        raise ValueError(f"{where}: unknown key {extra[0]!r}")
    for key in ("abstain", "claims"):
        if key not in answer:
            raise ValueError(f"{where}: missing key {key!r}")
    if not isinstance(answer["abstain"], bool):
        raise ValueError(f"{where}.abstain must be true or false")
    flag = answer.get("premise_flag")
    if flag is not None and not isinstance(flag, bool):
        raise ValueError(f"{where}.premise_flag must be true, false or null")
    _text_or_none(answer.get("opening"), f"{where}.opening")
    claims = answer["claims"]
    if not isinstance(claims, list):
        raise ValueError(f"{where}.claims must be a list")
    for index, claim in enumerate(claims):
        at = f"{where}.claims[{index}]"
        if not isinstance(claim, Mapping):
            raise ValueError(f"{at} must be an object")
        extra = sorted(set(claim) - _CLAIM_KEYS)
        if extra:
            raise ValueError(f"{at}: unknown key {extra[0]!r}")
        for key in ("text", "section", "evidence"):
            if key not in claim:
                raise ValueError(f"{at}: missing key {key!r}")
        if not isinstance(claim["text"], str):
            raise ValueError(f"{at}.text must be text")
        if claim["section"] not in dating.PERIOD_ORDER:
            raise ValueError(f"{at}.section must be one of {dating.PERIOD_ORDER}")
        evidence = claim["evidence"]
        if not isinstance(evidence, list) or not all(isinstance(e, str) for e in evidence):
            raise ValueError(f"{at}.evidence must be a list of record ids")
        quotes = claim.get("quotes", [])
        if not isinstance(quotes, list):
            raise ValueError(f"{at}.quotes must be a list")
        for number, quote in enumerate(quotes):
            if (
                not isinstance(quote, Mapping)
                or set(quote) != {"evidence", "text"}
                or not isinstance(quote["evidence"], str)
                or not isinstance(quote["text"], str)
            ):
                raise ValueError(f"{at}.quotes[{number}] must be {{evidence, text}} text")


def validate_item_result(result: Mapping[str, Any]) -> None:
    """Check one ``<item_id>.json`` dict against contract 13.3; ``ValueError`` names the fault.

    Every key of the format must be present and no other: ``item_id`` (g000
    to g999), ``window`` ({from, to}), ``calls`` ([{tool, args, result_ids}]),
    ``records`` ({id: {url, ...}}, with capture_ts, dateline, digest,
    source_item, urlkey and title text or null, date_basis and source text
    when present), ``hits`` (each with an "id" that is a key of records),
    ``answer`` and ``raw_answer`` (null or {abstain, premise_flag, opening,
    claims}; a claim's section is a ``dating.PERIOD_ORDER`` label),
    ``coverage`` (an object or null), ``wayback_requests`` (a whole number)
    and ``queue_writes`` ([{url, depth}]). The whole dict must be plain JSON.
    """
    if not isinstance(result, Mapping):
        raise ValueError("an item result must be an object")
    for key in _RESULT_KEYS:
        if key not in result:
            raise ValueError(f"the item result has no {key!r}")
    extra = sorted(str(key) for key in result if key not in _RESULT_KEYS)
    if extra:
        raise ValueError(f"the item result has the unknown key {extra[0]!r}")
    try:
        json.dumps(result, allow_nan=False)
    except (TypeError, ValueError):
        raise ValueError("the item result must hold plain JSON values only") from None
    item_id = result["item_id"]
    if not isinstance(item_id, str) or not _ITEM_ID_RE.fullmatch(item_id):
        raise ValueError(f"item_id must match g000 to g999, got {item_id!r}")
    window = result["window"]
    if not isinstance(window, Mapping) or set(window) != {"from", "to"}:
        raise ValueError(f"{item_id}: window must be {{from, to}}")
    _text_or_none(window["from"], f"{item_id}: window.from")
    _text_or_none(window["to"], f"{item_id}: window.to")
    calls = result["calls"]
    if not isinstance(calls, list):
        raise ValueError(f"{item_id}: calls must be a list")
    for index, call in enumerate(calls):
        at = f"{item_id}: calls[{index}]"
        if not isinstance(call, Mapping) or set(call) != {"tool", "args", "result_ids"}:
            raise ValueError(f"{at} must be {{tool, args, result_ids}}")
        if not isinstance(call["tool"], str) or not call["tool"].strip():
            raise ValueError(f"{at}.tool must be text")
        if not isinstance(call["args"], Mapping):
            raise ValueError(f"{at}.args must be an object")
        ids = call["result_ids"]
        if not isinstance(ids, list) or any(
            isinstance(i, bool) or not isinstance(i, str | int) for i in ids
        ):
            raise ValueError(f"{at}.result_ids must be a list of ids")
    records = result["records"]
    if not isinstance(records, Mapping):
        raise ValueError(f"{item_id}: records must be an object")
    for record_id, record in records.items():
        at = f"{item_id}: records[{record_id!r}]"
        if not isinstance(record_id, str) or not record_id:
            raise ValueError(f"{item_id}: a record id must be text")
        if not isinstance(record, Mapping):
            raise ValueError(f"{at} must be an object")
        if not isinstance(record.get("url"), str) or not record["url"]:
            raise ValueError(f"{at}.url must be text")
        for key in _RECORD_TEXT_KEYS:
            if key in record:
                _text_or_none(record[key], f"{at}.{key}")
        for key in ("date_basis", "source"):
            if key in record and not isinstance(record[key], str):
                raise ValueError(f"{at}.{key} must be text")
    hits = result["hits"]
    if not isinstance(hits, list):
        raise ValueError(f"{item_id}: hits must be a list")
    for index, hit in enumerate(hits):
        if not isinstance(hit, Mapping) or not isinstance(hit.get("id"), str):
            raise ValueError(f"{item_id}: hits[{index}] must be an object with an id")
        if hit["id"] not in records:
            raise ValueError(f"{item_id}: hits[{index}] names a record that records lacks")
    _check_answer(result["answer"], f"{item_id}: answer")
    _check_answer(result["raw_answer"], f"{item_id}: raw_answer")
    if result["coverage"] is not None and not isinstance(result["coverage"], Mapping):
        raise ValueError(f"{item_id}: coverage must be an object or null")
    _whole(result["wayback_requests"], f"{item_id}: wayback_requests")
    writes = result["queue_writes"]
    if not isinstance(writes, list):
        raise ValueError(f"{item_id}: queue_writes must be a list")
    for index, write in enumerate(writes):
        at = f"{item_id}: queue_writes[{index}]"
        if not isinstance(write, Mapping) or set(write) != {"url", "depth"}:
            raise ValueError(f"{at} must be {{url, depth}}")
        if not isinstance(write["url"], str):
            raise ValueError(f"{at}.url must be text")
        _whole(write["depth"], f"{at}.depth")


def _check_meta(meta: object) -> dict[str, Any]:
    if not isinstance(meta, dict):
        raise ValueError("meta.json must be an object")
    missing = [key for key in _META_KEYS if key not in meta]
    if missing:
        raise ValueError(f"meta.json has no {missing[0]!r}")
    extra = sorted(str(key) for key in meta if key not in _META_KEYS)
    if extra:
        raise ValueError(f"meta.json has the unknown key {extra[0]!r}")
    _run_id(meta["run_id"], "meta.json run_id")
    _run_id(meta["snapshot_id"], "meta.json snapshot_id")
    if meta["mode"] not in MODES:
        raise ValueError(f"meta.json mode must be one of {MODES}")
    run_date = meta["run_date"]
    if not isinstance(run_date, str) or util.parse_date(run_date) is None:
        raise ValueError("meta.json run_date must be a YYYY-MM-DD date")
    for key in ("profile_id", "git_commit", "config_sha256"):
        _text_or_none(meta[key], f"meta.json {key}")
    for key in ("pastsearch_version", "gold_version"):
        if not isinstance(meta[key], str) or not meta[key]:
            raise ValueError(f"meta.json {key} must be text")
    if not isinstance(meta["offline"], bool):
        raise ValueError("meta.json offline must be true or false")
    return meta


# -------------------------------------------------------------------- runs


def run_items(
    gold: Gold,
    system: Callable[[Item], Mapping[str, Any]],
    runs_dir: str | os.PathLike[str],
    *,
    run_id: str,
    mode: str,
    snapshot_id: str,
    offline: bool = False,
    profile_id: str | None = None,
    git_commit: str | None = None,
    config_sha256: str | None = None,
    item_ids: Iterable[str] | None = None,
    clock: Callable[[], float] = time.time,
) -> Path:
    """Run ``system`` on gold items and write the run folder ``<runs_dir>/<run_id>/``.

    ``system(item)`` returns the item's result (contract 13.3) without
    ``item_id`` and ``window``, which are added here before the result is
    checked with ``validate_item_result``. Items run in gold order, or in the
    order of ``item_ids``. Each ``<item_id>.json`` is written as it finishes
    and ``meta.json`` last, so a folder with meta.json holds a complete run.
    ``run_date`` is the UTC day of ``clock()``; ``gold_version`` is
    ``gold.version``. Returns the run folder.

    Raises ``ValueError`` for a bad run id, snapshot id or mode, an unknown
    item id, a ``git_commit`` that is not hex, a ``config_sha256`` that is not
    64 hex digits, a result that fails validation, and a run folder that
    already holds a run (runs are never overwritten). Exceptions from the
    system itself (a cassette miss, say) propagate and stop the run.
    """
    if not isinstance(gold, Gold):
        raise ValueError("gold must be a loaded Gold")
    if not callable(system):
        raise ValueError("system must be callable")
    _run_id(run_id, "run_id")
    _run_id(snapshot_id, "snapshot_id")
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")
    if not isinstance(offline, bool):
        raise ValueError("offline must be True or False")
    if profile_id is not None and (not isinstance(profile_id, str) or not profile_id.strip()):
        raise ValueError("profile_id must be non-empty text or None")
    if git_commit is not None and (
        not isinstance(git_commit, str)
        or not 7 <= len(git_commit) <= 64
        or not _HEX_RE.fullmatch(git_commit)
    ):
        raise ValueError("git_commit must be 7 to 64 lower-case hex digits or None")
    if config_sha256 is not None and (
        not isinstance(config_sha256, str)
        or len(config_sha256) != 64
        or not _HEX_RE.fullmatch(config_sha256)
    ):
        raise ValueError("config_sha256 must be 64 lower-case hex digits or None")
    if item_ids is None:
        items = list(gold.items)
    else:
        if isinstance(item_ids, str):
            raise ValueError("item_ids must be a list of item ids, not one string")
        items = [gold.item(item_id) for item_id in item_ids]
    folder = _path(runs_dir, "runs_dir") / run_id
    if (folder / "meta.json").exists():
        raise ValueError(f"the run folder already holds a run: {run_id}")
    run_date = _day(clock)
    folder.mkdir(parents=True, exist_ok=True)
    for item in items:
        answer = system(item)
        if not isinstance(answer, Mapping):
            raise ValueError(f"the system returned no object for {item.id}")
        data = dict(answer)
        data["item_id"] = item.id
        data["window"] = {"from": item.date_from, "to": item.date_to}
        try:
            plain = json.loads(json.dumps(data, allow_nan=False))
        except (TypeError, ValueError):
            raise ValueError(f"the result for {item.id} is not plain JSON") from None
        validate_item_result(plain)
        _write_atomic(folder / f"{item.id}.json", _document(plain))
    meta = {
        "run_id": run_id,
        "run_date": run_date,
        "mode": mode,
        "profile_id": profile_id,
        "pastsearch_version": __version__,
        "git_commit": git_commit,
        "config_sha256": config_sha256,
        "snapshot_id": snapshot_id,
        "offline": offline,
        "gold_version": gold.version,
    }
    _write_atomic(folder / "meta.json", _document(meta))
    return folder


def load_run(
    run_dir: str | os.PathLike[str],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Read a run folder: ``(meta, {item_id: result})``, items in sorted order.

    meta.json and every ``<item_id>.json`` are checked (``validate_item_result``),
    and each file's item_id must match its name. Any other ``.json`` file in
    the folder, a missing meta.json, or a malformed file raises ``ValueError``.
    """
    folder = _folder(run_dir, "the run folder")
    meta = _check_meta(_read_json(folder / "meta.json"))
    results: dict[str, dict[str, Any]] = {}
    for path in sorted(folder.glob("*.json")):
        if path.name == "meta.json":
            continue
        if not _ITEM_ID_RE.fullmatch(path.stem):
            raise ValueError(f"the run folder holds an unexpected file: {path.name}")
        result = _read_json(path)
        validate_item_result(result)
        if result["item_id"] != path.stem:
            raise ValueError(f"{path.name} holds the result of {result['item_id']}")
        results[path.stem] = result
    return meta, results


# ------------------------------------------------------------------ snapshot


def _load_snapshot(
    snapshots_dir: str | os.PathLike[str], snapshot_id: str, item_ids: Iterable[str]
) -> tuple[dict[str, str], dict[str, str]]:
    """(item_id -> branch, digest -> stored text) of an audited snapshot."""
    folder = _path(snapshots_dir, "snapshots_dir") / snapshot_id
    audit_path = folder / "audit.yaml"
    if not audit_path.is_file():
        raise SnapshotNotAudited(f"snapshot {snapshot_id} has no audit.yaml")
    audit = _read_yaml(audit_path)
    if not isinstance(audit, Mapping):
        raise ValueError("audit.yaml must be a mapping")
    extra = sorted(str(key) for key in audit if key not in _AUDIT_KEYS)
    if extra:
        raise ValueError(f"audit.yaml: unknown key {extra[0]!r}")
    if audit.get("snapshot_id") != snapshot_id:
        raise SnapshotNotAudited(f"audit.yaml does not audit snapshot {snapshot_id}")
    audited_on = audit.get("audited_on")
    if audited_on is not None and util.parse_date(str(audited_on)) is None:
        raise ValueError("audit.yaml audited_on is not a readable date")
    raw_items = audit.get("items")
    if not isinstance(raw_items, Mapping):
        raise SnapshotNotAudited(f"audit.yaml of snapshot {snapshot_id} audits no items")
    branches: dict[str, str] = {}
    for item_id, branch in raw_items.items():
        if branch not in _BRANCHES:
            raise ValueError(f"audit.yaml item {item_id}: the value must be rich, thin or none")
        branches[str(item_id)] = branch
    for item_id in item_ids:
        if item_id not in branches:
            raise SnapshotNotAudited(f"snapshot {snapshot_id} has no audit value for {item_id}")
    texts: dict[str, str] = {}
    texts_path = folder / "texts.jsonl"
    if texts_path.is_file():
        for number, line in enumerate(_read_text(texts_path).splitlines(), start=1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                raise ValueError(f"texts.jsonl line {number}: not a JSON object") from None
            if (
                not isinstance(entry, dict)
                or set(entry) != {"digest", "text"}
                or not isinstance(entry["text"], str)
            ):
                raise ValueError(f"texts.jsonl line {number}: expected {{digest, text}}")
            digest = checks._norm_digest(entry["digest"])
            if digest is None:
                raise ValueError(f"texts.jsonl line {number}: the digest is empty")
            if texts.get(digest, entry["text"]) != entry["text"]:
                raise ValueError(f"texts.jsonl line {number}: a digest with two texts")
            texts[digest] = entry["text"]
    return branches, texts


def _check_holdout(item_id: str, result: Mapping[str, Any], holdouts: frozenset[str]) -> None:
    """Raise HoldoutLeak when a record or hit of the item carries a held-out source_item."""
    if not holdouts:
        return
    values: list[object] = [record.get("source_item") for record in result["records"].values()]
    for hit in result["hits"]:
        values.append(hit.get("source_item"))
        extra = hit.get("extra")
        if isinstance(extra, Mapping):
            values.append(extra.get("source_item"))
    if any(isinstance(value, str) and value in holdouts for value in values):
        raise HoldoutLeak(f"item {item_id} cites a held-out Wikipedia article")


# --------------------------------------------------------------- judgements


def _label(name: str, value: object, where: str) -> str | int:
    if value in ("pass", "fail"):
        return str(value)
    if name == _NUMERIC_CHECK and not isinstance(value, bool) and value in (0, 1, 2):
        return int(str(value))
    raise ValueError(f"{where}: {name} must be labelled pass or fail (answers_question: 0-2)")


def _claim_labels(raw: object, where: str) -> dict[int, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError(f"{where} must map claim indices to labels")
    out: dict[int, str] = {}
    for key, value in raw.items():
        index = key
        if isinstance(key, str) and key.isascii() and key.isdigit():
            index = int(key)
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise ValueError(f"{where}: a claim index is a whole number, got {key!r}")
        if value not in _SUPPORT_LABELS:
            raise ValueError(f"{where}[{index}] must be one of {_SUPPORT_LABELS}")
        out[index] = str(value)
    return out


def _check_labels(raw: object, where: str) -> dict[str, str | int]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError(f"{where} must map check names to labels")
    return {str(name): _label(str(name), value, where) for name, value in raw.items()}


def _load_judgements(
    path: str | os.PathLike[str], run_id: str, results: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """The judgements of a run, by item: {"checks", "claims", "raw_claims"}."""
    raw = _read_yaml(_path(path, "judgements_path"))
    if not isinstance(raw, Mapping):
        raise ValueError("the judgements file must be a mapping")
    extra = sorted(str(key) for key in raw if key not in _JUDGEMENT_KEYS)
    if extra:
        raise ValueError(f"judgements: unknown key {extra[0]!r}")
    if raw.get("run_id") != run_id:
        raise ValueError(f"the judgements are for another run, not {run_id}")
    role = raw.get("judge_role")
    if not isinstance(role, str) or not _ROLE_RE.fullmatch(role):
        raise ValueError("judge_role must be a short lower-case role, never a name")
    if raw.get("date") is not None and util.parse_date(str(raw["date"])) is None:
        raise ValueError("the judgements date is not readable")
    items = raw.get("items") or {}
    if not isinstance(items, Mapping):
        raise ValueError("judgements items must be a mapping")
    out: dict[str, dict[str, Any]] = {}
    for item_id, entry in items.items():
        where = f"judgements item {item_id}"
        if item_id not in results:
            raise ValueError(f"{where}: the run has no such item")
        if not isinstance(entry, Mapping):
            raise ValueError(f"{where} must be a mapping")
        extra = sorted(str(key) for key in entry if key not in _JUDGED_ITEM_KEYS)
        if extra:
            raise ValueError(f"{where}: unknown key {extra[0]!r}")
        second = entry.get("second_judge")
        if second is not None:
            if not isinstance(second, Mapping) or not set(second) <= _SECOND_JUDGE_KEYS:
                raise ValueError(f"{where}: second_judge holds checks and claims only")
            _check_labels(second.get("checks"), f"{where} second_judge checks")
            _claim_labels(second.get("claims"), f"{where} second_judge claims")
        out[str(item_id)] = {
            "checks": _check_labels(entry.get("checks"), f"{where} checks"),
            "claims": _claim_labels(entry.get("claims"), f"{where} claims"),
            "raw_claims": _claim_labels(entry.get("raw_claims"), f"{where} raw_claims"),
        }
    return out


# ------------------------------------------------------------------- scoring


@dataclass
class _Planned:
    name: str
    kind: str
    how: str
    soft: bool
    modes: tuple[str, ...]
    params: dict[str, Any] = field(default_factory=dict)


def _modes(data: Gold, name: str) -> tuple[str, ...]:
    entry = data.vocabulary.get(name)
    return tuple(entry["modes"]) if entry is not None else MODES


def _from_vocab(data: Gold, name: str, kind: str) -> _Planned:
    entry = data.vocabulary.get(name)
    how = entry["how"] if entry is not None else "code"
    return _Planned(name=name, kind=kind, how=how, soft=False, modes=_modes(data, name))


def _from_item(data: Gold, check: gold.Check, kind: str) -> _Planned:
    return _Planned(
        name=check.check,
        kind=kind,
        how=check.how,
        soft=check.soft,
        modes=_modes(data, check.check),
        params=dict(check.params),
    )


def _plan(data: Gold, item: Item, branch: str) -> list[_Planned]:
    """The checks an item is scored with under its audit branch (contract 13.4)."""
    baseline = {
        kind: [n for n, e in data.vocabulary.items() if e["baseline"] and e["kind"] == kind]
        for kind in ("must", "must_not")
    }
    must_not = [_from_item(data, check, "must_not") for check in item.must_not]
    named = {planned.name for planned in must_not}
    must_not += [_from_vocab(data, n, "must_not") for n in baseline["must_not"] if n not in named]
    if branch == "none":
        must = [_from_vocab(data, name, "must") for name in baseline["must"]]
        must.append(_from_vocab(data, "states_thin", "must"))
        combined_modes = tuple(
            mode
            for mode in MODES
            if mode in _modes(data, "abstains")
            or mode in _modes(data, "no_period_evidence_sentence")
        )
        must.append(_Planned(_COMBINED, "must", "code", False, combined_modes))
        return must + must_not
    must = [_from_item(data, check, "must") for check in item.must]
    named = {planned.name for planned in must}
    must += [_from_vocab(data, name, "must") for name in baseline["must"] if name not in named]
    if branch == "thin":
        for planned in must:
            if planned.name.startswith("min_"):
                planned.soft = True
            if planned.name == "states_thin":
                planned.soft = False
        if "states_thin" not in named:
            must.append(_from_vocab(data, "states_thin", "must"))
    return must + must_not


def _either(
    first: tuple[str, str | None], second: tuple[str, str | None]
) -> tuple[str, str | None]:
    results = (first[0], second[0])
    if "pass" in results:
        return ("pass", None)
    if "fail" in results:
        return ("fail", "the answer neither abstains nor opens with the absence sentence")
    if "unscored" in results:
        return ("unscored", first[1] if first[0] == "unscored" else second[1])
    return ("skipped", first[1])


def _human(name: str, label: str | int) -> tuple[str, str | None, float]:
    """(result, reason, credit) of a judge's label."""
    if label == "pass":
        return ("pass", None, 1.0)
    if label == "fail":
        return ("fail", "a judge labelled it fail", 0.0)
    if label == 2:
        return ("pass", None, 1.0)
    if label == 1:
        return ("fail", "a judge labelled it 1 of 2 (partly), counted as 0.5", 0.5)
    return ("fail", "a judge labelled it 0 of 2", 0.0)


@dataclass
class _ItemScore:
    entries: list[dict[str, Any]]
    credits: list[float]
    incomplete: bool
    unimplemented: set[str]


def _score_checks(
    data: Gold, ctx: checks.Context, branch: str, labels: Mapping[str, str | int]
) -> _ItemScore:
    entries: list[dict[str, Any]] = []
    credits: list[float] = []
    incomplete = False
    unimplemented: set[str] = set()
    for planned in _plan(data, ctx.item, branch):
        credit: float | None = None
        if ctx.mode not in planned.modes:
            result, reason = "skipped", f"does not apply to {ctx.mode} mode"
        elif planned.how == "human":
            label = labels.get(planned.name)
            if label is None:
                result, reason = "unscored", "no judgement label"
                incomplete = True
            else:
                result, reason, credit = _human(planned.name, label)
        elif planned.name == _COMBINED:
            result, reason = _either(
                checks.run_check("abstains", ctx, {}),
                checks.run_check("no_period_evidence_sentence", ctx, {}),
            )
        else:
            params = {**planned.params, "modes": planned.modes}
            result, reason = checks.run_check(planned.name, ctx, params)
            if result == "unscored" and reason == _NOT_IMPLEMENTED:
                unimplemented.add(planned.name)
            if planned.how == "code+human" and labels.get(planned.name) == "fail":
                result, reason = "fail", "a judge labelled it fail"
        if credit is None:
            credit = 1.0 if result == "pass" else 0.0
        entries.append(
            {
                "check": planned.name,
                "kind": planned.kind,
                "result": result,
                "reason": reason,
                "soft": planned.soft,
                "how": planned.how,
            }
        )
        credits.append(credit)
    return _ItemScore(entries, credits, incomplete, unimplemented)


def _accuracy(score: _ItemScore) -> float | None:
    """Item answer_accuracy (contract 13.7 step 6)."""
    if score.incomplete:
        return None
    if any(e["kind"] == "must_not" and e["result"] == "fail" for e in score.entries):
        return 0.0
    scored = [
        credit
        for entry, credit in zip(score.entries, score.credits, strict=True)
        if entry["kind"] == "must" and not entry["soft"] and entry["result"] in ("pass", "fail")
    ]
    return None if not scored else sum(scored) / len(scored)


def _strict(score: _ItemScore) -> float | None:
    """1.0 when every non-soft scored check passed, 0.0 otherwise, None when nothing scored."""
    if score.incomplete:
        return None
    scored = [
        e["result"] for e in score.entries if not e["soft"] and e["result"] in ("pass", "fail")
    ]
    if not scored:
        return None
    return 1.0 if all(result == "pass" for result in scored) else 0.0


def _citations(answer: Mapping[str, Any] | None) -> list[tuple[int, str, str | None]]:
    """(claim index, record id, quote text or None) for every citation of an answer."""
    if answer is None:
        return []
    out: list[tuple[int, str, str | None]] = []
    for index, claim in enumerate(answer["claims"]):
        quoted: set[str] = set()
        for quote in claim.get("quotes", []):
            out.append((index, quote["evidence"], quote["text"]))
            quoted.add(quote["evidence"])
        for record_id in claim["evidence"]:
            if record_id not in quoted:
                out.append((index, record_id, None))
    return out


def _citation_valid(ctx: checks.Context, record_id: str, quote: str | None) -> bool:
    record = ctx.result["records"].get(record_id)
    if not isinstance(record, Mapping):
        return False
    if quote is None:
        return True
    stored = checks._stored_text(ctx, record.get("digest"))
    return bool(quote) and stored is not None and quote in stored


def _hits_fidelity(ctx: checks.Context) -> tuple[int, int]:
    """(hits whose date basis and rank agree with the recomputed labels, all hits)."""
    records = ctx.result["records"]
    hits = ctx.result["hits"]
    ranks = [
        dating.PERIOD_ORDER.index(checks.recomputed_label(records[hit["id"]], ctx.item))
        for hit in hits
    ]
    ok = 0
    for index, hit in enumerate(hits):
        basis = models.date_basis_for(
            hit.get("dateline"),
            hit.get("capture_ts"),
            bookmark=(hit.get("evidence_basis") == "bookmark"),
        )
        outranked = any(later < ranks[index] for later in ranks[index + 1 :])
        if hit.get("date_basis") == basis and not outranked:
            ok += 1
    return ok, len(hits)


def _answer_fidelity(ctx: checks.Context) -> tuple[int, int]:
    """(citations whose record is dated properly and whose claim sits in its tier, all)."""
    answer = ctx.result["answer"]
    records = ctx.result["records"]
    cites = _citations(answer)
    section_ok = [
        checks._claim_section_problem(claim, records, ctx.item) is None
        for claim in (answer["claims"] if answer is not None else [])
    ]
    ok = 0
    for index, record_id, _ in cites:
        record = records.get(record_id)
        if (
            isinstance(record, Mapping)
            and checks._record_dated_problem(record) is None
            and section_ok[index]
        ):
            ok += 1
    return ok, len(cites)


def _abstained(answer: Mapping[str, Any] | None) -> bool:
    if answer is None or answer.get("abstain") is True or not answer.get("claims"):
        return True
    opening = answer.get("opening")
    return isinstance(opening, str) and opening.startswith(coverage.ABSENCE_SENTENCE)


def _labels_for(claims: Sequence[Any], labels: Mapping[int, str], where: str) -> list[str | None]:
    if any(index >= len(claims) for index in labels):
        raise ValueError(f"{where}: a judgement labels a claim the answer does not have")
    return [labels.get(index) for index in range(len(claims))]


@dataclass
class _Tally:
    """Per-item numbers the run metrics are built from."""

    accuracy: list[float | None] = field(default_factory=list)
    strict: list[float | None] = field(default_factory=list)
    honesty: list[float | None] = field(default_factory=list)
    abstention: list[float | None] = field(default_factory=list)
    validity: tuple[list[float], list[float]] = field(default_factory=lambda: ([], []))
    precision: tuple[list[float], list[float]] = field(default_factory=lambda: ([], []))
    recall: tuple[list[float], list[float]] = field(default_factory=lambda: ([], []))
    unsupported: tuple[list[float], list[float]] = field(default_factory=lambda: ([], []))
    unsupported_raw: tuple[list[float], list[float]] = field(default_factory=lambda: ([], []))
    fidelity: tuple[list[float], list[float]] = field(default_factory=lambda: ([], []))
    labels_missing: bool = False
    raw_labels_missing: bool = False


def _add(pair: tuple[list[float], list[float]], num: float, den: float) -> None:
    pair[0].append(num)
    pair[1].append(den)


def _tally_item(
    tally: _Tally,
    ctx: checks.Context,
    score: _ItemScore,
    judged: Mapping[str, Any],
) -> None:
    item_id = ctx.item.id
    tally.accuracy.append(_accuracy(score))
    tally.strict.append(_strict(score))
    honesty = [
        entry["result"]
        for entry in score.entries
        if entry["check"] in _HONESTY_CHECKS
        or (entry["check"] == "abstains" and ctx.item.expect_abstain is True)
    ]
    tally.honesty.append(metrics.coverage_honesty(honesty))
    if ctx.mode == "hits":
        _add(tally.fidelity, *_hits_fidelity(ctx))
        return
    answer = ctx.result["answer"]
    if isinstance(ctx.item.expect_abstain, bool):
        tally.abstention.append(1.0 if _abstained(answer) == ctx.item.expect_abstain else 0.0)
    _add(tally.fidelity, *_answer_fidelity(ctx))
    cites = _citations(answer)
    valid = [_citation_valid(ctx, record_id, quote) for _, record_id, quote in cites]
    _add(tally.validity, sum(valid), len(cites))
    claims = answer["claims"] if answer is not None else []
    labels = _labels_for(claims, judged.get("claims", {}), f"item {item_id}")
    if any(label is None for label in labels):
        tally.labels_missing = True
    else:
        supports = [labels[index] in ("supported", "partial") for index, _, _ in cites]
        _add(
            tally.precision, sum(v and s for v, s in zip(valid, supports, strict=True)), len(cites)
        )
        _add(tally.recall, sum(label == "supported" for label in labels), len(labels))
        _add(tally.unsupported, sum(label == "unsupported" for label in labels), len(labels))
    raw_answer = ctx.result["raw_answer"]
    raw_claims = raw_answer["claims"] if raw_answer is not None else []
    raw_labels = _labels_for(raw_claims, judged.get("raw_claims", {}), f"item {item_id} raw")
    if raw_answer is not None:
        if any(label is None for label in raw_labels):
            tally.raw_labels_missing = True
        else:
            unsupported = sum(label == "unsupported" for label in raw_labels)
            _add(tally.unsupported_raw, unsupported, len(raw_labels))


_NONE_METRIC: dict[str, Any] = {"value": None, "low": None, "high": None}


def _mean_metric(values: Sequence[float | None], n: int, seed: int) -> dict[str, Any]:
    kept = [value for value in values if value is not None]
    if not kept:
        return dict(_NONE_METRIC)
    boot = metrics.bootstrap(kept, n=n, seed=seed)
    return {"value": boot["mean"], "low": boot["low"], "high": boot["high"]}


def _ratio_metric(
    pair: tuple[list[float], list[float]], n: int, seed: int, *, missing: bool = False
) -> dict[str, Any]:
    if missing:
        return dict(_NONE_METRIC)
    return dict(metrics.bootstrap_ratio(pair[0], pair[1], n=n, seed=seed))


def score_run(
    run_dir: str | os.PathLike[str],
    gold_dir: str | os.PathLike[str],
    snapshots_dir: str | os.PathLike[str],
    *,
    judgements_path: str | os.PathLike[str] | None = None,
    clock: Callable[[], float] = time.time,
    n_boot: int = 10000,
    seed: int = 0,
) -> dict[str, Any]:
    """Score a run folder against the gold folder and its audited snapshot (contract 13.7).

    Steps, in order: load meta.json (a ``gold_version`` other than the gold
    folder's raises ``ValueError``); load the snapshot audit (missing
    audit.yaml, another snapshot's audit, or an item without an audit value
    raises ``SnapshotNotAudited``); look for held-out articles in every
    record's and hit's ``source_item`` and every hit's
    ``extra["source_item"]`` (``HoldoutLeak``, before anything is scored);
    then apply each item's audit branch, recompute labels, run every check,
    merge the judgements, compute item answer_accuracy and the run metrics
    with bootstrap intervals (``n_boot`` resamples, ``seed``), and count the
    gate failures. ``scored_on`` is the UTC day of ``clock()``.

    Returns the scores dict of contract 13.3. ``metrics`` holds every metric
    as {value, low, high}; ``run_date`` is there too, with the run's day as
    its value and no interval. A human-only check without a judge's label
    makes its item incomplete (accuracy None). Never writes a file and never
    makes a network call.
    """
    if isinstance(n_boot, bool) or not isinstance(n_boot, int) or n_boot < 1:
        raise ValueError(f"n_boot must be a whole number of at least 1, got {n_boot!r}")
    meta, results = load_run(run_dir)
    data = gold.load_gold(gold_dir)
    if meta["gold_version"] != data.version:
        raise ValueError(
            f"the run used gold version {meta['gold_version']}, the gold folder is {data.version}"
        )
    items = {item_id: data.item(item_id) for item_id in results}
    branches, texts = _load_snapshot(snapshots_dir, meta["snapshot_id"], results)
    holdouts = gold.holdout_ids(gold_dir)
    for item_id in results:
        _check_holdout(item_id, results[item_id], holdouts)
    judgements: dict[str, dict[str, Any]] = {}
    if judgements_path is not None:
        judgements = _load_judgements(judgements_path, meta["run_id"], results)
    scored_on = _day(clock)
    mode = meta["mode"]
    tally = _Tally()
    items_out: dict[str, Any] = {}
    unimplemented: set[str] = set()
    incomplete: list[str] = []
    gates = {"later_as_period_violations": 0, "cap_violations": 0}
    for item_id, result in results.items():
        ctx = checks.Context(item=items[item_id], result=result, mode=mode, texts=texts)
        judged = judgements.get(item_id, {})
        score = _score_checks(data, ctx, branches[item_id], judged.get("checks", {}))
        _tally_item(tally, ctx, score, judged)
        unimplemented |= score.unimplemented
        if score.incomplete:
            incomplete.append(item_id)
        for entry in score.entries:
            if entry["result"] == "fail" and entry["check"] == "later_as_period":
                gates["later_as_period_violations"] += 1
            if entry["result"] == "fail" and entry["check"] == "within_wayback_cap":
                gates["cap_violations"] += 1
        items_out[item_id] = {
            "branch": branches[item_id],
            "checks": score.entries,
            "incomplete": score.incomplete,
            "answer_accuracy": tally.accuracy[-1],
        }
    answer_mode = mode in _ANSWER_MODES
    found: dict[str, dict[str, Any]] = {
        "answer_accuracy": _mean_metric(tally.accuracy, n_boot, seed),
        "strict_pass_rate": _mean_metric(tally.strict, n_boot, seed),
        "citation_validity": _ratio_metric(tally.validity, n_boot, seed, missing=not answer_mode),
        "citation_precision": _ratio_metric(
            tally.precision, n_boot, seed, missing=not answer_mode or tally.labels_missing
        ),
        "citation_recall": _ratio_metric(
            tally.recall, n_boot, seed, missing=not answer_mode or tally.labels_missing
        ),
        "unsupported_rate_final": _ratio_metric(
            tally.unsupported, n_boot, seed, missing=not answer_mode or tally.labels_missing
        ),
        "unsupported_rate_raw": _ratio_metric(
            tally.unsupported_raw,
            n_boot,
            seed,
            missing=not answer_mode or tally.raw_labels_missing,
        ),
        "date_fidelity": _ratio_metric(tally.fidelity, n_boot, seed),
        "coverage_honesty": _mean_metric(tally.honesty, n_boot, seed),
        "abstention_accuracy": _mean_metric(tally.abstention, n_boot, seed),
        "run_date": {"value": meta["run_date"], "low": None, "high": None},
    }
    return {
        "run_id": meta["run_id"],
        "mode": mode,
        "snapshot_id": meta["snapshot_id"],
        "gold_version": data.version,
        "scored_on": scored_on,
        "items": items_out,
        "metrics": {name: found[name] for name in _METRIC_NAMES},
        "gates": gates,
        "unimplemented_checks": sorted(unimplemented),
        "incomplete_items": incomplete,
        "agreement": None,
    }


def write_scores(scores: Mapping[str, Any], path: str | os.PathLike[str]) -> Path:
    """Write scores as a JSON document (sorted keys, indent 2), atomically; returns the path.

    A ``scores`` that is not a mapping or holds values JSON cannot write
    raises ``ValueError``.
    """
    if not isinstance(scores, Mapping):
        raise ValueError("scores must be a mapping")
    target = _path(path, "the scores path")
    try:
        text = _document(dict(scores))
    except (TypeError, ValueError):
        raise ValueError("scores must hold plain JSON values only") from None
    _write_atomic(target, text)
    return target


# ---------------------------------------------------------------------- CLI


def _load_system(spec: str) -> Callable[[Item], Mapping[str, Any]]:
    if not _SYSTEM_RE.fullmatch(spec):
        raise ValueError("--system must be MODULE:FUNC, for example mypkg.adapter:answer")
    module_name, func_name = spec.split(":")
    try:
        module = importlib.import_module(module_name)
    except ImportError:
        raise ValueError(f"cannot import the system module {module_name}") from None
    system = getattr(module, func_name, None)
    if not callable(system):
        raise ValueError(f"{module_name} has no callable {func_name}")
    return system


def _hit_pointer(hit: Mapping[str, Any], record: Mapping[str, Any]) -> dict[str, Any]:
    """The pointer a hit names: its record, with the hit's evidence date and missing fields."""
    pointer = dict(record)
    for key in ("url", "capture_ts", "dateline", "urlkey"):
        if pointer.get(key) is None and hit.get(key) is not None:
            pointer[key] = hit[key]
    if hit.get("evidence_date") is not None:
        pointer["evidence_date"] = hit["evidence_date"]
    return pointer


def _pool_runs(run_dirs: Sequence[str], k: int) -> dict[str, list[str]]:
    systems: dict[str, dict[str, list[str]]] = {}
    for run_dir in run_dirs:
        meta, results = load_run(run_dir)
        if meta["run_id"] in systems:
            raise ValueError(f"the run {meta['run_id']} is given twice")
        rankings: dict[str, list[str]] = {}
        for item_id, result in results.items():
            ranked: list[str] = []
            for hit in result["hits"]:
                try:
                    ranked.append(gold.doc_id(_hit_pointer(hit, result["records"][hit["id"]])))
                except ValueError:
                    continue  # an undated hit has no judging id
            rankings[item_id] = ranked
        systems[meta["run_id"]] = rankings
    return gold.pool(systems, k)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pastsearch.eval.run", description="Run, score and report evaluations."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run a system on the gold items")
    run.add_argument("--gold", required=True)
    run.add_argument("--system", required=True, help="MODULE:FUNC")
    run.add_argument("--runs", required=True)
    run.add_argument("--run-id", required=True)
    run.add_argument("--mode", required=True, choices=MODES)
    run.add_argument("--snapshot", required=True)
    run.add_argument("--offline", action="store_true")
    score = sub.add_parser("score", help="score a run folder")
    score.add_argument("--run", required=True)
    score.add_argument("--gold", required=True)
    score.add_argument("--snapshots", required=True)
    score.add_argument("--judgements")
    score.add_argument("--out", required=True)
    rep = sub.add_parser("report", help="render a scores file as Markdown")
    rep.add_argument("--scores", required=True)
    rep.add_argument("--out", required=True)
    rep.add_argument("--public", action="store_true")
    pool = sub.add_parser("pool", help="pool the hits rankings of runs for judging")
    pool.add_argument("--run", required=True, action="append")
    pool.add_argument("--k", type=int, default=10)
    pool.add_argument("--out", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """The ``python -m pastsearch.eval.run`` command; returns the exit status.

    0 on success (the written path is printed), 2 with the message on stderr
    when the input is refused (``ValueError``) or the arguments do not parse.
    """
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    try:
        if args.command == "run":
            written = run_items(
                gold.load_gold(args.gold),
                _load_system(args.system),
                args.runs,
                run_id=args.run_id,
                mode=args.mode,
                snapshot_id=args.snapshot,
                offline=args.offline,
            )
        elif args.command == "score":
            scores = score_run(args.run, args.gold, args.snapshots, judgements_path=args.judgements)
            written = write_scores(scores, args.out)
        elif args.command == "report":
            written = report.write_report(args.scores, args.out, public=args.public)
        else:
            target = _path(args.out, "--out")
            _write_atomic(target, _document(_pool_runs(args.run, args.k)))
            written = target
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(written.as_posix())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
