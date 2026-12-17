"""The objects every lane and tool returns: ``Page`` (brief section 6) and ``Hit``.

Provenance is part of the data, not of the prose around it: every page says
where it came from (``source``), when it was crawled (``capture_ts``), when it
was written if that could be read from the page (``dateline``), and which of
those its date rests on (``date_basis``). A capture from a later year is
never period opinion, and ``date_basis`` is how a caller tells the two apart.

A ``Hit`` is one page as one lane found it: the lane's score, the human signal
that dates it (``evidence_date`` and ``evidence_basis``), and the period label
code gave it. The three dates (evidence, capture, dateline) stay apart; this
module never merges them and never computes a label (``dating.py`` does).

This module must never do I/O, make a request, hold anything but plain,
JSON-ready values, or let a Hit carry a per-person identifier in ``extra``
(it is scrubbed with ``licences.scrub_identifiers``).
"""

from __future__ import annotations

import copy
import json
import math
from dataclasses import asdict, dataclass, field
from typing import Any

from pastsearch.dating import PERIOD_EVIDENCE, PERIOD_ORDER
from pastsearch.licences import scrub_identifiers
from pastsearch.util import host_of, parse_date

__all__ = [
    "DATE_BASES",
    "EVIDENCE_BASES",
    "PERIOD_EVIDENCE_LABELS",
    "PERIOD_LABELS",
    "RESERVED_EXTRA_KEYS",
    "SOURCES",
    "Hit",
    "Page",
    "date_basis_for",
]

# Where a page came from. "local" is the pastsearch store itself; "bulk" is a
# collection the operator downloaded and indexed in place (Common Crawl, the
# GeoCities torrent, ...); "dmoz" and "wikipedia" are the directory and link
# sources. New names are only ever appended.
SOURCES: tuple[str, ...] = (
    "live",
    "local",
    "wayback",
    "commoncrawl",
    "arquivo",
    "delicious",
    "hn",
    "searxng",
    "dmoz",
    "wikipedia",
    "bulk",
)

# What a page's date rests on, from strongest to weakest.
DATE_BASES: tuple[str, ...] = ("dateline", "capture", "bookmark", "unknown")

# Period labels (DESIGN section 2, invariant 3), strongest first, and the
# three that count as period evidence. dating.py owns them; these are the same
# objects, so the two modules can never disagree.
PERIOD_LABELS: tuple[str, ...] = PERIOD_ORDER
PERIOD_EVIDENCE_LABELS: tuple[str, ...] = PERIOD_EVIDENCE

# What kind of human signal an ``evidence_date`` records (None: no such signal).
EVIDENCE_BASES: tuple[str, ...] = ("bookmark", "listing", "citation", "post")

# Keys of ``Hit.extra`` with one meaning across every lane (Build 2 contract 3.4);
# no lane uses them for anything else, and ``licences.scrub_identifiers`` keeps them:
#   page_id (int)       row id in the local store (lanes/local.py)
#   input_id (str)      the declared bulk input the page came from (lanes/local.py)
#   lanes (list[str])   every lane that found the URL, sorted (rank.py)
#   families (list[str]) the signal families that agreed, sorted (rank.py)
#   rrf (float)         the fused score before the agreement bonus (rank.py)
#   raw_url (str)       a raw-bytes (id_) link to the capture (arquivo, wayback callers)
#   tags (list[str])    at most 5 most frequent tags in the window (delicious)
#   points, num_comments (int), hn_id (str)  story facts, never the author (hn)
RESERVED_EXTRA_KEYS: tuple[str, ...] = (
    "page_id",
    "input_id",
    "lanes",
    "families",
    "rrf",
    "raw_url",
    "tags",
    "points",
    "num_comments",
    "hn_id",
)


@dataclass
class Page:
    """One page in a result, with its provenance.

    ``capture_ts`` and ``dateline`` are ISO-8601 text. ``n_users`` is the
    number of distinct Delicious users who saved the page in the window and
    ``relevance`` the text-match score (higher is better); both are None when
    they do not apply. ``lanes`` lists every lane that found the page once
    results are merged; empty means just ``source``.

    An empty ``host`` is filled in from ``url``. An unknown ``source`` or
    ``date_basis`` is a programming error and raises ``ValueError``.
    """

    url: str
    host: str
    title: str | None = None
    snippet: str | None = None
    source: str = "local"
    capture_ts: str | None = None
    dateline: str | None = None
    date_basis: str = "unknown"
    replay_url: str | None = None
    digest: str | None = None
    n_users: int | None = None
    relevance: float | None = None
    lanes: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.source not in SOURCES:
            raise ValueError(f"Page.source must be one of {SOURCES}, got {self.source!r}")
        if self.date_basis not in DATE_BASES:
            raise ValueError(
                f"Page.date_basis must be one of {DATE_BASES}, got {self.date_basis!r}"
            )
        if not self.host:
            self.host = host_of(self.url)
        self.lanes = list(self.lanes)

    def to_dict(self) -> dict[str, Any]:
        """A JSON-ready dict of every field; ``lanes`` is ``[source]`` when none were recorded."""
        data = asdict(self)
        data["lanes"] = list(self.lanes) if self.lanes else [self.source]
        return data


