"""Licences: what pastsearch may show to other people and what it may export, per source.

Every row pastsearch returns names the source it came from (``live``,
``wayback``, ``delicious``, ...). The source manifest, ``data/sources.json``
(or the file named by ``Config.sources_path``), records for each source its
licence, whether rows from it may be redistributed (exported), whether
commercial use is allowed, whether they may be shown in shared mode to people
other than the operator, and when somebody last read its terms.

This module applies that manifest at the two places it matters (DESIGN
section 2, invariant 5):

- ``gate(rows, "export")`` keeps only rows whose source is plainly
  redistributable ("yes" with a known licence);
- ``gate(rows, "serve_shared")`` keeps only rows whose source may be shown to
  other people; ``lane_allowed(lane, "shared")`` refuses such a lane before it
  runs, with the reason ``"licence"`` for the coverage block;
- ``scrub_identifiers(row)`` drops per-person identifiers (user ids, names,
  e-mail and IP addresses) at ingest.

It must never:

- let an unknown source, an unknown licence, a missing source or a malformed
  manifest count as allowed: every doubt refuses (``serve_local`` alone lets
  everything through, because only the operator sees it);
- read the network or decide a licence by itself: the facts live in the
  manifest, written by a person from the research, with ``terms_checked_on``
  left null until somebody has actually read the terms.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import re
from collections.abc import Iterable, Mapping
from datetime import date
from importlib import resources
from os import PathLike
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

from pastsearch.config import MODES

__all__ = [
    "CONTEXTS",
    "IDENTIFIER_KEYS",
    "LICENCE_REASON",
    "SCHEMA_VERSION",
    "SOURCE_FIELDS",
    "TRISTATE",
    "gate",
    "lane_allowed",
    "load_sources",
    "redistributable",
    "scrub_identifiers",
    "serve_shared_allowed",
]

# The manifest format this module reads.
SCHEMA_VERSION = 1

# Every field of a manifest entry; no other field is allowed.
SOURCE_FIELDS: tuple[str, ...] = (
    "name",
    "licence",
    "licence_url",
    "redistributable",
    "commercial_ok",
    "serve_shared",
    "terms_checked_on",
    "notes",
)

# The values of ``redistributable`` and ``commercial_ok``. Only "yes" allows.
TRISTATE: tuple[str, ...] = ("yes", "no", "unknown")

# Where rows are going: out of the machine in an export, to other people from a
# shared server, or to the operator alone.
CONTEXTS: tuple[str, ...] = ("export", "serve_shared", "serve_local")

# The reason a lane is refused, as the coverage block shows it ("not_enabled: licence").
LICENCE_REASON = "licence"

# Keys that name or locate a person. A key matches whatever its case and
# punctuation ("UserId", "user-id" and "user_id" are one key), at any depth.
IDENTIFIER_KEYS: frozenset[str] = frozenset(
    {
        "user",
        "user_id",
        "username",
        "user_url",
        "user_hash",
        "author",
        "author_id",
        "author_name",
        "author_email",
        "author_url",
        "by",
        "submitter",
        "poster",
        "posted_by",
        "created_by",
        "email",
        "email_address",
        "e_mail",
        "mail",
        "ip",
        "ip_address",
        "ip_addr",
        "remote_addr",
        "remote_ip",
        "client_ip",
        "x_forwarded_for",
        "screen_name",
        "handle",
        "nick",
        "nickname",
        "display_name",
        "real_name",
        "full_name",
        "login",
        "account",
        "account_id",
        "uid",
        "profile_url",
        "phone",
        "phone_number",
        "session_id",
        "device_id",
        "cookie",
    }
)

_TOP_FIELDS = frozenset({"schema_version", "about", "sources"})
_SOURCE_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")
# An SPDX licence id (or expression-free id such as "CC-BY-SA-4.0"), "custom" or "unknown".
_LICENCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+\-]*$")
_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_NOT_ALNUM_RE = re.compile(r"[^a-z0-9]")

Sources = Mapping[str, Mapping[str, Any]]


def _norm_key(key: str) -> str:
    return _NOT_ALNUM_RE.sub("", key.lower())


_IDENTIFIER_NORMS = frozenset(_norm_key(key) for key in IDENTIFIER_KEYS)


# ------------------------------------------------------------------ the manifest


def _check_entry(source_id: str, item: object, where: str) -> dict[str, Any]:
    """A validated copy of one manifest entry; ValueError naming the field otherwise."""
    label = f"{where}: sources[{source_id!r}]"
    if not isinstance(item, Mapping):
        raise ValueError(f"{label} must be an object")
    unknown = sorted(set(item) - set(SOURCE_FIELDS))
    if unknown:
        raise ValueError(f"{label} has unknown field(s): {', '.join(map(str, unknown))}")
    missing = [name for name in SOURCE_FIELDS if name not in item]
    if missing:
        raise ValueError(f"{label} is missing field(s): {', '.join(missing)}")

    name = item["name"]
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{label}.name must be non-empty text")
    licence = item["licence"]
    if not isinstance(licence, str) or not _LICENCE_RE.match(licence):
        raise ValueError(f"{label}.licence must be an SPDX id, 'custom' or 'unknown'")
    url = item["licence_url"]
    if url is not None and (
        not isinstance(url, str) or not url.startswith(("https://", "http://")) or " " in url
    ):
        raise ValueError(f"{label}.licence_url must be null or an http(s) URL")
    for field in ("redistributable", "commercial_ok"):
        if not isinstance(item[field], str) or item[field] not in TRISTATE:
            raise ValueError(f"{label}.{field} must be one of {', '.join(TRISTATE)}")
    if not isinstance(item["serve_shared"], bool):
        raise ValueError(f"{label}.serve_shared must be true or false")
    checked = item["terms_checked_on"]
    if checked is not None:
        if not isinstance(checked, str) or not _DATE_RE.match(checked):
            raise ValueError(f"{label}.terms_checked_on must be null or a YYYY-MM-DD date")
        try:
            date.fromisoformat(checked)
        except ValueError:
            raise ValueError(f"{label}.terms_checked_on is not a real date") from None
    if not isinstance(item["notes"], str):
        raise ValueError(f"{label}.notes must be text")
    if item["redistributable"] == "yes" and licence == "unknown":
        raise ValueError(f"{label}.redistributable cannot be 'yes' while the licence is unknown")
    return {name: item[name] for name in SOURCE_FIELDS}


def _parse_sources(text: str, where: str) -> dict[str, dict[str, Any]]:
    """The validated ``sources`` mapping of a manifest document."""
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{where} is not valid JSON: {exc.msg} (line {exc.lineno})") from None
    if not isinstance(document, dict):
        raise ValueError(f"{where} must hold a JSON object")
    unknown = sorted(set(document) - _TOP_FIELDS)
    if unknown:
        raise ValueError(f"{where} has unknown top-level field(s): {', '.join(unknown)}")
    version = document.get("schema_version")
    if isinstance(version, bool) or version != SCHEMA_VERSION:
        raise ValueError(f"{where}: schema_version must be {SCHEMA_VERSION}, got {version!r}")
    sources = document.get("sources")
    if not isinstance(sources, dict) or not sources:
        raise ValueError(f"{where}: sources must be a non-empty object of source id to entry")
    out: dict[str, dict[str, Any]] = {}
    for source_id, item in sources.items():
        if not _SOURCE_ID_RE.match(source_id):
            raise ValueError(
                f"{where}: source id {source_id!r} must be lower-case letters, digits or _"
            )
        out[source_id] = _check_entry(source_id, item, where)
    return out


def load_sources(path: str | PathLike[str] | None = None) -> dict[str, dict[str, Any]]:
    """Read and validate a source manifest; a new dict of source id to entry on every call.

    ``path`` None reads the manifest packaged with pastsearch
    (``pastsearch/data/sources.json``, through ``importlib.resources``).
    Each entry has exactly the fields in ``SOURCE_FIELDS``. A file that is not
    JSON, an unknown or missing field, a value of the wrong type or a
    redistributable source with an unknown licence raises ``ValueError``
    naming the field; a missing file raises ``FileNotFoundError``.
    """
    if path is None:
        text = (
            resources.files("pastsearch.data").joinpath("sources.json").read_text(encoding="utf-8")
        )
        return _parse_sources(text, "packaged sources.json")
    if not isinstance(path, (str, PathLike)):
        raise ValueError(f"the manifest path must be a str or a path, got {type(path).__name__}")
    file = Path(path)
    return _parse_sources(file.read_text(encoding="utf-8"), str(file))


@functools.lru_cache(maxsize=1)
def _packaged() -> Sources:
    """The packaged manifest, read once and frozen so no caller can change it."""
    return MappingProxyType(
        {sid: MappingProxyType(item) for sid, item in load_sources(None).items()}
    )


def _entry(source_id: str, sources: Sources | None) -> Mapping[str, Any] | None:
    table = _packaged() if sources is None else sources
    item = table.get(source_id)
    return item if isinstance(item, Mapping) else None


# --------------------------------------------------------------------- decisions


def redistributable(source_id: str, sources: Sources | None = None) -> bool:
    """True only when rows from ``source_id`` may leave the machine in an export.

    That needs ``redistributable: "yes"`` and a known licence. An unknown
    source id is refused (False). ``sources`` None means the packaged
    manifest. A ``source_id`` that is not text raises ``ValueError``.
    """
    if not isinstance(source_id, str):
        raise ValueError(f"a source id must be text, got {type(source_id).__name__}")
    item = _entry(source_id, sources)
    if item is None:
        return False
    licence = item.get("licence")
    return (
        item.get("redistributable") == "yes"
        and isinstance(licence, str)
        and licence not in ("", "unknown")
    )


def serve_shared_allowed(source_id: str, sources: Sources | None = None) -> bool:
    """True only when rows from ``source_id`` may be shown to people other than the operator.

    That needs ``serve_shared: true``. An unknown source id is refused (False).
    ``sources`` None means the packaged manifest. A ``source_id`` that is not
    text raises ``ValueError``.
    """
    if not isinstance(source_id, str):
        raise ValueError(f"a source id must be text, got {type(source_id).__name__}")
    item = _entry(source_id, sources)
    return item is not None and item.get("serve_shared") is True


def lane_allowed(lane: str, mode: str, sources: Sources | None = None) -> tuple[bool, str]:
    """Whether a lane may run in ``mode``: ``(True, "")`` or ``(False, "licence")``.

    A lane is named by its source id. In ``"local"`` mode every lane is allowed
    (only the operator sees the answer). In ``"shared"`` mode a lane whose
    source has ``serve_shared: false``, or is not in the manifest, is refused
    with the reason ``LICENCE_REASON``, which coverage reports as
    ``not_enabled: licence``. An empty lane name or an unknown mode raises
    ``ValueError``.
    """
    if not isinstance(lane, str) or not lane.strip():
        raise ValueError("lane must be a non-empty source id")
    if mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}, got {mode!r}")
    if mode == "local":
        return True, ""
    if serve_shared_allowed(lane, sources):
        return True, ""
    return False, LICENCE_REASON


def _field(row: object, name: str) -> object:
    if isinstance(row, Mapping):
        return row.get(name)
    return getattr(row, name, None)


def _row_sources(row: object) -> list[str] | None:
    """The row's source followed by every lane that found it; None when any is missing or odd."""
    source = _field(row, "source")
    if source is None:
        source = _field(row, "source_id")
    if not isinstance(source, str) or not source:
        return None
    lanes = _field(row, "lanes")
    if lanes is None:
        return [source]
    if isinstance(lanes, (str, bytes)) or not isinstance(lanes, Iterable):
        return None
    names = list(lanes)
    if not all(isinstance(name, str) and name for name in names):
        return None
    return [source, *names]


