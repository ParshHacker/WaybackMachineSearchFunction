"""Near-duplicate clusters for the open-licence export, and the decision each cluster gets.

The same text often sits at several addresses: a mirror, a syndicated copy, a
later capture of the same page. A licence on one copy says nothing about the
others, so the export groups copies and lets the most restrictive member decide
for the whole group.

Two pages join one cluster when they carry the same payload digest, or when
the 64-bit simhashes of their main-content text lie within ``MAX_DISTANCE``
bits of each other. Clusters are the connected components of that relation
(union-find), so a chain of close copies forms one cluster.

The simhash is the one of section 4.3 of the Track B contract: word 5-shingles
of the NFKC, case-folded text, each distinct shingle weighted by its count and
hashed with BLAKE2b to 64 bits. ai/packer.py keeps a private copy of the same
algorithm; both are joined into one module at the merge, and both give the
contract's test vectors.

Candidates are found by banding, so the pass is not quadratic: the 64 bits are
cut into ``BANDS`` bands of 16 bits, and two hashes within distance 3 differ in
at most three bands, so they agree on at least one band. Pages that share a
band are verified with ``hamming``. A larger ``max_distance`` would break that
guarantee and is refused.

``decide`` applies the export rule to one cluster: a missing verdict for any
member, or any member that is excluded, opted out, of unknown family, not tier
A, or refused by the gate, drops the whole cluster; otherwise one CC BY-SA
member sends the cluster to the share-alike dataset only; otherwise it goes to
the open dataset. The row written is always the earliest capture.

Nothing here reads files, the clock or the network.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from pastsearch.openexport.detect import FAMILIES, TIERS

__all__ = [
    "BANDS",
    "MAX_DISTANCE",
    "SHINGLE_WORDS",
    "SIMHASH_BITS",
    "Cluster",
    "ClusterDecision",
    "ClusterPage",
    "Verdict",
    "cluster",
    "decide",
    "hamming",
    "simhash64",
]

SIMHASH_BITS: int = 64
SHINGLE_WORDS: int = 5
MAX_DISTANCE: int = 3
BANDS: int = 4  # 16-bit bands: two hashes within distance 3 share one band

_DESTINATIONS: tuple[str, ...] = ("open", "sharealike", "dropped")
_DECISION_REASONS: tuple[str, ...] = ("cluster_restricted", "missing_verdict")
_BAND_BITS = SIMHASH_BITS // BANDS
_BAND_MASK = (1 << _BAND_BITS) - 1
_HASH_LIMIT = 1 << SIMHASH_BITS
_TS14_RE = re.compile(r"[0-9]{14}")
_WORD_RE = re.compile(r"\w+")


def _require_text(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{what} must be a string")
    return value


@dataclass(frozen=True)
class ClusterPage:
    """One stored page that takes part in clustering.

    ``page_id`` is a non-empty identifier, unique among the pages given to one
    ``cluster`` call. ``capture_ts`` is the 14-digit capture timestamp.
    ``digest`` is the payload digest as stored, or None when the page has none
    (a text-only row). ``text`` is the page's main-content text, the input of
    the simhash. Bad values raise ValueError.
    """

    page_id: str
    url: str
    capture_ts: str
    digest: str | None
    text: str

    def __post_init__(self) -> None:
        if not isinstance(self.page_id, str) or not self.page_id.strip():
            raise ValueError("page_id must be a non-empty string")
        _require_text(self.url, "url")
        if not isinstance(self.capture_ts, str) or not _TS14_RE.fullmatch(self.capture_ts):
            raise ValueError("capture_ts must be 14 digits")
        if self.digest is not None and (not isinstance(self.digest, str) or not self.digest):
            raise ValueError("digest must be a non-empty string or None")
        _require_text(self.text, "text")


def _page_order(page: ClusterPage) -> tuple[str, str]:
    return (page.capture_ts, page.page_id)


@dataclass(frozen=True)
class Cluster:
    """A group of copies of one text, at least one page.

    ``pages`` is kept sorted by (capture_ts, page_id), whatever order the
    caller gives, and a page_id may occur only once. An empty cluster, a
    member that is not a ClusterPage, or a repeated page_id raises ValueError.
    """

    pages: tuple[ClusterPage, ...]

    def __post_init__(self) -> None:
        pages = tuple(self.pages)
        if not pages:
            raise ValueError("a cluster needs at least one page")
        if not all(isinstance(page, ClusterPage) for page in pages):
            raise ValueError("cluster members must be ClusterPage objects")
        if len({page.page_id for page in pages}) != len(pages):
            raise ValueError("a page_id occurs twice in one cluster")
        object.__setattr__(self, "pages", tuple(sorted(pages, key=_page_order)))

    @property
    def earliest(self) -> ClusterPage:
        """The member with the earliest (capture_ts, page_id): the row the export writes."""
        return self.pages[0]


@dataclass(frozen=True)
class Verdict:
    """What the earlier export steps decided for one page.

    ``family`` is one of detect.FAMILIES, or None when unknown. ``tier`` is
    one of detect.TIERS, or None when the page was excluded. The three flags
    are plain booleans. Bad values raise ValueError.
    """

    page_id: str
    family: str | None
    tier: str | None
    excluded: bool
    opted_out: bool
    gate_ok: bool

    def __post_init__(self) -> None:
        if not isinstance(self.page_id, str) or not self.page_id.strip():
            raise ValueError("page_id must be a non-empty string")
        if self.family is not None and self.family not in FAMILIES:
            raise ValueError(f"family must be one of {FAMILIES} or None")
        if self.tier is not None and self.tier not in TIERS:
            raise ValueError(f"tier must be one of {TIERS} or None")
        for name in ("excluded", "opted_out", "gate_ok"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a bool")


@dataclass(frozen=True)
class ClusterDecision:
    """Where a cluster goes: ``destination`` is "open", "sharealike" or "dropped".

    ``row`` is the earliest capture of the cluster, None when it is dropped.
    ``reason`` is "cluster_restricted" or "missing_verdict" when dropped, else
    None. Any other combination raises ValueError.
    """

    destination: str
    row: ClusterPage | None
    reason: str | None

    def __post_init__(self) -> None:
        if self.destination not in _DESTINATIONS:
            raise ValueError(f"destination must be one of {_DESTINATIONS}")
        if self.destination == "dropped":
            if self.row is not None or self.reason not in _DECISION_REASONS:
                raise ValueError("a dropped cluster has no row and one of the drop reasons")
        elif not isinstance(self.row, ClusterPage) or self.reason is not None:
            raise ValueError("a kept cluster has its earliest page as row and no reason")


def simhash64(text: str) -> int | None:
    """The 64-bit simhash of ``text`` over word 5-shingles (contract section 4.3).

    Tokens are the ``\\w+`` runs of the NFKC-normalised, case-folded text.
    Shingles are runs of SHINGLE_WORDS tokens joined by one space; with 1 to 4
    tokens there is one shingle of all of them, and with none the result is
    None. Each distinct shingle votes with its count on the 64 bits of its
    8-byte BLAKE2b hash. A non-string raises ValueError.
    """
    text = _require_text(text, "text")
    tokens = _WORD_RE.findall(unicodedata.normalize("NFKC", text).casefold())
    if not tokens:
        return None
    if len(tokens) < SHINGLE_WORDS:
        shingles = [" ".join(tokens)]
    else:
        shingles = [
            " ".join(tokens[i : i + SHINGLE_WORDS]) for i in range(len(tokens) - SHINGLE_WORDS + 1)
        ]
    votes = [0] * SIMHASH_BITS
    for shingle, weight in Counter(shingles).items():
        digest = hashlib.blake2b(shingle.encode("utf-8"), digest_size=8).digest()
        value = int.from_bytes(digest, "big")
        for bit in range(SIMHASH_BITS):
            if (value >> bit) & 1:
                votes[bit] += weight
            else:
                votes[bit] -= weight
    return sum(1 << bit for bit in range(SIMHASH_BITS) if votes[bit] > 0)


def _require_hash(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < _HASH_LIMIT:
        raise ValueError(f"{what} must be an int from 0 to 2**64 - 1")
    return value


def hamming(a: int, b: int) -> int:
    """The number of bits in which two 64-bit hashes differ.

    Each argument must be an int from 0 to 2**64 - 1 (not a bool), else
    ValueError.
    """
    return (_require_hash(a, "a") ^ _require_hash(b, "b")).bit_count()


class _UnionFind:
    def __init__(self, size: int) -> None:
        self.parent = list(range(size))

    def find(self, item: int) -> int:
        root = item
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[item] != root:
            self.parent[item], item = root, self.parent[item]
        return root

    def union(self, a: int, b: int) -> None:
        root_a, root_b = self.find(a), self.find(b)
        if root_a != root_b:
            # Keep the smaller index as the root, so the structure does not
            # depend on the order of union calls.
            low, high = sorted((root_a, root_b))
            self.parent[high] = low


def cluster(pages: Iterable[ClusterPage], *, max_distance: int = MAX_DISTANCE) -> list[Cluster]:
    """Group pages into clusters of copies.

    Two pages are joined when they carry the same digest, or when both have a
    simhash and the two lie within ``max_distance`` bits. Joins are transitive.
    A page whose text gives no simhash (no word at all) joins only by digest.
    Every page ends in exactly one cluster, alone if nothing joins it.

    The clusters come back sorted by their earliest (capture_ts, page_id), with
    their pages sorted the same way, so the result does not depend on the
    input order. ``max_distance`` must be an int from 0 to MAX_DISTANCE (3),
    because the band index only guarantees to find pairs that close. A repeated
    page_id or a member that is not a ClusterPage raises ValueError.
    """
    if isinstance(max_distance, bool) or not isinstance(max_distance, int):
        raise ValueError("max_distance must be an int")
    if not 0 <= max_distance <= MAX_DISTANCE:
        raise ValueError(
            f"max_distance must be from 0 to {MAX_DISTANCE}: the {BANDS} bands of "
            f"{_BAND_BITS} bits only guarantee to find pairs that close"
        )
    items = list(pages)
    if not all(isinstance(page, ClusterPage) for page in items):
        raise ValueError("pages must be ClusterPage objects")
    if len({page.page_id for page in items}) != len(items):
        raise ValueError("a page_id occurs twice")
    # A fixed order first, so that nothing below depends on the caller's order.
    items.sort(key=_page_order)
    joins = _UnionFind(len(items))

    by_digest: dict[str, int] = {}
    for index, page in enumerate(items):
        if page.digest is None:
            continue
        first = by_digest.setdefault(page.digest, index)
        joins.union(first, index)

    hashes = [simhash64(page.text) for page in items]
    bands: defaultdict[tuple[int, int], list[int]] = defaultdict(list)
    for index, value in enumerate(hashes):
        if value is None:
            continue
        for band in range(BANDS):
            bands[(band, (value >> (band * _BAND_BITS)) & _BAND_MASK)].append(index)
    checked: set[tuple[int, int]] = set()
    for members in bands.values():
        for position, first in enumerate(members):
            for second in members[position + 1 :]:
                if (first, second) in checked:
                    continue
                checked.add((first, second))
                first_hash, second_hash = hashes[first], hashes[second]
                if first_hash is None or second_hash is None:
                    continue
                if (first_hash ^ second_hash).bit_count() <= max_distance:
                    joins.union(first, second)

    groups: defaultdict[int, list[ClusterPage]] = defaultdict(list)
    for index, page in enumerate(items):
        groups[joins.find(index)].append(page)
    result = [Cluster(pages=tuple(group)) for group in groups.values()]
    result.sort(key=lambda found: _page_order(found.earliest))
    return result


def decide(cluster: Cluster, verdicts: Mapping[str, Verdict]) -> ClusterDecision:
    """Decide where one cluster goes, from the verdicts of its members.

    ``verdicts`` maps page_id to that page's Verdict. In this order:

    - a member with no verdict drops the cluster, reason "missing_verdict";
    - a member that is excluded, opted out, of unknown family (None), not tier
      "A", or refused by the gate (gate_ok False) drops the cluster, reason
      "cluster_restricted";
    - otherwise a "by-sa" member sends the cluster to "sharealike" only;
    - otherwise it goes to "open".

    The row of a kept cluster is its earliest capture. A cluster that is not a
    Cluster, a mapping that is not a Mapping, a value that is not a Verdict, or
    a verdict filed under another page's id raises ValueError.
    """
    if not isinstance(cluster, Cluster):
        raise ValueError("cluster must be a Cluster")
    if not isinstance(verdicts, Mapping):
        raise ValueError("verdicts must be a mapping of page_id to Verdict")
    found: list[Verdict] = []
    for page in cluster.pages:
        verdict = verdicts.get(page.page_id)
        if verdict is None:
            return ClusterDecision(destination="dropped", row=None, reason="missing_verdict")
        if not isinstance(verdict, Verdict):
            raise ValueError("verdicts must hold Verdict objects")
        if verdict.page_id != page.page_id:
            raise ValueError("a verdict is filed under another page's id")
        found.append(verdict)
    for verdict in found:
        if (
            verdict.excluded
            or verdict.opted_out
            or verdict.family is None
            or verdict.tier != "A"
            or not verdict.gate_ok
        ):
            return ClusterDecision(destination="dropped", row=None, reason="cluster_restricted")
    if any(verdict.family == "by-sa" for verdict in found):
        return ClusterDecision(destination="sharealike", row=cluster.earliest, reason=None)
    return ClusterDecision(destination="open", row=cluster.earliest, reason=None)
