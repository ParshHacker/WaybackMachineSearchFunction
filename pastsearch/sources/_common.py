"""What the source readers share: the evidence row builder, the report and the writer hand-off.

A source reader (dmoz, wikipedia) turns a local dump into evidence rows with
``make_row`` and passes them, in one lazy stream, to a writer
``writer(rows, data_root, source_id, input_sha256) -> list[str]``. The default
writer is ``pastsearch.topicindex.schema.write_evidence``, imported only when
it is called, so this package works and tests run before that module exists.

It must never:

- open a remote input: every path holding "://" is refused before anything is read;
- let a row through with a URL that is not http(s), is too long, carries user
  info (a credential or an account name) or has no usable host;
- write anything itself: only the writer touches ``data_root``.
"""

from __future__ import annotations

import hashlib
import importlib
import os
import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pastsearch import surt, util

__all__ = [
    "SKIP_REASONS",
    "IngestReport",
    "Writer",
    "default_writer",
    "make_row",
    "refuse_remote",
    "sha256_file",
]

SKIP_REASONS: tuple[str, ...] = (
    "bad_url",
    "excluded",
    "holdout",
    "undated",
    "bad_date",
    "redirect",
    "not_article",
    "malformed",
    "duplicate_payload",
    "revisit",
)

Writer = Callable[[Iterable[dict[str, Any]], Path, str, str], list[str]]

_MAX_URL = 2048
_MAX_LABEL = 1024
_MAX_TITLE = 256
_MAX_DESCRIPTION = 200
_DAY_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HOLDOUT_RE = re.compile(r"^[a-z][a-z0-9_]*:[0-9]+$")
_WIKI_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_CHUNK = 1 << 20


@dataclass
class IngestReport:
    """What one ingest call did.

    ``input_name`` is the basename of the input and ``input_sha256`` the
    SHA-256 of its bytes. ``rows_written`` counts the rows the writer took
    from the stream, ``skipped`` counts the rows or records left out, keyed by
    a member of ``SKIP_REASONS``, and ``files`` is the writer's return value.
    """

    source_id: str
    input_name: str
    input_sha256: str
    extractor_version: str
    rows_written: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """A plain, JSON-ready copy; ``skipped`` has its keys sorted."""
        return {
            "source_id": self.source_id,
            "input_name": self.input_name,
            "input_sha256": self.input_sha256,
            "extractor_version": self.extractor_version,
            "rows_written": self.rows_written,
            "skipped": {key: self.skipped[key] for key in sorted(self.skipped)},
            "files": list(self.files),
        }


def default_writer(
    rows: Iterable[dict[str, Any]], data_root: Path, source_id: str, input_sha256: str
) -> list[str]:
    """Write ``rows`` as evidence Parquet with ``pastsearch.topicindex.schema.write_evidence``.

    The schema module is imported here, at call time (hand-off H1), and the
    report's ``files`` (POSIX paths relative to ``data_root``) are returned
    as a list. Whatever ``write_evidence`` raises propagates.
    """
    schema = importlib.import_module("pastsearch.topicindex.schema")
    report = schema.write_evidence(rows, data_root, source_id=source_id, input_sha256=input_sha256)
    return list(report.files)


def refuse_remote(path: str | os.PathLike[str]) -> None:
    """Raise ValueError when ``path`` names a remote input ("://" anywhere in it).

    A path that is neither text nor a text path-like object raises ValueError too.
    Nothing is opened.
    """
    try:
        text = os.fspath(path)
    except TypeError:
        raise ValueError(f"path must be a str or a path, got {type(path).__name__}") from None
    if not isinstance(text, str):
        raise ValueError("path must be a str or a text path, not bytes")
    if "://" in text:
        raise ValueError(f"remote inputs are refused: {text[:80]}")


def sha256_file(path: str | os.PathLike[str]) -> str:
    """The SHA-256 of the file's bytes, as 64 lower-case hex characters. Local only."""
    refuse_remote(path)
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _check_day(value: object, what: str) -> str:
    """``value`` when it is a real "YYYY-MM-DD" day, else ValueError."""
    if not isinstance(value, str) or not _DAY_RE.fullmatch(value):
        raise ValueError(f"{what} must be a YYYY-MM-DD day, got {value!r}")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{what} is not a real day: {value!r}") from None
    return value


def _clean_url(url: str) -> str | None:
    """The stripped, unwrapped URL when it may enter an evidence row, else None."""
    url = util.unwrap_archive_url(url.strip())
    if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
        return None
    if len(url) > _MAX_URL:
        return None
    try:
        parts = urlsplit(url)
        if parts.username is not None or parts.password is not None:
            return None
        surt.urlkey_guess(url)
    except ValueError:
        return None
    return url