@dataclass
class Hit:
    """One page as one lane found it; the unit every lane returns and ranking orders.

    ``lane`` names the lane (a non-empty string), ``score`` is the lane's own
    score (finite; higher is better). ``evidence_date`` is when a human signal
    was made (a bookmark, a directory listing, a citation, a post), kept apart
    from the page's ``capture_ts`` and ``dateline``; ``evidence_basis`` says
    which kind of signal it is (one of ``EVIDENCE_BASES``, or None) and
    ``evidence_count`` how many such signals there are. ``label`` is the
    period label code computed (one of ``PERIOD_LABELS``; ``U`` until then).
    ``voice`` is the voice key of the page's author, ``hit_id`` a stable id
    for trails, and ``extra`` lane-specific JSON-ready values, from which
    per-person identifiers (``author``, ``user_id``, an ``author_<name>`` tag,
    ... see ``licences.scrub_identifiers``) are removed, at any depth, when
    the Hit is made and again by ``to_dict``: an upstream row copied whole
    into ``extra`` must not publish who wrote or saved it.

    Bad values raise ``ValueError``: a ``page`` that is not a Page, an empty
    lane, a score that is not a finite number, an unreadable
    ``evidence_date``, an unknown basis or label, a negative or non-integer
    count, and an ``extra`` that is not a JSON-serialisable dict with string
    keys. ``extra`` is copied (scrubbed), so the caller's dict is never shared.
    """

    page: Page
    lane: str
    score: float = 0.0
    evidence_date: str | None = None
    evidence_basis: str | None = None
    evidence_count: int = 0
    label: str = "U"
    voice: str = ""
    hit_id: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.page, Page):
            raise ValueError(f"Hit.page must be a Page, got {type(self.page).__name__}")
        if not isinstance(self.lane, str) or not self.lane.strip():
            raise ValueError(f"Hit.lane must be a non-empty string, got {self.lane!r}")
        self.lane = self.lane.strip()
        if isinstance(self.score, bool) or not isinstance(self.score, int | float):
            raise ValueError(f"Hit.score must be a number, got {self.score!r}")
        self.score = float(self.score)
        if not math.isfinite(self.score):
            raise ValueError(f"Hit.score must be finite, got {self.score!r}")
        if isinstance(self.evidence_date, str) and not self.evidence_date.strip():
            self.evidence_date = None
        if self.evidence_date is not None:
            if not isinstance(self.evidence_date, str) or parse_date(self.evidence_date) is None:
                raise ValueError(
                    f"Hit.evidence_date must be a readable date, got {self.evidence_date!r}"
                )
            self.evidence_date = self.evidence_date.strip()
        if self.evidence_basis is not None and self.evidence_basis not in EVIDENCE_BASES:
            raise ValueError(
                f"Hit.evidence_basis must be None or one of {EVIDENCE_BASES}, "
                f"got {self.evidence_basis!r}"
            )
        if (
            isinstance(self.evidence_count, bool)
            or not isinstance(self.evidence_count, int)
            or self.evidence_count < 0
        ):
            raise ValueError(
                f"Hit.evidence_count must be a whole number >= 0, got {self.evidence_count!r}"
            )
        if self.label not in PERIOD_LABELS:
            raise ValueError(f"Hit.label must be one of {PERIOD_LABELS}, got {self.label!r}")
        for name in ("voice", "hit_id"):
            if not isinstance(getattr(self, name), str):
                raise ValueError(f"Hit.{name} must be a string, got {getattr(self, name)!r}")
        if not isinstance(self.extra, dict) or not all(isinstance(k, str) for k in self.extra):
            raise ValueError("Hit.extra must be a dict with string keys")
        try:
            json.dumps(self.extra, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Hit.extra must be JSON-serialisable: {exc}") from None
        self.extra = copy.deepcopy(scrub_identifiers(self.extra))

    @property
    def is_period_evidence(self) -> bool:
        """True when the label is one of ``PERIOD_EVIDENCE_LABELS`` (P1, P2, E)."""
        return self.label in PERIOD_EVIDENCE_LABELS

    def to_dict(self) -> dict[str, Any]:
        """The page's ``to_dict()`` plus every Hit field (``extra`` under "extra"); JSON-ready.

        The result is a fresh copy: changing it never changes the Hit.
        """
        data = self.page.to_dict()
        data.update(
            lane=self.lane,
            score=self.score,
            evidence_date=self.evidence_date,
            evidence_basis=self.evidence_basis,
            evidence_count=self.evidence_count,
            label=self.label,
            voice=self.voice,
            hit_id=self.hit_id,
            extra=copy.deepcopy(scrub_identifiers(self.extra)),
        )
        return data


def _present(value: object) -> bool:
    return value is not None and not (isinstance(value, str) and not value.strip())


def date_basis_for(dateline: object, capture_ts: object, bookmark: bool = False) -> str:
    """The strongest date a page has: ``dateline``, then ``capture``, then ``bookmark``, else ``unknown``.

    A blank string counts as missing.
    """
    if _present(dateline):
        return "dateline"
    if _present(capture_ts):
        return "capture"
    if bookmark:
        return "bookmark"
    return "unknown"
