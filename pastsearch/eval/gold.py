"""The evaluation gold set: items, the check vocabulary and the optional judgement files.

A gold folder holds ``items.yaml`` and, all optional (contract 13.1):

- ``qrels.trec``: lines ``<item_id> 0 <doc_id> <grade 0-3>``;
- ``period.tsv``: tab-separated ``item_id``, ``doc_id``, ``label`` (a
  ``dating.PERIOD_ORDER`` label) and ``resolved`` (0 or 1), with an optional
  header line naming those four columns;
- ``known_items.jsonl``: ``{"id", "wiki", "page_id", "title", "url", "era",
  "holdout"}`` per line, ``holdout`` true unless set to false;
- ``traps.jsonl``: ``{"id", "item_id", "kind", "url", "note"}`` per line.

``items.yaml`` has the shape of eval/gold/items.yaml: the declared lists
(``kinds``, ``eras``, ``adversarial_tags``, ``how_values``), the check
``vocabulary`` (``must`` and ``must_not``, each ``name: {modes, how,
baseline}``) and the ``items``. ``load_gold`` checks everything and raises
``ValueError`` naming the item and the key for an unknown key, a duplicate or
malformed id, an ``item_count`` that does not match, a check outside the
vocabulary, a kind, era or tag outside its declared list, an unreadable date,
a bad ``expect_abstain`` and a malformed line in an optional file. A typo in a
hand-written gold file never passes silently.

``holdout_ids`` names the Wikipedia articles held out of every index build
(contract 4.4), ``doc_id`` gives the judging id of a pointer, and ``pool``
builds the judging queue from several systems' rankings.

Nothing here touches the network, and every path is a local folder.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from pastsearch import dating, surt, util

__all__ = [
    "Check",
    "Gold",
    "Item",
    "doc_id",
    "holdout_ids",
    "load_gold",
    "pool",
]

_MODES: tuple[str, ...] = ("hits", "extractive", "librarian")
_HOW_VALUES: tuple[str, ...] = ("code", "human", "code+human")
_KINDS: tuple[str, ...] = ("must", "must_not")
_LIVE_TIER = "live"

_TOP_KEYS = frozenset(
    {
        "status",
        "version",
        "item_count",
        "kinds",
        "eras",
        "adversarial_tags",
        "how_values",
        "vocabulary",
        "items",
    }
)
_REQUIRED_TOP: tuple[str, ...] = (
    "status",
    "version",
    "kinds",
    "eras",
    "adversarial_tags",
    "vocabulary",
    "items",
)
_ITEM_KEYS = frozenset(
    {
        "id",
        "question",
        "date_from",
        "date_to",
        "kind",
        "subject",
        "era",
        "adversarial",
        "expect_abstain",
        "pivot",
        "variants",
        "requires_fixture",
        "must",
        "must_not",
        "premise_note",
        "unsure",
    }
)
_REQUIRED_ITEM: tuple[str, ...] = ("id", "question", "kind", "subject", "era", "expect_abstain")
_CHECK_KEYS = frozenset(
    {
        "check",
        "how",
        "soft",
        "n",
        "tiers",
        "lane",
        "expect",
        "host",
        "pivot",
        "min_each",
        "site_key",
        "note",
    }
)
_VOCAB_ENTRY_KEYS = frozenset({"modes", "how", "baseline"})
# Parameters a check cannot do without; load_gold refuses an entry that lacks one.
_REQUIRED_PARAMS: dict[str, tuple[str, ...]] = {
    "min_hosts": ("n", "tiers"),
    "min_sites": ("n", "tiers", "site_key"),
    "min_period_evidence": ("n",),
    "min_dead_cited": ("n",),
    "lane_status": ("lane", "expect"),
    "min_distinct_digests": ("n",),
    "deny_host_disclosed": ("host",),
}
_KNOWN_ITEM_KEYS = frozenset({"id", "wiki", "page_id", "title", "url", "era", "holdout"})
_TRAP_KEYS = frozenset({"id", "item_id", "kind", "url", "note"})
_PERIOD_HEADER = ("item_id", "doc_id", "label", "resolved")

_ITEM_ID_RE = re.compile(r"g[0-9]{3}")
_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_LANE_RE = re.compile(r"[a-z0-9][a-z0-9_.\-]{0,63}")
_WIKI_RE = re.compile(r"[a-z][a-z0-9_]*")
_HOLDOUT_RE = re.compile(r"[a-z][a-z0-9_]*:[0-9]+")
_TS14_RE = re.compile(r"[0-9]{14}")
_DOC_ID_RE = re.compile(r"\S+\|(?:[0-9]{14}|Y[0-9]{4})")


# --------------------------------------------------------------------- types


@dataclass(frozen=True)
class Check:
    """One check entry of an item: its name, who decides it, and its parameters.

    ``check`` names a vocabulary entry; ``how`` is "code", "human" or
    "code+human" (the vocabulary's value when the entry gives none); ``soft``
    True means the result is reported but left out of answer_accuracy;
    ``params`` holds every other key of the entry (``n``, ``tiers``, ``lane``,
    ``expect``, ``host``, ``pivot``, ``min_each``, ``site_key``, ``note``).
    Built by ``load_gold``, which checks the values.
    """

    check: str
    how: str
    soft: bool
    params: dict[str, Any]


@dataclass(frozen=True)
class Item:
    """One gold question with its window and the checks a correct answer must meet.

    ``date_from`` and ``date_to`` are the window as written ("YYYY-MM-DD"
    text, inclusive), None for an open side; both None means the item has no
    window (a present-tense question). ``expect_abstain`` is True, False or
    "conditional". ``must`` and ``must_not`` are the item's own checks, in
    file order; the baseline checks of the vocabulary are added when a run is
    scored. Built by ``load_gold``.
    """

    id: str
    question: str
    date_from: str | None
    date_to: str | None
    kind: str
    subject: str
    era: str
    adversarial: tuple[str, ...]
    expect_abstain: bool | str
    pivot: str | None
    variants: tuple[str, ...]
    requires_fixture: str | None
    must: tuple[Check, ...]
    must_not: tuple[Check, ...]
    premise_note: str | None
    unsure: str | None

    @property
    def window(self) -> tuple[str | None, str | None]:
        """The pair ``(date_from, date_to)``; None for an open side."""
        return (self.date_from, self.date_to)


@dataclass(frozen=True)
class Gold:
    """A loaded gold folder.

    ``vocabulary`` maps each check name to ``{"kind": "must" | "must_not",
    "modes": tuple of run modes, "how": str, "baseline": bool}``; a name is in
    exactly one of the two lists. ``qrels`` maps item id to ``{doc_id:
    grade}``; ``period`` maps item id to ``{doc_id: (label, resolved)}``;
    ``known_items`` and ``traps`` are the checked lines of their files, in
    file order (a known item always carries all seven keys). Built by
    ``load_gold``.
    """

    status: str
    version: str
    items: tuple[Item, ...]
    vocabulary: dict[str, dict[str, Any]]
    qrels: dict[str, dict[str, int]]
    period: dict[str, dict[str, tuple[str, bool]]]
    known_items: tuple[dict[str, Any], ...]
    traps: tuple[dict[str, Any], ...]

    def item(self, item_id: str) -> Item:
        """The item with this id; an id the gold set does not hold raises ``ValueError``."""
        for item in self.items:
            if item.id == item_id:
                return item
        raise ValueError(f"the gold set has no item {item_id!r}")


# ------------------------------------------------------------------- helpers


def _folder(directory: str | os.PathLike[str]) -> Path:
    """The gold folder as a Path; a remote address, a non-path or a missing folder raises."""
    if not isinstance(directory, str | os.PathLike):
        raise ValueError(f"a gold folder is a path, got {type(directory).__name__}")
    text = os.fspath(directory)
    if "://" in text:
        raise ValueError(f"remote inputs are refused: {text[:80]}")
    path = Path(text)
    if not path.is_dir():
        raise ValueError(f"the gold folder does not exist: {path.name}")
    return path


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{path.name} is not UTF-8 text") from None


def _text(value: object, where: str, *, optional: bool = False) -> str | None:
    """Non-empty text, or None when ``optional`` and the value is None."""
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where} must be non-empty text, got {value!r}")
    return value


def _date_text(value: object, where: str) -> str | None:
    """None, or date text util.parse_date reads (a YAML date becomes "YYYY-MM-DD")."""
    if value is None:
        return None
    if isinstance(value, _dt.date) and not isinstance(value, _dt.datetime):
        return value.isoformat()
    if not isinstance(value, str) or not value.strip() or util.parse_date(value.strip()) is None:
        raise ValueError(f"{where} is not a readable date: {value!r}")
    return value.strip()


def _whole(value: object, where: str, *, low: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < low:
        raise ValueError(f"{where} must be a whole number of at least {low}, got {value!r}")
    return value


def _str_list(value: object, where: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ValueError(f"{where} must be a list of non-empty text values")
    return list(value)


def _unknown_keys(data: Mapping[str, Any], allowed: frozenset[str], where: str) -> None:
    extra = sorted(str(key) for key in data if key not in allowed)
    if extra:
        raise ValueError(f"{where}: unknown key {extra[0]!r}")


# ---------------------------------------------------------------- items.yaml


def _vocabulary(raw: object, how_values: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, Mapping):
        raise ValueError("vocabulary must be a mapping with 'must' and 'must_not'")
    _unknown_keys(raw, frozenset(_KINDS), "vocabulary")
    vocab: dict[str, dict[str, Any]] = {}
    for kind in _KINDS:
        entries = raw.get(kind, {})
        if entries is None:
            entries = {}
        if not isinstance(entries, Mapping):
            raise ValueError(f"vocabulary {kind} must be a mapping of check names")
        for name, entry in entries.items():
            where = f"vocabulary {kind} {name!r}"
            if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
                raise ValueError(f"{where}: a check name is a lower-case identifier")
            if name in vocab:
                raise ValueError(f"{where}: the name is listed twice")
            if not isinstance(entry, Mapping):
                raise ValueError(f"{where} must be a mapping")
            _unknown_keys(entry, _VOCAB_ENTRY_KEYS, where)
            modes = _str_list(entry.get("modes"), f"{where} modes")
            if not modes or any(mode not in _MODES for mode in modes):
                raise ValueError(f"{where} modes must be a non-empty list from {_MODES}")
            how = entry.get("how")
            if how not in how_values:
                raise ValueError(f"{where} how must be one of {how_values}, got {how!r}")
            baseline = entry.get("baseline", False)
            if not isinstance(baseline, bool):
                raise ValueError(f"{where} baseline must be true or false")
            vocab[name] = {"kind": kind, "modes": tuple(modes), "how": how, "baseline": baseline}
    return vocab


def _param(key: str, value: object, where: str) -> object:
    """One checked check parameter."""
    if key in ("n", "min_each"):
        return _whole(value, f"{where} {key}", low=1)
    if key == "tiers":
        tiers = _str_list(value, f"{where} tiers")
        allowed = (*dating.PERIOD_ORDER, _LIVE_TIER)
        if not tiers or any(tier not in allowed for tier in tiers) or len(set(tiers)) < len(tiers):
            raise ValueError(f"{where} tiers must be distinct names from {allowed}")
        return tuple(tiers)
    if key == "lane":
        if not isinstance(value, str) or not _LANE_RE.fullmatch(value):
            raise ValueError(f"{where} lane must be a lane name, got {value!r}")
        return value
    if key == "pivot":
        return _date_text(value, f"{where} pivot")
    return _text(value, f"{where} {key}")


def _checks(
    raw: object,
    kind: str,
    item_id: str,
    vocab: Mapping[str, Mapping[str, Any]],
    how_values: tuple[str, ...],
    item_pivot: str | None,
) -> tuple[Check, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"item {item_id} {kind} must be a list of check entries")
    out: list[Check] = []
    for index, entry in enumerate(raw):
        where = f"item {item_id} {kind}[{index}]"
        if not isinstance(entry, Mapping):
            raise ValueError(f"{where} must be a mapping")
        _unknown_keys(entry, _CHECK_KEYS, where)
        name = entry.get("check")
        if not isinstance(name, str) or name not in vocab:
            raise ValueError(f"{where}: check {name!r} is not in the vocabulary")
        if vocab[name]["kind"] != kind:
            raise ValueError(f"{where}: check {name!r} is a {vocab[name]['kind']} check")
        how = entry.get("how", vocab[name]["how"])
        if how not in how_values:
            raise ValueError(f"{where} how must be one of {how_values}, got {how!r}")
        soft = entry.get("soft", False)
        if not isinstance(soft, bool):
            raise ValueError(f"{where} soft must be true or false")
        params: dict[str, Any] = {}
        for key, value in entry.items():
            if key in ("check", "how", "soft"):
                continue
            params[str(key)] = _param(str(key), value, where)
        for key in _REQUIRED_PARAMS.get(name, ()):
            if key not in params:
                raise ValueError(f"{where}: check {name!r} needs the parameter {key!r}")
        if name == "before_after" and "pivot" not in params and item_pivot is None:
            raise ValueError(f"{where}: before_after needs a pivot (its own or the item's)")
        out.append(Check(check=name, how=how, soft=soft, params=params))
    return tuple(out)


def _item(
    raw: object,
    index: int,
    vocab: Mapping[str, Mapping[str, Any]],
    lists: Mapping[str, tuple[str, ...]],
    how_values: tuple[str, ...],
) -> Item:
    if not isinstance(raw, Mapping):
        raise ValueError(f"items[{index}] must be a mapping")
    item_id = raw.get("id")
    if not isinstance(item_id, str) or not _ITEM_ID_RE.fullmatch(item_id):
        raise ValueError(f"items[{index}] id must match g000 to g999, got {item_id!r}")
    where = f"item {item_id}"
    _unknown_keys(raw, _ITEM_KEYS, where)
    for key in _REQUIRED_ITEM:
        if key not in raw:
            raise ValueError(f"{where}: missing key {key!r}")
    question = _text(raw["question"], f"{where} question")
    date_from = _date_text(raw.get("date_from"), f"{where} date_from")
    date_to = _date_text(raw.get("date_to"), f"{where} date_to")
    try:
        dating.period_label(None, None, date_from, date_to)  # checks the window itself
    except ValueError:
        raise ValueError(f"{where}: date_to is before date_from") from None
    kind = raw["kind"]
    if kind not in lists["kinds"]:
        raise ValueError(f"{where} kind {kind!r} is not in the declared kinds")
    era = raw["era"]
    if era not in lists["eras"]:
        raise ValueError(f"{where} era {era!r} is not in the declared eras")
    subject = _text(raw["subject"], f"{where} subject")
    tags = _str_list(raw.get("adversarial", []) or [], f"{where} adversarial")
    for tag in tags:
        if tag not in lists["adversarial_tags"]:
            raise ValueError(f"{where} adversarial tag {tag!r} is not in the declared tags")
    expect = raw["expect_abstain"]
    if not (isinstance(expect, bool) or expect == "conditional"):
        raise ValueError(f"{where} expect_abstain must be true, false or conditional")
    pivot = _date_text(raw.get("pivot"), f"{where} pivot")
    variants = _str_list(raw.get("variants", []) or [], f"{where} variants")
    return Item(
        id=item_id,
        question=str(question),
        date_from=date_from,
        date_to=date_to,
        kind=kind,
        subject=str(subject),
        era=era,
        adversarial=tuple(tags),
        expect_abstain=expect,
        pivot=pivot,
        variants=tuple(variants),
        requires_fixture=_text(
            raw.get("requires_fixture"), f"{where} requires_fixture", optional=True
        ),
        must=_checks(raw.get("must"), "must", item_id, vocab, how_values, pivot),
        must_not=_checks(raw.get("must_not"), "must_not", item_id, vocab, how_values, pivot),
        premise_note=_text(raw.get("premise_note"), f"{where} premise_note", optional=True),
        unsure=_text(raw.get("unsure"), f"{where} unsure", optional=True),
    )


def _load_yaml(path: Path) -> object:
    try:
        return yaml.safe_load(_read_text(path))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        raise ValueError(f"{path.name} is not valid YAML{where}") from None


# ------------------------------------------------------------ optional files


def _lines(path: Path) -> list[tuple[int, str]]:
    """(line number, text) of the non-blank lines of a file."""
    return [
        (number, line)
        for number, line in enumerate(_read_text(path).splitlines(), start=1)
        if line.strip()
    ]


def _check_doc_id(value: str, where: str) -> str:
    if not _DOC_ID_RE.fullmatch(value):
        raise ValueError(f"{where}: doc_id must be '<key>|<14 digits>' or '<key>|Y<year>'")
    return value


def _read_qrels(path: Path, item_ids: frozenset[str]) -> dict[str, dict[str, int]]:
    qrels: dict[str, dict[str, int]] = {}
    for number, line in _lines(path):
        where = f"qrels.trec line {number}"
        fields = line.split()
        if len(fields) != 4 or fields[1] != "0":
            raise ValueError(f"{where}: expected '<item_id> 0 <doc_id> <grade>'")
        item_id, _, doc, grade_text = fields
        if item_id not in item_ids:
            raise ValueError(f"{where}: unknown item {item_id!r}")
        _check_doc_id(doc, where)
        if grade_text not in ("0", "1", "2", "3"):
            raise ValueError(f"{where}: the grade must be 0, 1, 2 or 3")
        judged = qrels.setdefault(item_id, {})
        if doc in judged:
            raise ValueError(f"{where}: item {item_id} judges this doc_id twice")
        judged[doc] = int(grade_text)
    return qrels


def _read_period(path: Path, item_ids: frozenset[str]) -> dict[str, dict[str, tuple[str, bool]]]:
    period: dict[str, dict[str, tuple[str, bool]]] = {}
    for position, (number, line) in enumerate(_lines(path)):
        where = f"period.tsv line {number}"
        fields = line.rstrip("\r").split("\t")
        if position == 0 and tuple(fields) == _PERIOD_HEADER:
            continue
        if len(fields) != 4:
            raise ValueError(f"{where}: expected four tab-separated fields")
        item_id, doc, label, resolved = fields
        if item_id not in item_ids:
            raise ValueError(f"{where}: unknown item {item_id!r}")
        _check_doc_id(doc, where)
        if label not in dating.PERIOD_ORDER:
            raise ValueError(f"{where}: label must be one of {dating.PERIOD_ORDER}")
        if resolved not in ("0", "1"):
            raise ValueError(f"{where}: resolved must be 0 or 1")
        labelled = period.setdefault(item_id, {})
        if doc in labelled:
            raise ValueError(f"{where}: item {item_id} labels this doc_id twice")
        labelled[doc] = (label, resolved == "1")
    return period


def _json_lines(path: Path) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for number, line in _lines(path):
        where = f"{path.name} line {number}"
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            raise ValueError(f"{where}: not a JSON object") from None
        if not isinstance(value, dict):
            raise ValueError(f"{where}: not a JSON object")
        out.append((where, value))
    return out


def _read_known_items(path: Path, eras: tuple[str, ...] | None) -> tuple[dict[str, Any], ...]:
    """The checked known items; ``eras`` None skips the era list check (holdout_ids alone)."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for where, raw in _json_lines(path):
        _unknown_keys(raw, _KNOWN_ITEM_KEYS, where)
        known_id = _text(raw.get("id"), f"{where} id")
        if known_id in seen:
            raise ValueError(f"{where}: duplicate id {known_id!r}")
        seen.add(str(known_id))
        wiki = raw.get("wiki")
        if not isinstance(wiki, str) or not _WIKI_RE.fullmatch(wiki):
            raise ValueError(f"{where} wiki must be a wiki name such as 'enwiki'")
        page_id = raw.get("page_id")
        if isinstance(page_id, str) and page_id.isascii() and page_id.isdigit():
            page_id = int(page_id)
        page_id = _whole(page_id, f"{where} page_id")
        era = raw.get("era")
        if era is not None and (not isinstance(era, str) or (eras is not None and era not in eras)):
            raise ValueError(f"{where} era {era!r} is not in the declared eras")
        holdout = raw.get("holdout", True)
        if not isinstance(holdout, bool):
            raise ValueError(f"{where} holdout must be true or false")
        out.append(
            {
                "id": known_id,
                "wiki": wiki,
                "page_id": page_id,
                "title": _text(raw.get("title"), f"{where} title", optional=True),
                "url": _text(raw.get("url"), f"{where} url", optional=True),
                "era": era,
                "holdout": holdout,
            }
        )
    return tuple(out)


def _read_traps(path: Path, item_ids: frozenset[str]) -> tuple[dict[str, Any], ...]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for where, raw in _json_lines(path):
        _unknown_keys(raw, _TRAP_KEYS, where)
        trap_id = _text(raw.get("id"), f"{where} id")
        if trap_id in seen:
            raise ValueError(f"{where}: duplicate id {trap_id!r}")
        seen.add(str(trap_id))
        item_id = raw.get("item_id")
        if item_id not in item_ids:
            raise ValueError(f"{where}: unknown item {item_id!r}")
        out.append(
            {
                "id": trap_id,
                "item_id": item_id,
                "kind": _text(raw.get("kind"), f"{where} kind"),
                "url": _text(raw.get("url"), f"{where} url", optional=True),
                "note": _text(raw.get("note"), f"{where} note", optional=True),
            }
        )
    return tuple(out)


# ------------------------------------------------------------------ public API


def load_gold(directory: str | os.PathLike[str]) -> Gold:
    """Read and check a gold folder (contract 13.1): items.yaml plus the optional files.

    Raises ``ValueError`` naming the item (or the file and line) and the key
    for: a missing folder or items.yaml, a remote address, unknown keys,
    duplicate or malformed ids, an ``item_count`` that does not match, a check
    name outside the vocabulary (or in the wrong list), a check without a
    parameter it needs, a kind, era or tag outside its declared list, an
    unreadable date or a window that ends before it starts, a bad
    ``expect_abstain``, and malformed lines in the optional files (an unknown
    item id there counts as malformed).
    """
    folder = _folder(directory)
    items_path = folder / "items.yaml"
    if not items_path.is_file():
        raise ValueError("the gold folder has no items.yaml")
    raw = _load_yaml(items_path)
    if not isinstance(raw, Mapping):
        raise ValueError("items.yaml must be a mapping at the top level")
    _unknown_keys(raw, _TOP_KEYS, "items.yaml")
    for key in _REQUIRED_TOP:
        if key not in raw:
            raise ValueError(f"items.yaml: missing key {key!r}")
    status = _text(raw["status"], "items.yaml status")
    version = _text(raw["version"], "items.yaml version")
    lists = {
        key: tuple(_str_list(raw[key], f"items.yaml {key}"))
        for key in ("kinds", "eras", "adversarial_tags")
    }
    how_values = tuple(_str_list(raw.get("how_values", list(_HOW_VALUES)), "items.yaml how_values"))
    if not how_values or any(how not in _HOW_VALUES for how in how_values):
        raise ValueError(f"items.yaml how_values must be taken from {_HOW_VALUES}")
    vocab = _vocabulary(raw["vocabulary"], how_values)
    if not isinstance(raw["items"], list):
        raise ValueError("items.yaml items must be a list")
    items = tuple(
        _item(entry, index, vocab, lists, how_values) for index, entry in enumerate(raw["items"])
    )
    ids = [item.id for item in items]
    duplicates = sorted({item_id for item_id in ids if ids.count(item_id) > 1})
    if duplicates:
        raise ValueError(f"item {duplicates[0]}: duplicate id")
    if "item_count" in raw and _whole(raw["item_count"], "items.yaml item_count") != len(items):
        raise ValueError(
            f"items.yaml item_count is {raw['item_count']} but the file holds {len(items)} items"
        )
    item_ids = frozenset(ids)
    qrels_path, period_path = folder / "qrels.trec", folder / "period.tsv"
    known_path, traps_path = folder / "known_items.jsonl", folder / "traps.jsonl"
    return Gold(
        status=str(status),
        version=str(version),
        items=items,
        vocabulary=vocab,
        qrels=_read_qrels(qrels_path, item_ids) if qrels_path.is_file() else {},
        period=_read_period(period_path, item_ids) if period_path.is_file() else {},
        known_items=(_read_known_items(known_path, lists["eras"]) if known_path.is_file() else ()),
        traps=_read_traps(traps_path, item_ids) if traps_path.is_file() else (),
    )


def holdout_ids(directory: str | os.PathLike[str]) -> frozenset[str]:
    """The held-out Wikipedia articles of a gold folder, as ``"<wiki>:<page_id>"`` (contract 4.4).

    Reads only ``known_items.jsonl`` (items.yaml is not needed) and returns
    the ids of the known items whose ``holdout`` is true (the default). No
    such file gives an empty set. A missing folder, a remote address, or a
    malformed line raises ``ValueError``; every id returned matches
    ``^[a-z][a-z0-9_]*:[0-9]+$``.
    """
    known_path = _folder(directory) / "known_items.jsonl"
    if not known_path.is_file():
        return frozenset()
    out: set[str] = set()
    for known in _read_known_items(known_path, None):
        if known["holdout"]:
            value = f"{known['wiki']}:{known['page_id']}"
            if not _HOLDOUT_RE.fullmatch(value):
                raise ValueError(f"known item {known['id']!r} gives a malformed holdout id")
            out.add(value)
    return frozenset(out)


def _exact_ts14(value: object) -> str | None:
    """The 14-digit form of an exact capture timestamp (contract 3.2), else None."""
    if not isinstance(value, str):
        return None
    if not (_TS14_RE.fullmatch(value) or "T" in value):
        return None
    return util.to_ts14(value)


def _year(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    if not isinstance(value, str | int):
        return None
    when = util.parse_date(value)
    return None if when is None else when.year


def doc_id(record: Mapping[str, Any]) -> str:
    """The judging id of a pointer: ``"<urlkey>|<capture_ts>"`` or ``"<urlkey_guess>|Y<year>"``.

    With a non-empty ``urlkey`` and an exact ``capture_ts`` (14 digits, or the
    ISO text the store writes: both give the same id) the id is the urlkey and
    the 14-digit capture. Otherwise it is ``surt.urlkey_guess(record["url"])``
    and the year of ``evidence_date``, else of ``capture_ts``, else of
    ``dateline``. Raises ``ValueError`` for a record that is not a mapping, a
    urlkey holding white space, a missing or unusable URL when the guess is
    needed, and a record with no readable date at all.
    """
    if not isinstance(record, Mapping):
        raise ValueError(f"a record must be a mapping, got {type(record).__name__}")
    urlkey = record.get("urlkey")
    if urlkey is not None and (not isinstance(urlkey, str) or any(c.isspace() for c in urlkey)):
        raise ValueError("urlkey must be text without white space")
    ts14 = _exact_ts14(record.get("capture_ts"))
    if urlkey and ts14 is not None:
        return f"{urlkey}|{ts14}"
    url = record.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ValueError("a record without an exact capture needs its url")
    guess = surt.urlkey_guess(util.unwrap_archive_url(url.strip()))
    for key in ("evidence_date", "capture_ts", "dateline"):
        year = _year(record.get(key))
        if year is not None:
            return f"{guess}|Y{year:04d}"
    raise ValueError("a record needs an evidence_date, a capture_ts or a dateline")


def pool(systems: Mapping[str, Mapping[str, Sequence[str]]], k: int = 10) -> dict[str, list[str]]:
    """The judging pool: for each item, the union of every system's top ``k`` doc ids.

    ``systems`` maps a system name to ``{item_id: ranked doc ids}``. A doc id
    repeated in one ranking counts at its first rank. The pool of an item is
    ordered by the best (lowest) rank any system gave the doc, then by the doc
    id; items come in sorted order. ``k`` is a whole number of at least 1.
    Bad shapes raise ``ValueError``.
    """
    _whole(k, "k", low=1)
    if not isinstance(systems, Mapping):
        raise ValueError("systems must map a system name to its rankings")
    best: dict[str, dict[str, int]] = {}
    for name, rankings in systems.items():
        if not isinstance(name, str) or not isinstance(rankings, Mapping):
            raise ValueError("systems must map a system name to {item_id: ranked doc ids}")
        for item_id, ranked in rankings.items():
            if not isinstance(item_id, str) or isinstance(ranked, str | bytes):
                raise ValueError(f"system {name!r}: a ranking is a list of doc ids")
            if not isinstance(ranked, Sequence):
                raise ValueError(f"system {name!r}: a ranking is a list of doc ids")
            ranks = best.setdefault(item_id, {})
            seen: set[str] = set()
            rank = 0
            for doc in ranked:
                if not isinstance(doc, str) or not doc:
                    raise ValueError(f"system {name!r} item {item_id}: a doc id is non-empty text")
                if doc in seen:
                    continue
                seen.add(doc)
                if rank >= k:
                    break
                if doc not in ranks or rank < ranks[doc]:
                    ranks[doc] = rank
                rank += 1
    return {
        item_id: [doc for doc, _ in sorted(best[item_id].items(), key=lambda p: (p[1], p[0]))]
        for item_id in sorted(best)
    }