def gate[Row](rows: Iterable[Row], context: str, sources: Sources | None = None) -> list[Row]:
    """The rows that may go to ``context``, in their order, as a new list.

    ``context`` is ``"export"`` (needs a redistributable source),
    ``"serve_shared"`` (needs ``serve_shared: true``) or ``"serve_local"``
    (everything passes). A row is a mapping or an object; its source is
    ``source`` (else ``source_id``). In export and shared serving a row with a
    missing or unknown source is dropped, and so is a merged row if any lane
    named in its ``lanes`` is not allowed, because a merged row may carry
    fields from every lane that found it (``n_users`` comes from Delicious).
    Rows are returned as they are, never copied or changed. An unknown
    context, or a single mapping or string passed as ``rows``, raises
    ``ValueError``.
    """
    if context not in CONTEXTS:
        raise ValueError(f"context must be one of {', '.join(CONTEXTS)}, got {context!r}")
    if isinstance(rows, (str, bytes, Mapping)) or not isinstance(rows, Iterable):
        raise ValueError("rows must be an iterable of rows, not a single row or a string")
    if context == "serve_local":
        return list(rows)
    allowed = redistributable if context == "export" else serve_shared_allowed
    kept: list[Row] = []
    for row in rows:
        names = _row_sources(row)
        if names is not None and all(allowed(name, sources) for name in names):
            kept.append(row)
    return kept


