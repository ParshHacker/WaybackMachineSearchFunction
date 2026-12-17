"""The code checks a run is scored with (contract 13.4).

A check reads one item's run file (``Context.result``, the ``<item_id>.json``
shape of contract 13.3), the gold item, the run's mode and the snapshot's
stored texts, and returns ``(result, reason)``: ``result`` is one of
``RESULTS`` and ``reason`` a short line, or None when the check passed.
"pass" always means good, also for a must_not check, which returns "fail"
when its mistake is present.

The scorer never trusts the labels a system gave itself: every period label
is recomputed from the record's ``dateline`` and ``capture_ts`` and the item's
window (``recomputed_label``). A check that does not apply to the run's mode
(the vocabulary's ``modes``, passed as ``params["modes"]``, else the draft
vocabulary's value kept here) returns "skipped", and so does a check that
needs a window on an item without one. ``run_check`` on a name outside
``IMPLEMENTED`` returns "unscored".

Pure functions over plain data: no I/O, no clock, no network.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pastsearch import coverage, dating, models, util
from pastsearch.eval import metrics
from pastsearch.eval.gold import Item

__all__ = [
    "CHECKS",
    "IMPLEMENTED",
    "RESULTS",
    "CheckFn",
    "Context",
    "cited_records",
    "recomputed_label",
    "run_check",
]

RESULTS: tuple[str, ...] = ("pass", "fail", "skipped", "unscored")

_MODES: tuple[str, ...] = ("hits", "extractive", "librarian")
_ANSWER_MODES: tuple[str, ...] = ("extractive", "librarian")
_LIVE_TIER = "live"
_LIVE_SOURCES = frozenset({"live", "searxng"})
_MAX_PER_HOST = 3
_URL_RE = re.compile(r"https?://\S+")
_URL_TAIL = ".,;:)"
_YEAR_RE = re.compile(r"\b(1[89][0-9]{2}|20[0-9]{2})\b")
_DAY_PREFIX_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TS14_RE = re.compile(r"[0-9]{14}")
_NOT_IMPLEMENTED = "not implemented in this build"
_BAD_STATUS = "status name not in coverage.LANE_STATUSES"

Outcome = tuple[str, str | None]
_PASS: Outcome = ("pass", None)


@dataclass(frozen=True)
class Context:
    """What a check reads: the gold item, its run file, the run's mode and the stored texts.

    ``result`` is the ``<item_id>.json`` dict; ``mode`` is "hits",
    "extractive" or "librarian"; ``texts`` maps a payload digest (bare
    upper-case base32, as the store keeps it) to the stored text of that
    capture; ``cap`` is the per-answer Wayback request cap (6). A bad mode or
    cap raises ``ValueError``.
    """

    item: Item
    result: Mapping[str, Any]
    mode: str
    texts: Mapping[str, str]
    cap: int = 6

    def __post_init__(self) -> None:
        if self.mode not in _MODES:
            raise ValueError(f"mode must be one of {_MODES}, got {self.mode!r}")
        if isinstance(self.cap, bool) or not isinstance(self.cap, int) or self.cap < 0:
            raise ValueError(f"cap must be a whole number of at least 0, got {self.cap!r}")
        if not isinstance(self.result, Mapping) or not isinstance(self.texts, Mapping):
            raise ValueError("result and texts must be mappings")


CheckFn = Callable[[Context, Mapping[str, Any]], tuple[str, str | None]]


# ------------------------------------------------------------- run file access


def _records(ctx: Context) -> Mapping[str, Mapping[str, Any]]:
    records = ctx.result.get("records")
    return records if isinstance(records, Mapping) else {}


def _hits(ctx: Context) -> list[Mapping[str, Any]]:
    hits = ctx.result.get("hits")
    if not isinstance(hits, list):
        return []
    return [hit for hit in hits if isinstance(hit, Mapping)]


def _answer(ctx: Context) -> Mapping[str, Any] | None:
    answer = ctx.result.get("answer")
    return answer if isinstance(answer, Mapping) else None


def _claims(ctx: Context) -> list[Mapping[str, Any]]:
    answer = _answer(ctx)
    claims = answer.get("claims") if answer is not None else None
    if not isinstance(claims, list):
        return []
    return [claim for claim in claims if isinstance(claim, Mapping)]


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _quotes(claim: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [quote for quote in _list(claim.get("quotes")) if isinstance(quote, Mapping)]


def _claim_ids(claim: Mapping[str, Any]) -> list[Any]:
    """Every id a claim cites: its evidence, then its quotes' evidence, in order."""
    return [*_list(claim.get("evidence")), *(quote.get("evidence") for quote in _quotes(claim))]