def _cut(value: str | None, limit: int, what: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{what} must be text or None")
    value = value[:limit].rstrip()
    return value or None


def make_row(
    *,
    url: str,
    evidence_date: str,
    evidence_basis: str,
    label: str,
    label_kind: str,
    count: int,
    title: str | None,
    description: str | None,
    source_id: str,
    source_item: str | None,
    licence: str,
    input_sha256: str,
    extractor_version: str,
) -> dict[str, Any] | None:
    """Build one 20-key evidence row (schema 4.1), or None when the URL may not be used.

    The URL is stripped and unwrapped (``util.unwrap_archive_url``). None is
    returned when it is not http(s), is over 2048 characters, carries user
    info, or has no usable host (``surt.urlkey_guess`` raises). The row is
    unresolved: urlkey, capture_ts and digest are None and resolved is False.
    title is cut to 256 characters, description to 200 and label to 1024
    (title and description are then right-stripped, and empty becomes None).

    Raises ValueError for caller errors: a url that is not text, an
    evidence_date that is not a real "YYYY-MM-DD" day, an empty label, or a
    count that is not a whole number of at least 1.
    """
    if not isinstance(url, str):
        raise ValueError("url must be text")
    day = _check_day(evidence_date, "evidence_date")
    if not isinstance(label, str) or not label.strip():
        raise ValueError("label must be non-empty text")
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError(f"count must be a whole number of at least 1, got {count!r}")
    clean = _clean_url(url)
    if clean is None:
        return None
    return {
        "url": clean,
        "urlkey_guess": surt.urlkey_guess(clean),
        "urlkey": None,
        "capture_ts": None,
        "digest": None,
        "resolved": False,
        "canonicaliser": surt.CANONICALISER_VERSION,
        "evidence_date": day,
        "evidence_year": int(day[:4]),
        "evidence_basis": evidence_basis,
        "label": label[:_MAX_LABEL],
        "label_kind": label_kind,
        "count": count,
        "title": _cut(title, _MAX_TITLE, "title"),
        "description": _cut(description, _MAX_DESCRIPTION, "description"),
        "source_id": source_id,
        "source_item": source_item,
        "licence": licence,
        "input_sha256": input_sha256,
        "extractor_version": extractor_version,
    }


# ------------------------------------------------------------------ helpers for the readers


def _bump(counts: dict[str, int] | None, reason: str) -> None:
    """Add one to ``counts[reason]`` when counts is given."""
    if counts is not None:
        counts[reason] = counts.get(reason, 0) + 1


def _check_callable(value: object, what: str) -> None:
    if not callable(value):
        raise ValueError(f"{what} must be callable")


def _check_sha(value: str | None) -> str | None:
    if value is not None and (not isinstance(value, str) or not _SHA256_RE.fullmatch(value)):
        raise ValueError("input_sha256 must be 64 lower-case hex characters")
    return value


def _check_wiki(value: object) -> str:
    if not isinstance(value, str) or not _WIKI_RE.fullmatch(value):
        raise ValueError(f"wiki must match ^[a-z][a-z0-9_]*$, got {value!r}")
    return value


def _holdout_set(holdout_ids: Collection[str]) -> frozenset[str]:
    """The held-out article ids as a set; ValueError for a bare string or a malformed id."""
    if isinstance(holdout_ids, (str, bytes)) or isinstance(holdout_ids, Mapping):
        raise ValueError("holdout_ids must be a collection of ids such as 'enwiki:12345'")
    try:
        ids = list(holdout_ids)
    except TypeError:
        raise ValueError("holdout_ids must be a collection of ids") from None
    for item in ids:
        if not isinstance(item, str) or not _HOLDOUT_RE.fullmatch(item):
            raise ValueError(f"holdout id must match <wiki>:<page_id>, got {item!r}")
    return frozenset(ids)


def _accepted(
    rows: Iterable[dict[str, Any] | None],
    report: IngestReport,
    is_excluded: Callable[[str, object], bool],
) -> Iterator[dict[str, Any]]:
    """Yield the rows that survive the URL check and the ledger, counting as the writer reads.

    A None row (refused by make_row) counts as "bad_url". ``is_excluded(url,
    None)`` True counts as "excluded"; a None time matches every exclusion
    range, so this fails closed. A ledger that cannot read the URL (ValueError)
    leaves the row out as "bad_url" too.
    """
    for row in rows:
        if row is None:
            _bump(report.skipped, "bad_url")
            continue
        try:
            excluded = bool(is_excluded(row["url"], None))
        except ValueError:
            _bump(report.skipped, "bad_url")
            continue
        if excluded:
            _bump(report.skipped, "excluded")
            continue
        report.rows_written += 1
        yield row
