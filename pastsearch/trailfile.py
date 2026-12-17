"""Trail files: a named list of pointers a person keeps, written out and read back.

A trail is what a person collected while asking the web's past: pointers to
pages, each with an optional exact capture, digest, short labels, source,
title and note. ``export_trail`` writes one as JSON, CSV, Markdown or
citation text; ``import_trail`` reads JSON or CSV back; ``visible_pointers``
hides what the exclusion ledger or the licence manifest keeps from a viewer.

Pointer rules, checked on import and on export:

- url: an http(s) URL that ``surt.urlkey_guess`` accepts, with no control
  characters;
- capture_ts: None or an exact capture (14 digits, or ISO text with a time
  that ``util.to_ts14`` reads), always stored and written as 14 digits;
- digest: None or 32 base32 characters (a "sha1:" prefix is stripped);
- labels: at most 10 short tags matching ``^[A-Za-z0-9][A-Za-z0-9 ._:-]{0,39}$``;
  a label that does not match is dropped and the pointer stays;
- source_id: None or one of ``models.SOURCES``;
- title, note and found_by: None or text.

An import keeps only url, capture_ts, digest, labels and source_id: a title,
a note or any unknown field in a file is never read back, so a shared trail
cannot carry text into another person's store. A bad pointer is skipped and
recorded in ``Trail.skipped``; export refuses a bad trail with ``ValueError``.
"""

from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from pastsearch import cite, config, licences, linkout, surt, util
from pastsearch.models import SOURCES

__all__ = [
    "CSV_COLUMNS",
    "FORMATS",
    "MAX_IMPORT_CHARS",
    "MAX_POINTERS",
    "TRAIL_FORMAT",
    "TRAIL_SCHEMA_VERSION",
    "Trail",
    "TrailPointer",
    "export_trail",
    "import_trail",
    "visible_pointers",
]

TRAIL_FORMAT: str = "pastsearch-trail"
TRAIL_SCHEMA_VERSION: int = 1
FORMATS: tuple[str, ...] = ("json", "csv", "markdown", "cite")
CSV_COLUMNS: tuple[str, ...] = ("url", "capture_ts", "digest", "labels", "source_id", "title")
MAX_POINTERS: int = 10_000
MAX_IMPORT_CHARS: int = 5_000_000

_NOTE_COLUMNS: tuple[str, ...] = ("note", "found_by")
_MAX_LABELS = 10
_MAX_NAME_CHARS = 200
_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._:-]{0,39}")
_DIGEST_RE = re.compile(r"[A-Z2-7]{32}")
_TS14_RE = re.compile(r"[0-9]{14}")
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_MD_SPECIAL_RE = re.compile(r"([\\`*_\[\]()<>#|!])")
_MD_LINK_ESCAPES = {"(": "%28", ")": "%29", " ": "%20"}
_CSV_IMPORT_NAME = "Imported trail"


@dataclass(frozen=True)
class TrailPointer:
    """One pointer of a trail. Checked by ``import_trail`` and ``export_trail``, not here.

    ``url`` is the page's address; ``capture_ts`` an exact capture (14 digits
    once checked) or None; ``digest`` the payload digest in base32 or None;
    ``labels`` short tags; ``source_id`` one of ``models.SOURCES`` or None;
    ``title`` the page title; ``note`` the person's own note and ``found_by``
    how it was found (both written only with ``include_notes``).
    """

    url: str
    capture_ts: str | None = None
    digest: str | None = None
    labels: tuple[str, ...] = ()
    source_id: str | None = None
    title: str | None = None
    note: str | None = None
    found_by: str | None = None


@dataclass
class Trail:
    """A named trail: its pointers, when it was made, and what an import skipped.

    ``name`` is 1 to 200 characters without control characters.
    ``created_at`` is an instant ("YYYY-MM-DDTHH:MM:SSZ") or None.
    ``skipped`` lists ``{"index": i, "reason": text}`` for each pointer an
    import could not keep.
    """

    name: str
    pointers: list[TrailPointer]
    created_at: str | None = None
    skipped: list[dict[str, Any]] = field(default_factory=list)


# ------------------------------------------------------------------ checks


def _has_control(text: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in text)


def _check_name(name: object) -> str:
    if not isinstance(name, str) or not 1 <= len(name) <= _MAX_NAME_CHARS:
        raise ValueError(f"trail name must be 1 to {_MAX_NAME_CHARS} characters")
    if _has_control(name):
        raise ValueError("trail name must not contain control characters")
    return name