# --------------------------------------------------------------------- scrubbing


def _scrub(value: object) -> object:
    if isinstance(value, Mapping):
        return {
            key: _scrub(item)
            for key, item in value.items()
            if not (isinstance(key, str) and _norm_key(key) in _IDENTIFIER_NORMS)
        }
    if isinstance(value, (list, tuple)):
        return [_scrub(item) for item in value]
    return value


def scrub_identifiers(row: Mapping[str, Any] | object) -> dict[Any, Any]:
    """A copy of ``row`` without per-person identifiers, at any depth.

    A key is dropped when, ignoring case and punctuation, it is one of
    ``IDENTIFIER_KEYS`` (``user_id``, ``username``, ``author``, ``email``,
    ``ip``, ...). Nested mappings are scrubbed too, and lists and tuples inside
    become lists of scrubbed items. Everything else is kept as it is. ``row``
    is a mapping or a dataclass instance (read with ``dataclasses.asdict``);
    the input is never changed. Anything else raises ``ValueError``.
    """
    if isinstance(row, Mapping):
        data: Mapping[Any, Any] = row
    elif dataclasses.is_dataclass(row) and not isinstance(row, type):
        data = dataclasses.asdict(row)
    else:
        raise ValueError(f"a row must be a mapping or a dataclass, got {type(row).__name__}")
    return cast("dict[Any, Any]", _scrub(data))