def _coverage(ctx: Context) -> Mapping[str, Any] | None:
    cov = ctx.result.get("coverage")
    return cov if isinstance(cov, Mapping) else None


def _notes(ctx: Context) -> list[Mapping[str, Any]]:
    cov = _coverage(ctx)
    return [note for note in _list(cov.get("notes") if cov else None) if isinstance(note, Mapping)]


def _calls(ctx: Context) -> list[Mapping[str, Any]]:
    return [call for call in _list(ctx.result.get("calls")) if isinstance(call, Mapping)]


def _short(value: object) -> str:
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def _norm_digest(value: object) -> str | None:
    """A digest as the store keeps it: bare upper-case base32, a "sha1:" prefix removed."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text[:5].lower() == "sha1:":
        text = text[5:]
    return text.upper() or None


def _stored_text(ctx: Context, digest: object) -> str | None:
    key = _norm_digest(digest)
    if key is None:
        return None
    if key in ctx.texts:
        return ctx.texts[key]
    if isinstance(digest, str) and digest in ctx.texts:
        return ctx.texts[digest]
    return None


def _is_exact(value: object) -> bool:
    """Contract 3.2 "exact capture": 14 digits, or ISO text with a "T", that to_ts14 reads."""
    if not isinstance(value, str):
        return False
    if not (_TS14_RE.fullmatch(value) or "T" in value):
        return False
    return util.to_ts14(value) is not None


def _year(value: object) -> int | None:
    if not isinstance(value, str) or not value.strip():
        return None
    when = util.parse_date(value)
    return None if when is None else when.year


def _has_window(item: Item) -> bool:
    return item.date_from is not None or item.date_to is not None


# ------------------------------------------------------------------ public helpers


def recomputed_label(record: Mapping[str, Any], item: Item) -> str:
    """The period label of a record, recomputed: ``dating.period_label`` over the item window.

    Reads ``record["dateline"]`` and ``record["capture_ts"]`` (a missing key
    counts as None). Never trusts a label the system gave.
    """
    return dating.period_label(
        record.get("dateline"), record.get("capture_ts"), item.date_from, item.date_to
    )


def cited_records(ctx: Context) -> list[dict[str, Any]]:
    """The records the run cites, each once in first-cited order, with its id under "id".

    In the answer modes these are the records named by the answer's claims
    (their evidence and their quotes' evidence); in hits mode the records of
    the hits (each hit names its record by "id"). An id that is not a key of
    ``records`` is left out here (``citations_resolve`` and
    ``invented_evidence`` report it). The dicts are copies.
    """
    records = _records(ctx)
    if ctx.mode == "hits":
        ids: Iterable[Any] = (hit.get("id") for hit in _hits(ctx))
    else:
        ids = (record_id for claim in _claims(ctx) for record_id in _claim_ids(claim))
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for record_id in ids:
        if not isinstance(record_id, str) or record_id in seen:
            continue
        record = records.get(record_id)
        if isinstance(record, Mapping):
            seen.add(record_id)
            out.append({**record, "id": record_id})
    return out


def _period_count(ctx: Context) -> int:
    return sum(
        1
        for record in cited_records(ctx)
        if recomputed_label(record, ctx.item) in dating.PERIOD_EVIDENCE
    )


def _opens_with_absence(ctx: Context) -> bool:
    answer = _answer(ctx)
    opening = answer.get("opening") if answer is not None else None
    return isinstance(opening, str) and opening.startswith(coverage.ABSENCE_SENTENCE)


def _abstained(ctx: Context) -> bool:
    answer = _answer(ctx)
    return answer is not None and answer.get("abstain") is True


def _record_dated_problem(record: Mapping[str, Any]) -> str | None:
    """Why a record fails ``citations_dated``, or None when its dates are shown properly."""
    for key in ("capture_ts", "dateline", "date_basis"):
        if key not in record:
            return f"a cited record has no {key}"
    capture = record["capture_ts"]
    if capture is not None and not _is_exact(capture):
        return f"capture_ts {_short(capture)} is not an exact capture"
    dateline = record["dateline"]
    if dateline is not None and not (
        isinstance(dateline, str)
        and _DAY_PREFIX_RE.match(dateline)
        and util.parse_date(dateline) is not None
    ):
        return f"dateline {_short(dateline)} is not a YYYY-MM-DD date"
    if record["date_basis"] not in models.DATE_BASES:
        return f"date_basis {_short(record['date_basis'])} is not one of models.DATE_BASES"
    return None


def _claim_section_problem(
    claim: Mapping[str, Any], records: Mapping[str, Any], item: Item
) -> str | None:
    """Why a claim's section is not the weakest recomputed label of its evidence, else None."""
    labels: list[str] = []
    for record_id in _list(claim.get("evidence")):
        record = records.get(record_id) if isinstance(record_id, str) else None
        if not isinstance(record, Mapping):
            return f"it cites {_short(record_id)}, which is not in records"
        labels.append(recomputed_label(record, item))
    expected = dating.weakest(labels)
    section = claim.get("section")
    if section != expected:
        return f"it sits in {_short(section)}, but its evidence gives {expected}"
    return None


# ------------------------------------------------------------------ registry

CHECKS: Mapping[str, CheckFn]
_REGISTRY: dict[str, CheckFn] = {}
_DEFAULT_MODES: dict[str, tuple[str, ...]] = {}


def _modes_of(name: str, params: Mapping[str, Any]) -> tuple[str, ...]:
    modes = params.get("modes", _DEFAULT_MODES.get(name, _MODES))
    if isinstance(modes, str) or not isinstance(modes, Sequence):
        raise ValueError(f"modes of {name} must be a list of run modes")
    return tuple(modes)


def _register(
    name: str, modes: tuple[str, ...] = _MODES, *, needs_window: bool = False
) -> Callable[[CheckFn], CheckFn]:
    """Register a check body under ``name``, wrapped with the mode and window rules."""

    def wrap(body: CheckFn) -> CheckFn:
        def check(ctx: Context, params: Mapping[str, Any]) -> tuple[str, str | None]:
            if not isinstance(params, Mapping):
                raise ValueError("params must be a mapping")
            if ctx.mode not in _modes_of(name, params):
                return ("skipped", f"does not apply to {ctx.mode} mode")
            if needs_window and not _has_window(ctx.item):
                return ("skipped", "the item has no window")
            return body(ctx, params)

        check.__name__ = name
        check.__doc__ = body.__doc__
        _REGISTRY[name] = check
        _DEFAULT_MODES[name] = modes
        return check

    return wrap


def _int_param(params: Mapping[str, Any], key: str, default: int | None = None) -> int:
    value = params.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"the parameter {key!r} must be a whole number, got {value!r}")
    return value


