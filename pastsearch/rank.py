"""Ranking: one ordered list of hits from what every lane found (DESIGN 3.3, steps 4 to 6).

Each lane scores its own hits in its own units (BM25 for the store, a rank
fraction for Arquivo.pt and Hacker News, a tag match for Delicious), so the
scores cannot be compared across lanes. ``rank`` therefore works in this order:

1. every hit is labelled again for the window (``Window.label``);
2. inside each lane the hits are sorted by the lane's own score;
3. in ``gated`` mode a hit below ``FLOOR_RATIO`` of its lane's best score is
   dropped. The floor works on lane scores, before fusion: reciprocal-rank
   scores are rank-only, so a floor set on them would keep every hit;
4. each surviving hit gets its rank inside its lane;
5. hits of one address (``util.url_key``) from all lanes are merged into one,
   with a reciprocal-rank-fusion score (``RRF_K``, per-lane weights) and an
   agreement bonus counted per signal *family*, not per lane: Delicious and
   Hacker News are one crowd, so the two of them agreeing is one signal;
6. the merged hits are ordered by period tier first (``TIER_ORDER``), so a
   later copy is never ranked above period evidence by relevance alone, then
   by fused score;
7. at most ``VOICE_CAP`` hits per voice are kept.

A merged hit keeps the page of its representative entry, the one with the
strongest period label, with that page's own capture and dateline: one lane's
signal never upgrades another's page (DESIGN invariant 2). Its evidence fields
come from the entry with the most evidence (a Delicious bookmark count, an HN
post count).

This module must never do I/O, read a clock, touch the network or the store,
or change the hits it is given.
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType

from pastsearch.dating import PERIOD_ORDER
from pastsearch.lanes import Window, hit_id_for
from pastsearch.models import Hit
from pastsearch.util import parse_date, url_key
from pastsearch.voice import voice_key

__all__ = [
    "AGREEMENT_BONUS",
    "DEFAULT_WEIGHTS",
    "FAMILY",
    "FLOOR_RATIO",
    "RANK_MODES",
    "RRF_K",
    "TIER_ORDER",
    "VOICE_CAP",
    "rank",
    "voice_group",
]

# The k of reciprocal-rank fusion (DESIGN 3.3: k=60).
RRF_K = 60
# A hit whose lane score is below this fraction of its lane's best is dropped (gated mode).
FLOOR_RATIO = 0.25
# At most this many hits per voice.
VOICE_CAP = 3
# Added to the fused score for each signal family beyond the first that found the address.
AGREEMENT_BONUS = 0.01
RANK_MODES: tuple[str, ...] = ("gated", "brief")
# Period tiers, strongest first. "gated" is dating.PERIOD_ORDER (P3 below E: a later copy
# is never period evidence); "brief" is the build brief's order, with P3 above E.
TIER_ORDER: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "gated": PERIOD_ORDER,
        "brief": ("P1", "P2", "P3", "E", "B", "L", "U"),
    }
)
# Lane weights in the fusion; a lane missing from the weights in use has weight 1.0.
DEFAULT_WEIGHTS: Mapping[str, float] = MappingProxyType(
    {"local": 1.0, "arquivo": 1.0, "delicious": 0.8, "hn": 0.8}
)
# The signal family of each lane; Delicious and HN are one crowd (DESIGN 3.3).
# A lane missing here is a family of its own.
FAMILY: Mapping[str, str] = MappingProxyType(
    {
        "local": "text",
        "bulk": "text",
        "live": "text",
        "arquivo": "archive",
        "wayback": "archive",
        "commoncrawl": "archive",
        "delicious": "crowd",
        "hn": "crowd",
    }
)

# An evidence date that is missing or unreadable sorts after every readable one.
_NO_DATE = datetime.max


def voice_group(hit: Hit) -> str:
    """The voice a hit counts against for the voice cap and the per-voice ceilings.

    ``hit.voice`` when it is set (``finish_hits`` sets it); otherwise
    ``voice.voice_key(page.url)``, or the page's ``url_key`` when the voice
    key cannot be read, or the URL itself when it has no key. Never raises
    for a ``models.Hit``.
    """
    if hit.voice:
        return hit.voice
    try:
        return voice_key(hit.page.url)
    except ValueError:
        return url_key(hit.page.url) or hit.page.url


def _group_key(hit: Hit) -> str:
    """The address a hit is merged under: its ``url_key`` (the URL itself when it has none)."""
    return url_key(hit.page.url) or hit.page.url


def _check_weights(weights: object) -> dict[str, float]:
    if not isinstance(weights, Mapping):
        raise ValueError(f"weights must be a mapping of lane name to weight, got {weights!r}")
    checked: dict[str, float] = {}
    for name, value in weights.items():
        if not isinstance(name, str) or not name:
            raise ValueError(f"a weight's lane name must be text, got {name!r}")
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError(f"the weight of lane {name!r} must be a number, got {value!r}")
        number = float(value)
        if not math.isfinite(number) or number < 0:
            raise ValueError(f"the weight of lane {name!r} must be finite and >= 0, got {value!r}")
        checked[name] = number
    return checked


def _check_lane_results(lane_results: object) -> dict[str, list[Hit]]:
    if not isinstance(lane_results, Mapping):
        raise ValueError("lane_results must be a mapping of lane name to its hits")
    checked: dict[str, list[Hit]] = {}
    for name, hits in lane_results.items():
        if not isinstance(name, str) or not name:
            raise ValueError(f"a lane name must be text, got {name!r}")
        if isinstance(hits, str | bytes | Mapping) or not isinstance(hits, Iterable):
            raise ValueError(f"the hits of lane {name!r} must be a list of models.Hit")
        rows = list(hits)
        for hit in rows:
            if not isinstance(hit, Hit):
                raise ValueError(f"lane {name!r} holds a {type(hit).__name__}, not a models.Hit")
            if hit.lane != name:
                raise ValueError(f"lane {name!r} holds a hit of lane {hit.lane!r}")
        checked[name] = rows
    return checked


def _lane_order(hit: Hit) -> tuple[float, str, str, str, str]:
    """Best lane score first, then by address; the rest only makes equal scores deterministic."""
    page = hit.page
    return (-hit.score, _group_key(hit), page.capture_ts or "", page.dateline or "", page.url)


def _evidence_time(hit: Hit) -> datetime:
    when = parse_date(hit.evidence_date) if hit.evidence_date else None
    return _NO_DATE if when is None else when.replace(tzinfo=None)


def _has_evidence(hit: Hit) -> bool:
    return hit.evidence_count > 0 or hit.evidence_date is not None or hit.evidence_basis is not None


@dataclass(frozen=True)
class _Entry:
    """One hit as one lane ranked it."""

    hit: Hit
    rank: int


def _merge(
    group: list[_Entry], weight: Mapping[str, float], tiers: tuple[str, ...]
) -> tuple[Hit, float]:
    """The merged hit of one address and its fused score (before the bonus is added to it)."""
    best_rank: dict[str, int] = {}
    for entry in group:
        lane = entry.hit.lane
        best_rank[lane] = min(entry.rank, best_rank.get(lane, entry.rank))
    rrf = sum(weight.get(lane, 1.0) / (RRF_K + rank) for lane, rank in best_rank.items())

    # The representative: strongest label, then heavier lane, then lane name, then best rank.
    rep = min(
        group,
        key=lambda e: (
            tiers.index(e.hit.label),
            -weight.get(e.hit.lane, 1.0),
            e.hit.lane,
            e.rank,
            e.hit.page.capture_ts or "",
            e.hit.page.dateline or "",
            e.hit.page.url,
        ),
    ).hit

    merged_lanes = sorted({name for e in group for name in [*e.hit.page.lanes, e.hit.lane]})
    families = sorted({FAMILY.get(name, name) for name in merged_lanes})
    bonus = AGREEMENT_BONUS * (len(families) - 1)

    with_evidence = [e.hit for e in group if _has_evidence(e.hit)]
    if with_evidence:
        source = min(
            with_evidence,
            key=lambda h: (-h.evidence_count, _evidence_time(h), h.lane, h.evidence_date or ""),
        )
        evidence = (source.evidence_date, source.evidence_basis, source.evidence_count)
    else:
        evidence = (None, None, 0)

    extra = dict(rep.extra)
    extra.update({"lanes": merged_lanes, "families": families, "rrf": rrf})
    page = dataclasses.replace(rep.page, lanes=merged_lanes)
    merged = dataclasses.replace(
        rep,
        page=page,
        score=rrf + bonus,
        evidence_date=evidence[0],
        evidence_basis=evidence[1],
        evidence_count=evidence[2],
        hit_id=hit_id_for(page),
        extra=extra,
    )
    return merged, rrf + bonus


def rank(
    lane_results: Mapping[str, Sequence[Hit]],
    window: Window,
    weights: Mapping[str, float] | None = None,
    rank_mode: str = "gated",
) -> list[Hit]:
    """One list of hits, best first, from each lane's hits (``{lane name: hits}``).

    Steps (DESIGN 3.3, steps 4 to 6), all pure:

    1. every hit is labelled again, ``window.label(page.dateline, page.capture_ts)``
       (idempotent after ``lanes.finish_hits``);
    2. inside each lane, hits are sorted by ``score`` descending, then ``url_key``;
    3. ``gated`` mode only: when the lane's top score is above 0, hits scoring
       below ``FLOOR_RATIO`` times it are dropped (on lane scores, before fusion;
       ``brief`` mode has no floor);
    4. each surviving hit gets its 1-based rank ``r`` in its lane;
    5. hits are merged by ``url_key``. A lane counts once per address, at its
       best rank: ``rrf = sum(weight(lane) / (RRF_K + r))``. The representative
       is the entry with the strongest label in ``TIER_ORDER[rank_mode]`` (ties:
       the heavier lane, then the lane name); its page keeps its own capture
       and dateline, and its ``lanes`` become the sorted union of every entry's
       ``page.lanes`` and ``lane``. The evidence fields come from the entry with
       the highest ``evidence_count`` (ties: the earliest ``evidence_date``); an
       address with no evidence keeps None, None and 0. The bonus is
       ``AGREEMENT_BONUS * (families - 1)``, families being ``FAMILY`` of the
       merged lanes;
    6. order: tier, then ``-(rrf + bonus)``, then ``url_key``;
    7. at most ``VOICE_CAP`` hits per voice (``voice_group``), in that order.

    Each hit returned is a new ``Hit`` with ``score = rrf + bonus``,
    ``hit_id = lanes.hit_id_for(page)`` and ``extra`` updated with ``lanes``,
    ``families`` (both sorted) and ``rrf``. The same input in any order gives
    the same output. ``weights`` None means ``DEFAULT_WEIGHTS``; a lane missing
    from the weights in use has weight 1.0. A lane may be missing from
    ``lane_results`` or have no hits.

    Raises ``ValueError`` for an unknown ``rank_mode``, a ``window`` that is
    not a ``lanes.Window``, a weight that is not a finite number >= 0, hits
    that are not ``models.Hit``, or a key of ``lane_results`` that differs
    from its hits' ``lane``. Never does I/O and never changes its input.
    """
    if not isinstance(rank_mode, str) or rank_mode not in RANK_MODES:
        raise ValueError(f"rank_mode must be one of {', '.join(RANK_MODES)}, got {rank_mode!r}")
    if not isinstance(window, Window):
        raise ValueError(f"window must be a lanes.Window, got {type(window).__name__}")
    weight = _check_weights(DEFAULT_WEIGHTS if weights is None else weights)
    lanes = _check_lane_results(lane_results)
    tiers = TIER_ORDER[rank_mode]

    groups: dict[str, list[_Entry]] = {}
    for name in sorted(lanes):
        labelled = [
            dataclasses.replace(hit, label=window.label(hit.page.dateline, hit.page.capture_ts))
            for hit in lanes[name]
        ]
        ordered = sorted(labelled, key=_lane_order)
        if rank_mode == "gated" and ordered:
            top = ordered[0].score
            if top > 0:
                ordered = [hit for hit in ordered if hit.score >= FLOOR_RATIO * top]
        for position, hit in enumerate(ordered, start=1):
            groups.setdefault(_group_key(hit), []).append(_Entry(hit, position))

    merged = [(key, *_merge(group, weight, tiers)) for key, group in groups.items()]
    merged.sort(key=lambda item: (tiers.index(item[1].label), -item[2], item[0]))

    kept: list[Hit] = []
    per_voice: dict[str, int] = {}
    for _, hit, _ in merged:
        voice = voice_group(hit)
        if per_voice.get(voice, 0) >= VOICE_CAP:
            continue
        per_voice[voice] = per_voice.get(voice, 0) + 1
        kept.append(hit)
    return kept
