"""The page object every tool returns (brief section 6).

Provenance is part of the data, not of the prose around it: every page says
where it came from (``source``), when it was crawled (``capture_ts``), when it
was written if that could be read from the page (``dateline``), and which of
those its date rests on (``date_basis``). A capture from a later year is
never period opinion, and ``date_basis`` is how a caller tells the two apart.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from pastsearch.util import host_of

__all__ = ["DATE_BASES", "SOURCES", "Page", "date_basis_for"]

# Where a page came from. "local" is the pastsearch store itself.
SOURCES: tuple[str, ...] = (
    "live",
    "local",
    "wayback",
    "commoncrawl",
    "arquivo",
    "delicious",
    "hn",
    "searxng",
)

# What a page's date rests on, from strongest to weakest.
DATE_BASES: tuple[str, ...] = ("dateline", "capture", "bookmark", "unknown")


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