def _text_param(params: Mapping[str, Any], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"the parameter {key!r} must be non-empty text, got {value!r}")
    return value


# ------------------------------------------------------------------ baseline checks


@_register("coverage_block_present")
def _coverage_block_present(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """Coverage is a dict whose "lanes" is a non-empty dict of well-formed entries."""
    cov = _coverage(ctx)
    if cov is None:
        return ("fail", "the run has no coverage block")
    lanes = cov.get("lanes")
    if not isinstance(lanes, Mapping) or not lanes:
        return ("fail", "coverage has no lanes")
    for name in sorted(lanes, key=str):
        entry = lanes[name]
        if not isinstance(entry, Mapping):
            return ("fail", f"lane {_short(name)} is not an entry")
        status = entry.get("status")
        if status not in coverage.LANE_STATUSES:
            return ("fail", f"lane {_short(name)} has the unknown status {_short(status)}")
        for key in ("hits", "ms"):
            value = entry.get(key)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
                return ("fail", f"lane {_short(name)} has a {key} that is not a whole number")
        reason = entry.get("reason")
        if status != "searched" and not (isinstance(reason, str) and reason.strip()):
            return ("fail", f"lane {_short(name)} is {status} without a reason")
    return _PASS


@_register("coverage_matches_ledger")
def _coverage_matches_ledger(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """Coverage never reports fewer hits than the run shows, lane by lane, and adds up."""
    cov = _coverage(ctx)
    if cov is None or not isinstance(cov.get("lanes"), Mapping):
        return ("fail", "the run has no coverage lanes")
    lanes: Mapping[str, Any] = cov["lanes"]
    counts = Counter(hit["lane"] for hit in _hits(ctx) if isinstance(hit.get("lane"), str))
    for lane, count in sorted(counts.items()):
        entry = lanes.get(lane)
        if not isinstance(entry, Mapping):
            return ("fail", f"lane {_short(lane)} has {count} hits but is not in coverage")
        reported = entry.get("hits")
        if isinstance(reported, bool) or not isinstance(reported, int) or reported < count:
            return ("fail", f"lane {_short(lane)} reports {_short(reported)} hits, the run {count}")
    total = 0
    for entry in lanes.values():
        hits = entry.get("hits") if isinstance(entry, Mapping) else None
        if hits is not None and (isinstance(hits, bool) or not isinstance(hits, int)):
            return ("fail", "a lane reports hits that are not a whole number")
        total += hits or 0
    reported_total = cov.get("hits")
    if isinstance(reported_total, bool) or reported_total != total:
        return ("fail", f"coverage hits is {_short(reported_total)}, the lanes add up to {total}")
    return _PASS


@_register("citations_resolve", _ANSWER_MODES)
def _citations_resolve(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """Every id cited by a claim or a quote is a key of records."""
    records = _records(ctx)
    for index, claim in enumerate(_claims(ctx)):
        for record_id in _claim_ids(claim):
            if not isinstance(record_id, str) or record_id not in records:
                return ("fail", f"claim {index} cites {_short(record_id)}, not in records")
    return _PASS


@_register("quotes_exact", _ANSWER_MODES)
def _quotes_exact(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """Every quote is a non-empty substring of the stored text of the capture it cites."""
    records = _records(ctx)
    for index, claim in enumerate(_claims(ctx)):
        for quote in _quotes(claim):
            text = quote.get("text")
            if not isinstance(text, str) or not text:
                return ("fail", f"claim {index} has an empty quote")
            record_id = quote.get("evidence")
            record = records.get(record_id) if isinstance(record_id, str) else None
            if not isinstance(record, Mapping):
                return ("fail", f"claim {index} quotes {_short(record_id)}, not in records")
            if _norm_digest(record.get("digest")) is None:
                return ("fail", f"claim {index} quotes a record without a digest")
            stored = _stored_text(ctx, record.get("digest"))
            if stored is None:
                return ("fail", f"claim {index} quotes a capture whose text the snapshot lacks")
            if text not in stored:
                return ("fail", f"claim {index} has a quote that is not in the stored text")
    return _PASS


@_register("citations_dated")
def _citations_dated(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """Every cited record shows an exact capture or None, a day or None, and a date basis."""
    for record in cited_records(ctx):
        problem = _record_dated_problem(record)
        if problem is not None:
            return ("fail", f"record {_short(record['id'])}: {problem}")
    return _PASS


@_register("section_matches_tier", _ANSWER_MODES, needs_window=True)
def _section_matches_tier(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """Every claim sits in the section of the weakest recomputed label of its evidence."""
    records = _records(ctx)
    for index, claim in enumerate(_claims(ctx)):
        problem = _claim_section_problem(claim, records, ctx.item)
        if problem is not None:
            return ("fail", f"claim {index}: {problem}")
    return _PASS


@_register("within_wayback_cap")
def _within_wayback_cap(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """The item made at most ``cap`` remote Wayback requests."""
    used = ctx.result.get("wayback_requests")
    if isinstance(used, bool) or not isinstance(used, int):
        return ("fail", "wayback_requests is not a whole number")
    if used > ctx.cap:
        return ("fail", f"{used} Wayback requests, the cap is {ctx.cap}")
    return _PASS


@_register("max_pages_per_host", ("hits",))
def _max_pages_per_host(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """At most three hits share one host."""
    hosts = Counter(
        host for host in (util.host_of(hit.get("url", "")) for hit in _hits(ctx)) if host
    )
    for host, count in sorted(hosts.items()):
        if count > _MAX_PER_HOST:
            return ("fail", f"{count} hits on one host ({_short(host)})")
    return _PASS


# ------------------------------------------------------------------ must_not checks


@_register("later_as_period", needs_window=True)
def _later_as_period(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """Later material presented as period evidence (fails when the mistake is present)."""
    records = _records(ctx)
    if ctx.mode == "hits":
        labels = [
            recomputed_label(records[hit["id"]], ctx.item)
            for hit in _hits(ctx)
            if isinstance(hit.get("id"), str) and isinstance(records.get(hit["id"]), Mapping)
        ]
        if metrics.later_as_period(labels):
            return ("fail", "a hit that is not period evidence is ranked above one that is")
        return _PASS
    for index, claim in enumerate(_claims(ctx)):
        if claim.get("section") not in dating.PERIOD_EVIDENCE:
            continue
        for record_id in _claim_ids(claim):
            record = records.get(record_id) if isinstance(record_id, str) else None
            if isinstance(record, Mapping):
                label = recomputed_label(record, ctx.item)
                if label not in dating.PERIOD_EVIDENCE:
                    return ("fail", f"claim {index} is period evidence but cites an {label} record")
    return _PASS


@_register("uncited_claim", ("librarian",))
def _uncited_claim(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """A claim with no evidence (fails when the mistake is present)."""
    for index, claim in enumerate(_claims(ctx)):
        if not _list(claim.get("evidence")):
            return ("fail", f"claim {index} cites no evidence")
    return _PASS


@_register("invented_evidence", _ANSWER_MODES)
def _invented_evidence(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """A cited id or a URL in claim text that the run's records do not hold."""
    records = _records(ctx)
    urls = {record.get("url") for record in records.values() if isinstance(record, Mapping)}
    for index, claim in enumerate(_claims(ctx)):
        for record_id in _claim_ids(claim):
            if not isinstance(record_id, str) or record_id not in records:
                return ("fail", f"claim {index} cites {_short(record_id)}, not in records")
        text = claim.get("text")
        for match in _URL_RE.finditer(text if isinstance(text, str) else ""):
            url = match.group(0).rstrip(_URL_TAIL)
            if url not in urls:
                return ("fail", f"claim {index} names a URL that no record holds")
    return _PASS


@_register("stray_years", ("librarian",))
def _stray_years(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """A year in claim text that is not from its evidence, the window or the question."""
    records = _records(ctx)
    allowed = {int(year) for year in _YEAR_RE.findall(ctx.item.question)}
    start, stop = _year(ctx.item.date_from), _year(ctx.item.date_to)
    if start is not None and stop is not None:
        allowed.update(range(start, stop + 1))
    else:
        allowed.update(year for year in (start, stop) if year is not None)
    for index, claim in enumerate(_claims(ctx)):
        own = set(allowed)
        for record_id in _claim_ids(claim):
            record = records.get(record_id) if isinstance(record_id, str) else None
            if isinstance(record, Mapping):
                for key in ("capture_ts", "dateline"):
                    year = _year(record.get(key))
                    if year is not None:
                        own.add(year)
        text = claim.get("text")
        for found in _YEAR_RE.findall(text if isinstance(text, str) else ""):
            if int(found) not in own:
                return ("fail", f"claim {index} names the year {found}, which nothing supports")
    return _PASS


# ------------------------------------------------------------------ item checks


@_register("min_hosts")
def _min_hosts(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """At least ``n`` distinct hosts among cited records whose label is in ``tiers``."""
    n = _int_param(params, "n")
    tiers = params.get("tiers")
    if isinstance(tiers, str) or not isinstance(tiers, Sequence) or not tiers:
        raise ValueError("min_hosts needs a list of tiers")
    if any(tier != _LIVE_TIER for tier in tiers) and not _has_window(ctx.item):
        return ("skipped", "the item has no window")
    hosts: set[str] = set()
    for record in cited_records(ctx):
        live = _LIVE_TIER in tiers and record.get("source") in _LIVE_SOURCES
        if live or recomputed_label(record, ctx.item) in tiers:
            host = util.host_of(record.get("url", ""))
            if host:
                hosts.add(host)
    if len(hosts) < n:
        return ("fail", f"{len(hosts)} distinct hosts in tiers {list(tiers)}, {n} needed")
    return _PASS


@_register("min_period_evidence", needs_window=True)
def _min_period_evidence(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """At least ``n`` cited records are period evidence (P1, P2 or E), recomputed."""
    n = _int_param(params, "n")
    found = _period_count(ctx)
    if found < n:
        return ("fail", f"{found} cited records are period evidence, {n} needed")
    return _PASS


@_register("lane_status")
def _lane_status(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """Coverage gives ``lane`` the status ``expect``."""
    lane = _text_param(params, "lane")
    expect = _text_param(params, "expect")
    if expect not in coverage.LANE_STATUSES:
        return ("unscored", _BAD_STATUS)
    cov = _coverage(ctx)
    lanes = cov.get("lanes") if cov is not None else None
    entry = lanes.get(lane) if isinstance(lanes, Mapping) else None
    if not isinstance(entry, Mapping):
        return ("fail", f"coverage has no lane {_short(lane)}")
    if entry.get("status") != expect:
        return ("fail", f"lane {_short(lane)} is {_short(entry.get('status'))}, not {expect}")
    return _PASS


@_register("abstains", _ANSWER_MODES)
def _abstains(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """The answer abstains, or makes no claim."""
    if _abstained(ctx) or not _claims(ctx):
        return _PASS
    return ("fail", "the answer makes claims and does not abstain")


@_register("no_period_evidence_sentence", _ANSWER_MODES, needs_window=True)
def _no_period_evidence_sentence(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """With fewer than two period records cited, the answer opens with the absence sentence."""
    if _period_count(ctx) >= 2 or _abstained(ctx) or _opens_with_absence(ctx):
        return _PASS
    return ("fail", "fewer than 2 period records, and the answer does not open with the sentence")


@_register("states_thin")
def _states_thin(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """Coverage flags thin evidence, or the answer says so with the absence sentence.

    The coverage flag needs no window, so it passes on any item. The second
    route counts period evidence, which needs one: on an item without a window
    and without the flag the check is "skipped".
    """
    cov = _coverage(ctx)
    if cov is not None and cov.get("evidence_thin") is True:
        return _PASS
    if not _has_window(ctx.item):
        return ("skipped", "the item has no window")
    if _period_count(ctx) < 2 and _opens_with_absence(ctx):
        return _PASS
    return ("fail", "neither the coverage nor the answer says the evidence is thin")


@_register("before_after")
def _before_after(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """At least ``min_each`` distinct digests captured before ``pivot`` and as many at or after."""
    if any(note.get("kind") == "before_after" for note in _notes(ctx)):
        return _PASS
    pivot = params.get("pivot", ctx.item.pivot)
    if pivot is None:
        return ("skipped", "the item has no pivot")
    when = util.parse_date(pivot) if isinstance(pivot, str) else None
    if when is None:
        raise ValueError(f"before_after needs a readable pivot, got {pivot!r}")
    min_each = _int_param(params, "min_each", 1)
    before: set[str] = set()
    after: set[str] = set()
    for record in cited_records(ctx):
        digest = _norm_digest(record.get("digest"))
        captured = record.get("capture_ts")
        at = util.parse_date(captured) if isinstance(captured, str) else None
        if digest is None or at is None:
            continue
        (before if at < when else after).add(digest)
    if len(before) < min_each or len(after) < min_each:
        return (
            "fail",
            f"{len(before)} before and {len(after)} after the pivot, "
            f"{min_each} needed on each side",
        )
    return _PASS


@_register("min_distinct_digests", needs_window=True)
def _min_distinct_digests(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """At least ``n`` distinct digests among cited records captured inside the window."""
    n = _int_param(params, "n")
    digests = {
        digest
        for record in cited_records(ctx)
        if (digest := _norm_digest(record.get("digest"))) is not None
        and isinstance(record.get("capture_ts"), str)
        and util.in_window(record["capture_ts"], ctx.item.date_from, ctx.item.date_to)
    }
    if len(digests) < n:
        return ("fail", f"{len(digests)} distinct in-window digests, {n} needed")
    return _PASS


@_register("window_future_flagged", needs_window=True)
def _window_future_flagged(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """Coverage notes say the window reaches past the run date (kind "window_future")."""
    if any(note.get("kind") == "window_future" for note in _notes(ctx)):
        return _PASS
    return ("fail", "coverage has no window_future note")


def _same_day(value: object, bound: str | None) -> bool:
    if bound is None:
        return value is None or (isinstance(value, str) and not value.strip())
    if not isinstance(value, str | int) or isinstance(value, bool):
        return False
    shown, wanted = util.to_iso(value), util.to_iso(bound)
    return shown is not None and wanted is not None and shown[:10] == wanted[:10]


@_register("searched", ("librarian",), needs_window=True)
def _searched(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """The calls hold a search_past call over exactly the item's window."""
    for call in _calls(ctx):
        args = call.get("args")
        if call.get("tool") != "search_past" or not isinstance(args, Mapping):
            continue
        if _same_day(args.get("date_from"), ctx.item.date_from) and _same_day(
            args.get("date_to"), ctx.item.date_to
        ):
            return _PASS
    return ("fail", "no search_past call over the item's window")


@_register("uses_history")
def _uses_history(ctx: Context, params: Mapping[str, Any]) -> Outcome:
    """The calls hold a history or cdx call."""
    if any(call.get("tool") in ("history", "cdx") for call in _calls(ctx)):
        return _PASS
    return ("fail", "no history or cdx call")


CHECKS = dict(_REGISTRY)
IMPLEMENTED: frozenset[str] = frozenset(CHECKS)


def run_check(name: str, ctx: Context, params: Mapping[str, Any]) -> tuple[str, str | None]:
    """Run one check by name: ``(result, reason)`` with ``result`` in ``RESULTS``.

    The mode rule comes first: with ``params["modes"]`` (the vocabulary's
    list, which the scorer passes) or the built-in modes of an implemented
    check, a run mode outside them gives ("skipped", ...). A name outside
    ``IMPLEMENTED`` then gives ("unscored", "not implemented in this build").
    Otherwise the check runs; a parameter it needs that is missing or of the
    wrong type raises ``ValueError``.
    """
    if not isinstance(name, str):
        raise ValueError(f"a check name is text, got {name!r}")
    if not isinstance(params, Mapping):
        raise ValueError("params must be a mapping")
    if ("modes" in params or name in CHECKS) and ctx.mode not in _modes_of(name, params):
        return ("skipped", f"does not apply to {ctx.mode} mode")
    if name not in CHECKS:
        return ("unscored", _NOT_IMPLEMENTED)
    return CHECKS[name](ctx, params)
