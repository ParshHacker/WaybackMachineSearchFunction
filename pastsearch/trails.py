"""Trails: where to go next from one hit of an answer, among the answer's own hits.

A trail is a reason to read another page of the same answer next: the hit's
page links to it (``outlink``), lists it in its blogroll (``blogroll``), was
written by the same voice (``same_voice``), or, in local mode, was bookmarked
with the same tags (``co_tagged``, from the Delicious lane).

The one rule: a trail never leads to a URL that the answer did not itself
return (code_spec: "restricted to URLs the system itself returned in the
session"). Every candidate must be in the answers log under the answer's id
(``Store.answers.has``), and an answer older than the log's retention (24 h)
has no trails at all. So trails can never be used to reach an address that no
search returned: an excluded page, a page of another lane or mode, or one a
caller only names.

This module must never touch the network, never write anything, and never
return a URL that the answer did not return.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from pastsearch.config import MODES
from pastsearch.lanes import MAX_LANE_LIMIT
from pastsearch.util import url_key
from pastsearch.voice import voice_key

if TYPE_CHECKING:
    from pastsearch.app import App

__all__ = ["MAX_LIMIT", "TRAIL_KINDS", "TRAIL_NOTES", "Trail", "trails"]

TRAIL_KINDS: tuple[str, ...] = ("outlink", "blogroll", "same_voice", "co_tagged")
# The fixed note of each kind.
TRAIL_NOTES: Mapping[str, str] = MappingProxyType(
    {
        "outlink": "linked from the page",
        "blogroll": "listed in the page's blogroll",
        "same_voice": "same author voice",
        "co_tagged": "bookmarked with the same tags (Delicious)",
    }
)
MAX_LIMIT = 100


@dataclass(frozen=True)
class Trail:
    """One next step: its ``kind`` (one of ``TRAIL_KINDS``), the ``url`` it leads to, the
    hit id the answer logged with that URL (None when it logged none, or it cannot be
    read), and the fixed ``note`` of its kind.

    Raises ``ValueError`` for an unknown kind, an empty URL, or a hit id or note
    that is not text.
    """

    kind: str
    url: str
    hit_id: str | None
    note: str

    def __post_init__(self) -> None:
        if self.kind not in TRAIL_KINDS:
            raise ValueError(f"Trail.kind must be one of {TRAIL_KINDS}, got {self.kind!r}")
        if not isinstance(self.url, str) or not self.url.strip():
            raise ValueError("Trail.url must be a non-empty URL")
        if self.hit_id is not None and not isinstance(self.hit_id, str):
            raise ValueError(f"Trail.hit_id must be text or None, got {self.hit_id!r}")
        if not isinstance(self.note, str):
            raise ValueError(f"Trail.note must be text, got {self.note!r}")

    def to_dict(self) -> dict[str, Any]:
        """``{"kind", "url", "hit_id", "note"}``."""
        return {"kind": self.kind, "url": self.url, "hit_id": self.hit_id, "note": self.note}


def _voice(url: str) -> str | None:
    try:
        return voice_key(url)
    except ValueError:
        return None


def _logged_hit_id(app: App, answer_id: str, url: str) -> str | None:
    """The hit id the answers log holds for ``url`` in that answer (``Answers.hit_id_of``).

    None when the URL was logged without one (a dead page's archived copy).
    """
    found = app.store.answers.hit_id_of(answer_id, url)
    return found if isinstance(found, str) and found else None


def _co_tagged(app: App, url: str) -> list[str]:
    """Local mode: the URLs the Delicious lane finds tagged like ``url``; [] when it cannot run.

    The lane is asked for its whole pool (``MAX_LANE_LIMIT``), because the
    answer's own URLs may lie anywhere in it and are picked out afterwards.
    An address the lane cannot read (not ``http(s)`` with a host) has no
    co-tagged pages. Imported here: the Delicious lane is another
    engineer's module (contract 3.9).
    """
    from pastsearch.lanes.delicious import DeliciousLane

    lane = DeliciousLane(app)
    ok, _ = lane.available(app)
    if not ok:
        return []
    try:
        found = lane.co_tagged(url, None, None, MAX_LANE_LIMIT)
    except ValueError:  # an address the lane cannot read
        return []
    return [item for item in found if isinstance(item, str)]


def trails(
    app: App, answer_id: str, hit_id: str, *, mode: str = "shared", limit: int = 20
) -> list[Trail]:
    """The next steps from hit ``hit_id`` of answer ``answer_id``; only to URLs that answer returned.

    Steps:

    1. ``urls = app.store.answers.urls(answer_id)``; none (an unknown or
       expired answer) raises ``ValueError("unknown or expired answer id")``;
    2. ``url = app.store.answers.url_of(answer_id, hit_id)``; None raises
       ``ValueError("that hit is not part of this answer")``;
    3. when the store holds a capture of ``url`` (``find_capture_id``, the
       newest): its ``outlink`` and ``blogroll`` links are candidates;
    4. ``same_voice``: the answer's other URLs whose ``voice.voice_key``
       equals the hit's;
    5. ``co_tagged``, in local mode only and only when the Delicious lane is
       available: ``DeliciousLane(app).co_tagged(url, None, None,
       MAX_LANE_LIMIT)`` (the answers log keeps no window, so the window is
       open; the whole pool is asked for, since only the answer's URLs are
       kept);
    6. only candidates the answer returned (``answers.has``) are kept; the
       hit's own address and excluded addresses (``app.exclusions``) are
       dropped; an address found by several kinds keeps the first kind in
       ``TRAIL_KINDS``; the trails are ordered by kind, then URL, and cut to
       ``limit``.

    Raises ``ValueError`` for a bad mode, a ``limit`` outside 1..100, or the
    two cases above. Sends no request and writes nothing, in any mode.
    """
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}, got {mode!r}")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be a whole number from 1 to {MAX_LIMIT}, got {limit!r}")
    answers = app.store.answers
    urls = answers.urls(answer_id)
    if not urls:
        raise ValueError("unknown or expired answer id")
    url = answers.url_of(answer_id, hit_id)
    if url is None:
        raise ValueError("that hit is not part of this answer")
    own_key = url_key(url)

    candidates: list[tuple[str, str]] = []
    found = app.store.find_capture_id(url)
    if found is not None:
        page_id = found[0]
        for kind in ("outlink", "blogroll"):
            candidates.extend((kind, link) for link in app.store.links_for(page_id, kind))
    own_voice = _voice(url)
    if own_voice is not None:
        candidates.extend(("same_voice", other) for other in urls if _voice(other) == own_voice)
    if mode == "local":
        candidates.extend(("co_tagged", other) for other in _co_tagged(app, url))

    # A trail shows the address as the answer returned it.
    returned: dict[str, str] = {}
    for answered in urls:
        returned.setdefault(url_key(answered), answered)

    best: dict[str, tuple[int, str]] = {}
    for kind, candidate in candidates:
        if not isinstance(candidate, str):
            continue
        key = url_key(candidate)
        if not key or key == own_key or not answers.has(answer_id, candidate):
            continue
        shown = returned.get(key, candidate)
        try:
            if app.exclusions.is_excluded(candidate) or app.exclusions.is_excluded(shown):
                continue
        except ValueError:  # not an address the ledger can read: never shown unchecked
            continue
        rank = TRAIL_KINDS.index(kind)
        if key not in best or rank < best[key][0]:
            best[key] = (rank, shown)

    ordered = sorted(best.values(), key=lambda item: (item[0], item[1]))[:limit]
    return [
        Trail(
            kind=TRAIL_KINDS[rank],
            url=candidate,
            hit_id=_logged_hit_id(app, answer_id, candidate),
            note=TRAIL_NOTES[TRAIL_KINDS[rank]],
        )
        for rank, candidate in ordered
    ]