def _instant(value: object) -> str | None:
    """The value as "YYYY-MM-DDTHH:MM:SSZ" when it is a string naming an instant, else None."""
    if not isinstance(value, str) or "T" not in value:
        return None
    return util.to_iso(value)


def _check_url(url: object) -> str:
    if not isinstance(url, str) or not url:
        raise ValueError("url is missing")
    if _has_control(url):
        raise ValueError("url contains control characters")
    try:
        scheme = urlsplit(url).scheme.lower()
    except ValueError:
        raise ValueError("url is not a valid URL") from None
    if scheme not in ("http", "https"):
        raise ValueError("url is not an http(s) URL")
    try:
        surt.urlkey_guess(url)
    except ValueError:
        raise ValueError("url has no usable host") from None
    return url


def _check_ts(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and (_TS14_RE.fullmatch(value) or "T" in value):
        ts14 = util.to_ts14(value)
        if ts14 is not None:
            return ts14
    raise ValueError("capture_ts is not an exact capture")


def _check_digest(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value[5:] if value[:5].lower() == "sha1:" else value
        if _DIGEST_RE.fullmatch(text):
            return text
    raise ValueError("digest is not 32 base32 characters")


def _clean_labels(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError("labels is not a list")
    kept = [lab for lab in value if isinstance(lab, str) and _LABEL_RE.fullmatch(lab)]
    return tuple(kept[:_MAX_LABELS])


def _check_source(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and value in SOURCES:
        return value
    raise ValueError("source_id is not a known source")


def _optional_text(name: str, value: object) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise ValueError(f"{name} is not text")


def _checked(p: TrailPointer) -> TrailPointer:
    """The pointer with capture_ts as 14 digits, digest without prefix and labels filtered."""
    if not isinstance(p, TrailPointer):
        raise ValueError("a trail pointer must be a TrailPointer")
    return TrailPointer(
        url=_check_url(p.url),
        capture_ts=_check_ts(p.capture_ts),
        digest=_check_digest(p.digest),
        labels=_clean_labels(p.labels),
        source_id=_check_source(p.source_id),
        title=_optional_text("title", p.title),
        note=_optional_text("note", p.note),
        found_by=_optional_text("found_by", p.found_by),
    )


def _checked_trail(trail: Trail) -> tuple[str, str | None, list[TrailPointer]]:
    if not isinstance(trail, Trail):
        raise ValueError("trail must be a Trail")
    name = _check_name(trail.name)
    created_at = None
    if trail.created_at is not None:
        created_at = _instant(trail.created_at)
        if created_at is None:
            raise ValueError("created_at is not an instant")
    if not isinstance(trail.pointers, list):
        raise ValueError("trail.pointers must be a list")
    if len(trail.pointers) > MAX_POINTERS:
        raise ValueError(f"a trail holds at most {MAX_POINTERS} pointers")
    pointers: list[TrailPointer] = []
    for index, p in enumerate(trail.pointers):
        try:
            pointers.append(_checked(p))
        except ValueError as exc:
            raise ValueError(f"pointer {index}: {exc}") from None
    return name, created_at, pointers


# ------------------------------------------------------------------ export


def _formula_safe(value: str | None) -> str:
    if value is None:
        return ""
    if value.startswith(_FORMULA_START):
        return "'" + value
    return value


def _md_text(text: str) -> str:
    return _MD_SPECIAL_RE.sub(r"\\\1", " ".join(text.split()))


def _md_link(p: TrailPointer) -> str:
    if p.source_id == "wayback" and p.capture_ts is not None:
        link = linkout.wayback_replay_url(p.url, p.capture_ts)
    else:
        link = p.url
    return re.sub(r"[() ]", lambda m: _MD_LINK_ESCAPES[m.group()], link)


def _export_json(
    name: str, created_at: str | None, pointers: list[TrailPointer], include_notes: bool
) -> str:
    rows: list[dict[str, Any]] = []
    for p in pointers:
        row: dict[str, Any] = {
            "url": p.url,
            "capture_ts": p.capture_ts,
            "digest": p.digest,
            "labels": list(p.labels),
            "source_id": p.source_id,
            "title": p.title,
        }
        if include_notes:
            row["note"] = p.note
            row["found_by"] = p.found_by
        rows.append(row)
    doc = {
        "format": TRAIL_FORMAT,
        "schema_version": TRAIL_SCHEMA_VERSION,
        "name": name,
        "created_at": created_at,
        "pointers": rows,
    }
    return json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def _export_csv(pointers: list[TrailPointer], include_notes: bool) -> str:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    header = list(CSV_COLUMNS) + (list(_NOTE_COLUMNS) if include_notes else [])
    writer.writerow(header)
    for p in pointers:
        row = [
            p.url,
            p.capture_ts or "",
            p.digest or "",
            ";".join(p.labels),
            p.source_id or "",
            _formula_safe(p.title),
        ]
        if include_notes:
            row += [_formula_safe(p.note), _formula_safe(p.found_by)]
        writer.writerow(row)
    return buffer.getvalue()


def _export_markdown(name: str, pointers: list[TrailPointer]) -> str:
    lines = [f"# {_md_text(name)}", ""]
    for p in pointers:
        shown = _md_text(p.title or "") or _md_text(p.url)
        day = f"{p.capture_ts[:4]}-{p.capture_ts[4:6]}-{p.capture_ts[6:8]}" if p.capture_ts else ""
        captured = day or "unknown"
        labels = ", ".join(_md_text(lab) for lab in p.labels) or "(none)"
        lines.append(f"- [{shown}]({_md_link(p)}) captured {captured}; labels: {labels}")
    return "\n".join(lines) + "\n"


def _export_cite(pointers: list[TrailPointer]) -> str:
    dicts = [
        {
            "url": p.url,
            "capture_ts": p.capture_ts,
            "digest": p.digest,
            "source_id": p.source_id,
            "title": p.title,
        }
        for p in pointers
    ]
    return cite.cite(dicts, fmt="text")


def export_trail(trail: Trail, fmt: str, include_notes: bool = False) -> str:
    """The trail written in ``fmt``, one of ``FORMATS``.

    "json": a JSON document with format, schema_version, name, created_at and
    pointers (url, capture_ts, digest, labels, source_id, title; note and
    found_by only with ``include_notes``). "csv": a header of ``CSV_COLUMNS``
    (plus note and found_by with ``include_notes``), labels joined with ";",
    and a leading "'" on a title, note or found_by cell that a spreadsheet
    would run as a formula. "markdown": a heading with the name, then one line
    per pointer linking to the Wayback replay of a Wayback capture, else to
    the page. "cite": ``cite.cite`` text, one line per pointer. capture_ts is
    always written as 14 digits.

    An unknown ``fmt``, a non-bool ``include_notes`` or a bad trail (name,
    created_at, too many pointers, or a pointer breaking the module's rules)
    raises ``ValueError``.
    """
    if fmt not in FORMATS:
        raise ValueError(f"fmt must be one of {', '.join(FORMATS)}, got {fmt!r}")
    if not isinstance(include_notes, bool):
        raise ValueError("include_notes must be a bool")
    name, created_at, pointers = _checked_trail(trail)
    if fmt == "json":
        return _export_json(name, created_at, pointers, include_notes)
    if fmt == "csv":
        return _export_csv(pointers, include_notes)
    if fmt == "markdown":
        return _export_markdown(name, pointers)
    return _export_cite(pointers)


# ------------------------------------------------------------------ import


def _from_fields(raw: Mapping[str, Any]) -> TrailPointer:
    """A checked pointer from url, capture_ts, digest, labels and source_id only."""
    return _checked(
        TrailPointer(
            url=raw.get("url"),  # type: ignore[arg-type]
            capture_ts=raw.get("capture_ts"),
            digest=raw.get("digest"),
            labels=raw.get("labels"),  # type: ignore[arg-type]
            source_id=raw.get("source_id"),
        )
    )


def _read_pointers(items: Sequence[object], trail: Trail) -> None:
    for index, raw in enumerate(items):
        if not isinstance(raw, Mapping):
            trail.skipped.append({"index": index, "reason": "pointer is not an object"})
            continue
        try:
            trail.pointers.append(_from_fields(raw))
        except ValueError as exc:
            trail.skipped.append({"index": index, "reason": str(exc)})


def _import_json(text: str) -> Trail:
    try:
        doc = json.loads(text)
    except ValueError:
        raise ValueError("trail file is not valid JSON") from None
    if not isinstance(doc, dict):
        raise ValueError("trail file is not a JSON object")
    if doc.get("format") != TRAIL_FORMAT:
        raise ValueError(f"trail file format must be {TRAIL_FORMAT!r}")
    version = doc.get("schema_version")
    if isinstance(version, bool) or version != TRAIL_SCHEMA_VERSION:
        raise ValueError(f"trail schema_version must be {TRAIL_SCHEMA_VERSION}")
    items = doc.get("pointers")
    if items is None:
        items = []
    if not isinstance(items, list):
        raise ValueError("trail pointers must be a list")
    if len(items) > MAX_POINTERS:
        raise ValueError(f"a trail holds at most {MAX_POINTERS} pointers")
    trail = Trail(name=_check_name(doc.get("name")), pointers=[], created_at=None)
    trail.created_at = _instant(doc.get("created_at"))
    _read_pointers(items, trail)
    return trail


def _blank_none(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    return text or None


def _import_csv(text: str) -> Trail:
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = [cell.strip() for cell in next(reader)]
    except StopIteration:
        raise ValueError("trail CSV is empty") from None
    if "url" not in header:
        raise ValueError("trail CSV header must contain url")
    wanted = {col: header.index(col) for col in CSV_COLUMNS if col in header}
    rows: list[dict[str, Any]] = []
    for cells in reader:
        if not any(cell.strip() for cell in cells):
            continue
        if len(rows) >= MAX_POINTERS:
            raise ValueError(f"a trail holds at most {MAX_POINTERS} pointers")
        row = {col: (cells[i] if i < len(cells) else None) for col, i in wanted.items()}
        labels = _blank_none(row.get("labels"))
        rows.append(
            {
                "url": _blank_none(row.get("url")),
                "capture_ts": _blank_none(row.get("capture_ts")),
                "digest": _blank_none(row.get("digest")),
                "labels": [lab.strip() for lab in labels.split(";")] if labels else None,
                "source_id": _blank_none(row.get("source_id")),
            }
        )
    trail = Trail(name=_CSV_IMPORT_NAME, pointers=[], created_at=None)
    _read_pointers(rows, trail)
    return trail


def import_trail(text: str) -> Trail:
    """Read a trail written as JSON or CSV by ``export_trail`` (or by hand).

    The text is JSON when its first non-space character is "{", else CSV with
    a header that contains url and may contain any of ``CSV_COLUMNS``. JSON
    must have format ``TRAIL_FORMAT`` and schema_version 1. Only url,
    capture_ts, digest, labels and source_id are read; title, note, found_by
    and unknown fields are dropped. A bad pointer is skipped and recorded in
    ``skipped``. created_at is kept (as an instant) when it is one, else None.
    A CSV trail is named "Imported trail".

    Raises ``ValueError`` for a non-string, text longer than
    ``MAX_IMPORT_CHARS``, more than ``MAX_POINTERS`` pointers, invalid JSON, a
    wrong format string or schema version, a bad name, or a CSV without a url
    column.
    """
    if not isinstance(text, str):
        raise ValueError(f"text must be a string, got {type(text).__name__}")
    if len(text) > MAX_IMPORT_CHARS:
        raise ValueError(f"trail text is longer than {MAX_IMPORT_CHARS} characters")
    body = text.lstrip()
    if body.startswith("﻿"):
        body = body[1:].lstrip()
    if body.startswith("{"):
        return _import_json(body)
    return _import_csv(body)


# ------------------------------------------------------------------ viewing


def visible_pointers(
    trail: Trail,
    *,
    is_excluded: Callable[[str, object], bool],
    mode: str,
    sources: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[TrailPointer]:
    """The pointers of ``trail`` a viewer in ``mode`` may see, in order.

    A pointer for which ``is_excluded(url, capture_ts)`` is True is dropped
    (pass ``ExclusionLedger.is_excluded``). In "shared" mode a pointer is kept
    only when ``licences.gate`` lets a row of its source_id through to
    "serve_shared" under ``sources`` (None means the packaged manifest), so a
    pointer without a source_id is dropped. In "local" mode only the ledger
    applies. A mode outside ``config.MODES`` or a non-callable
    ``is_excluded`` raises ``ValueError``.
    """
    if not isinstance(mode, str) or mode not in config.MODES:
        raise ValueError(f"mode must be one of {', '.join(config.MODES)}, got {mode!r}")
    if not callable(is_excluded):
        raise ValueError("is_excluded must be callable")
    if not isinstance(trail, Trail):
        raise ValueError("trail must be a Trail")
    kept: list[TrailPointer] = []
    for p in trail.pointers:
        if is_excluded(p.url, p.capture_ts):
            continue
        if mode == "shared":
            if p.source_id is None:
                continue
            if not licences.gate([{"source_id": p.source_id}], "serve_shared", sources):
                continue
        kept.append(p)
    return kept
