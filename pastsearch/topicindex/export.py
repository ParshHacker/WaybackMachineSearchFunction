"""The topic-index export: evidence Parquet in, a licence-checked, exclusion-filtered dataset out.

``export`` reads every evidence file under ``data_root/evidence`` (the schema
of ``pastsearch.topicindex.schema``), aggregates the rows, optionally joins
resolution facts from a resolution file (the archive-side join's output),
filters every row through the exclusion ledger and the licence manifest, and
writes, into an empty ``out_dir``:

- ``evidence/source=<id>/year=<yyyy>/part-<nnnnn>.parquet``: the rows, all
  twenty schema columns inside each file, sorted for topic lookups;
- ``join/topicindex.cdxj.gz`` with its ``.idx`` and ``.loc``: the CDXJ join
  projection of the resolved rows, only when there are any;
- ``sample/evidence.jsonl``: the first rows, as JSON Lines;
- ``schema/evidence.schema.json``: the JSON Schema of one row;
- ``README.md``: the datasheet;
- ``manifest.json``, written last: inputs, versions, counts and the SHA-256
  of every other file.

Two profiles. "public" fails closed: a row reaches a public file only after it
passed the ledger, the licence gate, the licence-column check and the row
check, in that order, and no public file is made from anything else.
"private" is for the operator's own use: it applies the ledger, keeps every
source, and says inside every file and on the README's first line that it is
not for publication.

This module must never:

- publish a row of a source the manifest does not mark redistributable, a row
  whose licence column differs from the manifest, or a row any active
  exclusion covers, whatever time range the exclusion names;
- publish resolution facts (a capture, a digest, a first capture time) of a
  resolution source the manifest does not mark redistributable, or when the
  operator did not ask for them;
- write a column beyond the twenty of the schema into a Parquet part or the
  sample, or a key beyond those of the join projection into the CDXJ lines;
- run without an exclusion ledger, or write into a folder that is not empty;
- put an origin or a prefix of the ledger into any file.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

import pastsearch
from pastsearch import licences, surt, util
from pastsearch.topicindex import cdxj, schema

__all__ = [
    "DEFAULT_KNOWN_BIASES",
    "EVIDENCE_LANES",
    "EXPORT_FORMAT",
    "EXPORT_FORMAT_VERSION",
    "PROFILES",
    "ExportError",
    "Manifest",
    "export",
]

# The name and version of the export format, written into the manifest and every part file.
EXPORT_FORMAT: str = "pastsearch-topic-index"
EXPORT_FORMAT_VERSION: str = "0.2"

# "public" may be published; "private" is for the operator alone.
PROFILES: tuple[str, ...] = ("public", "private")

# The lanes that give dated topic evidence; those without rows written are listed as absent.
EVIDENCE_LANES: tuple[str, ...] = ("delicious", "dmoz", "hn", "wikipedia")

# What every export says about its own slant, unless the caller gives other words.
DEFAULT_KNOWN_BIASES: tuple[str, ...] = (
    "Directory listings and Wikipedia citations favour well-known, English-language sites.",
    "An evidence date says a page existed by that day; it does not date the page's text.",
)


class ExportError(ValueError):
    """The export's inputs cannot be used: no evidence, another schema, a bad resolution file."""

    error_kind = "bad_request"


@dataclass(frozen=True)
class Manifest:
    """The manifest an export wrote: its path (``out_dir / "manifest.json"``) and its content."""

    path: Path
    data: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """A deep copy of the manifest's content."""
        return copy.deepcopy(self.data)


_BATCH_ROWS = 50_000
_MAX_PART = 99_999
_NAMES: tuple[str, ...] = schema.column_names()
_EXPORT_KV_FORMAT = f"{EXPORT_FORMAT}/{EXPORT_FORMAT_VERSION}"
_RESOLUTION_KV_KEY = "pastsearch_resolution_schema"
_RESOLUTION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("url", "VARCHAR"),
    ("evidence_year", "INTEGER"),
    ("urlkey", "VARCHAR"),
    ("capture_ts", "VARCHAR"),
    ("digest", "VARCHAR"),
    ("first_ts", "VARCHAR"),
)
# The fields a CDXJ line carries besides its urlkey and capture_ts (first_ts is added when known).
_JOIN_FIELDS: tuple[str, ...] = (
    "url",
    "source_id",
    "label",
    "label_kind",
    "evidence_date",
    "evidence_basis",
    "count",
    "digest",
    "licence",
)
_TEXT_CAPPED: tuple[str, ...] = ("title", "description", "label")
_AGG_KEY = "source_id, input_sha256, url, label, label_kind, evidence_year, source_item"
_STREAM_ORDER = (
    "a.source_id, a.evidence_year, a.label, a.url, a.label_kind, a.source_item, a.input_sha256"
)
_PART_ORDER = "label, url, label_kind, source_item, input_sha256"
_FOLDER_SAFE_RE = re.compile(r"[a-z][a-z0-9_]*")
# [M] The DMOZ attribution sentence's wording is not checked against DMOZ's own request.
_ATTRIBUTION: Mapping[str, str] = {
    "dmoz": "Contains data from the DMOZ Open Directory Project, licensed under CC BY 3.0.",
    "wikipedia": "Contains link facts from Wikipedia dumps (CC BY-SA 4.0); no article text.",
}
_PRIVATE_LINE = "Private export: not for publication."


# --------------------------------------------------------------------- small helpers


def _local_path(path: object, what: str) -> Path:
    if not isinstance(path, (str, os.PathLike)):
        raise ValueError(f"{what} must be a str or a path, got {type(path).__name__}")
    text = os.fspath(path)
    if not isinstance(text, str) or not text:
        raise ValueError(f"{what} must be a non-empty text path")
    if "://" in text:
        raise ValueError(f"remote inputs are refused: {text[:80]}")
    return Path(text)


def _sql_path(path: Path) -> str:
    return "'" + path.as_posix().replace("'", "''") + "'"


def _sql_text(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _jsonl(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def _json_document(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def _write_text(path: Path, text: str) -> None:
    """Write UTF-8 text with "\\n" line ends atomically: a temporary name, then ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _whole(value: object, what: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{what} must be a whole number of at least {minimum}")
    return value


def _check_exclusions(exclusions: object) -> tuple[str, dict[str, Any]]:
    """The ledger's version and freshness; ValueError when there is no usable ledger."""
    if exclusions is None:
        raise ValueError("exclusions is required: there is no export without an exclusion ledger")
    for method in ("filter", "version", "freshness"):
        if not callable(getattr(exclusions, method, None)):
            raise ValueError(f"exclusions must have a {method}() method, like ExclusionLedger")
    version = exclusions.version()  # type: ignore[attr-defined]
    freshness = exclusions.freshness()  # type: ignore[attr-defined]
    if not isinstance(version, str) or not version:
        raise ValueError("exclusions.version() must return non-empty text")
    if not isinstance(freshness, Mapping):
        raise ValueError("exclusions.freshness() must return a mapping")
    try:
        freshness = json.loads(json.dumps(dict(freshness), sort_keys=True))
    except (TypeError, ValueError):
        raise ValueError("exclusions.freshness() must be JSON-ready") from None
    return version, freshness


def _check_biases(known_biases: object) -> list[str]:
    if isinstance(known_biases, (str, bytes)) or not isinstance(known_biases, Sequence):
        raise ValueError("known_biases must be a sequence of text, not a single string")
    found = list(known_biases)
    if not all(isinstance(item, str) and item.strip() for item in found):
        raise ValueError("known_biases must hold non-empty text only")
    return found


def _kv(con: duckdb.DuckDBPyConnection, path: Path) -> dict[str, str]:
    rows = con.execute("SELECT key, value FROM parquet_kv_metadata(?)", [path.as_posix()])
    out: dict[str, str] = {}
    for key, value in rows.fetchall():
        name = key.decode("utf-8", "replace") if isinstance(key, bytes) else str(key)
        text = value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
        out[name] = text
    return out


def _columns(con: duckdb.DuckDBPyConnection, path: Path) -> list[tuple[str, str]]:
    rows = con.execute(
        "DESCRIBE SELECT * FROM read_parquet(?, hive_partitioning = false)", [[path.as_posix()]]
    ).fetchall()
    return [(str(row[0]), str(row[1])) for row in rows]


# --------------------------------------------------------------------- inputs


def _check_evidence(con: duckdb.DuckDBPyConnection, files: list[Path], root: Path) -> None:
    """ExportError naming the file when an evidence file has another schema version or columns."""
    wanted = [(column.name, column.sql_type) for column in schema.EVIDENCE_COLUMNS]
    for path in files:
        try:
            name = path.relative_to(root).as_posix()
        except ValueError:
            name = path.name
        try:
            metadata = _kv(con, path)
            columns = _columns(con, path)
        except duckdb.Error:
            raise ExportError(f"evidence file {name} is not a readable Parquet file") from None
        found = metadata.get(schema.EVIDENCE_KV_KEY)
        if found != str(schema.EVIDENCE_SCHEMA_VERSION):
            raise ExportError(
                f"evidence file {name} has {schema.EVIDENCE_KV_KEY} {found!r}, "
                f"expected {str(schema.EVIDENCE_SCHEMA_VERSION)!r}"
            )
        if columns != wanted:
            raise ExportError(f"evidence file {name} does not have the evidence schema's columns")


def _load_resolutions(con: duckdb.DuckDBPyConnection, resolutions: object) -> str:
    """Load the resolution file into the temporary table ``res``; return its resolution_source.

    ExportError naming the file when its metadata, columns or rows are not
    those of a resolution file.
    """
    path = _local_path(resolutions, "resolutions")
    name = path.name
    if not path.is_file():
        raise ExportError(f"resolution file {name} does not exist")
    try:
        metadata = _kv(con, path)
        columns = _columns(con, path)
    except duckdb.Error:
        raise ExportError(f"resolution file {name} is not a readable Parquet file") from None
    if metadata.get(_RESOLUTION_KV_KEY) != "1":
        raise ExportError(f"resolution file {name} does not have {_RESOLUTION_KV_KEY} '1'")
    source = metadata.get("resolution_source", "").strip()
    if not source:
        raise ExportError(f"resolution file {name} names no resolution_source")
    if columns != list(_RESOLUTION_COLUMNS):
        raise ExportError(f"resolution file {name} does not have the six resolution columns")
    con.execute(
        "CREATE TEMP TABLE res AS SELECT * FROM read_parquet(?, hive_partitioning = false)",
        [[path.as_posix()]],
    )
    bad = con.execute(
        "SELECT count(*) FROM res WHERE url IS NULL OR evidence_year IS NULL "
        "OR urlkey IS NULL OR urlkey = '' OR regexp_matches(urlkey, '[[:space:][:cntrl:]]') "
        "OR capture_ts IS NULL OR NOT regexp_full_match(capture_ts, '[0-9]{14}') "
        "OR digest IS NULL OR digest = '' "
        "OR (first_ts IS NOT NULL AND NOT regexp_full_match(first_ts, '[0-9]{14}'))"
    ).fetchone()
    if bad is None or bad[0]:
        raise ExportError(f"resolution file {name} holds rows without a usable urlkey or capture")
    duplicates = con.execute(
        "SELECT count(*) FROM (SELECT url, evidence_year FROM res "
        "GROUP BY url, evidence_year HAVING count(*) > 1)"
    ).fetchone()
    if duplicates is None or duplicates[0]:
        raise ExportError(f"resolution file {name} is not unique on (url, evidence_year)")
    return source


# --------------------------------------------------------------------- the parts


class _Parts:
    """Rows in step-5 order, split into part files per (source, year) of at most rows_per_file rows."""

    def __init__(self, out_dir: Path, rows_per_file: int) -> None:
        self.out_dir = out_dir
        self.rows_per_file = rows_per_file
        self.pending: list[tuple[Path, Path, int]] = []  # (jsonl, target, rows)
        self._group: tuple[str, int] | None = None
        self._seen: set[tuple[str, int]] = set()
        self._handle: Any = None
        self._count = 0
        self._part = 0

    def _target(self) -> Path:
        assert self._group is not None
        source_id, year = self._group
        return (
            self.out_dir
            / "evidence"
            / f"source={source_id}"
            / f"year={year:04d}"
            / f"part-{self._part:05d}.parquet"
        )

    def _open(self) -> None:
        if self._part > _MAX_PART:
            raise ExportError(f"more than {_MAX_PART + 1} parts for one year; raise rows_per_file")
        target = self._target()
        target.parent.mkdir(parents=True, exist_ok=True)
        jsonl = target.with_name(f"{target.name}.tmp-{os.getpid()}.jsonl")
        self._handle = open(jsonl, "w", encoding="utf-8", newline="\n")
        self.pending.append((jsonl, target, 0))
        self._count = 0

    def _close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None
            jsonl, target, _ = self.pending[-1]
            self.pending[-1] = (jsonl, target, self._count)

    def add(self, row: Mapping[str, Any]) -> None:
        group = (row["source_id"], row["evidence_year"])
        if group != self._group:
            if group in self._seen:
                raise RuntimeError("export rows did not arrive grouped by source and year")
            self._close()
            self._seen.add(group)
            self._group = group
            self._part = 0
            self._open()
        elif self._count >= self.rows_per_file:
            self._close()
            self._part += 1
            self._open()
        self._handle.write(_jsonl(row))
        self._count += 1

    def close(self) -> None:
        self._close()

    def write(self, profile: str) -> list[tuple[str, int]]:
        """COPY every staged part into Parquet; the (relative path, rows) of each part."""
        metadata = (
            f"{{{schema.EVIDENCE_KV_KEY}: {_sql_text(str(schema.EVIDENCE_SCHEMA_VERSION))}, "
            f"pastsearch_export_format: {_sql_text(_EXPORT_KV_FORMAT)}, "
            f"pastsearch_export_profile: {_sql_text(profile)}}}"
        )
        columns = ", ".join(f'"{name}"' for name in _NAMES)
        written: list[tuple[str, int]] = []
        con = duckdb.connect(":memory:")
        try:
            con.execute("SET threads=1")
            for jsonl, target, rows in self.pending:
                tmp = target.with_name(f"{target.name}.tmp-{os.getpid()}")
                try:
                    con.execute(
                        f"COPY (SELECT {columns} FROM read_json({_sql_path(jsonl)}, "
                        f"format='newline_delimited', columns={schema.duckdb_columns()}, "
                        f"hive_partitioning = false) "
                        f"ORDER BY {_PART_ORDER}) TO {_sql_path(tmp)} "
                        f"(FORMAT parquet, COMPRESSION zstd, KV_METADATA {metadata})"
                    )
                    os.replace(tmp, target)
                finally:
                    tmp.unlink(missing_ok=True)
                    jsonl.unlink(missing_ok=True)
                written.append((target.relative_to(self.out_dir).as_posix(), rows))
        finally:
            con.close()
        return written


# --------------------------------------------------------------------- the run


class _Tally:
    """Counts and spans gathered while rows are written."""

    def __init__(self) -> None:
        self.dropped_excluded = 0
        self.dropped_licence = 0
        self.dropped_text_cap = 0
        self.dropped_invalid = 0
        self.rows_written = 0
        self.resolved_rows = 0
        self.by_source: dict[str, int] = {}
        self.by_year: dict[str, int] = {}
        self.resolved_by: dict[str, dict[str, int]] = {}
        self.written_by: dict[str, dict[str, int]] = {}
        self.spans: dict[str, list[str]] = {}
        self.licences: dict[str, set[str]] = {}
        self.extractors: set[str] = set()
        self.input_licences: dict[tuple[str, str], set[str]] = {}
        self.input_extractors: dict[tuple[str, str], set[str]] = {}

    def add(self, row: Mapping[str, Any]) -> None:
        source_id = row["source_id"]
        year = f"{row['evidence_year']:04d}"
        day = row["evidence_date"]
        self.rows_written += 1
        self.by_source[source_id] = self.by_source.get(source_id, 0) + 1
        self.by_year[year] = self.by_year.get(year, 0) + 1
        per_year = self.written_by.setdefault(source_id, {})
        per_year[year] = per_year.get(year, 0) + 1
        resolved = self.resolved_by.setdefault(source_id, {})
        resolved.setdefault(year, 0)
        if row["resolved"]:
            self.resolved_rows += 1
            resolved[year] += 1
        span = self.spans.setdefault(source_id, [day, day])
        span[0] = min(span[0], day)
        span[1] = max(span[1], day)
        self.licences.setdefault(source_id, set()).add(row["licence"])
        self.extractors.add(row["extractor_version"])
        key = (source_id, row["input_sha256"])
        self.input_licences.setdefault(key, set()).add(row["licence"])
        self.input_extractors.setdefault(key, set()).add(row["extractor_version"])


def _ledger_key(row: Mapping[str, Any]) -> tuple[object, object]:
    # The time is None on purpose: a row publishes the URL, its evidence date and
    # (when resolved) a capture and a first_ts, so any active exclusion of the URL
    # must drop it whatever time range that exclusion names.
    return (row["url"], None)


def _over_cap(row: Mapping[str, Any]) -> bool:
    for name in _TEXT_CAPPED:
        value = row.get(name)
        if isinstance(value, str) and len(value) > schema.TEXT_LIMITS[name]:
            return True
    return False


def _check_private(record: Mapping[str, Any]) -> None:
    """ExportError when a private row cannot even be written: a null where the schema forbids one.

    The private profile does not run the row check, but a row's source_id
    still names a folder, so it must be a plain lower-case name.
    """
    for column in schema.EVIDENCE_COLUMNS:
        if not column.nullable and record[column.name] is None:
            raise ExportError(f"an evidence row holds null in column {column.name!r}")
    if not _FOLDER_SAFE_RE.fullmatch(record["source_id"]):
        raise ExportError("an evidence row holds a source_id that cannot name a folder")


def _filter_batch(
    rows: list[dict[str, Any]],
    *,
    public: bool,
    exclusions: Any,
    manifest_sources: Mapping[str, Mapping[str, Any]],
    tally: _Tally,
) -> list[tuple[dict[str, Any], str | None]]:
    """Step 5 for one batch: ledger, licence gate, licence column, row check; the survivors."""
    count = len(rows)
    rows = list(exclusions.filter(rows, key=_ledger_key))
    tally.dropped_excluded += count - len(rows)

    count = len(rows)
    rows = licences.gate(rows, "export" if public else "serve_local", manifest_sources)
    tally.dropped_licence += count - len(rows)

    survivors: list[tuple[dict[str, Any], str | None]] = []
    for row in rows:
        record = {name: row[name] for name in _NAMES}
        if public:
            entry = manifest_sources.get(row["source_id"])
            expected = entry.get("licence") if isinstance(entry, Mapping) else None
            if row["licence"] != expected:
                tally.dropped_licence += 1
                continue
            if _over_cap(row):
                tally.dropped_text_cap += 1
                continue
            try:
                record = schema.validate_row(record)
            except ValueError:
                tally.dropped_invalid += 1
                continue
        else:
            _check_private(record)
        first_ts = row.get("first_ts") if record["resolved"] else None
        survivors.append((record, first_ts))
    return survivors


def _join_row(record: Mapping[str, Any], first_ts: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {"urlkey": record["urlkey"], "capture_ts": record["capture_ts"]}
    for name in _JOIN_FIELDS:
        out[name] = record[name]
    if first_ts is not None:
        out["first_ts"] = first_ts
    return out


def _read_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    with open(path, encoding="utf-8", newline="\n") as handle:
        for line in handle:
            yield json.loads(line)


def _file_list(out_dir: Path) -> list[dict[str, Any]]:
    found = []
    for path in sorted(out_dir.rglob("*"), key=lambda item: item.as_posix()):
        if not path.is_file():
            continue
        rel = path.relative_to(out_dir).as_posix()
        if rel == "manifest.json":
            continue
        data = path.read_bytes()
        found.append({"path": rel, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    return sorted(found, key=lambda item: item["path"])


def _clean(out_dir: Path, created: bool) -> None:
    """Remove a failed export: the folder when this run made it, else everything in it."""
    if created:
        shutil.rmtree(out_dir, ignore_errors=True)
        return
    for child in list(out_dir.iterdir()) if out_dir.is_dir() else []:
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


# --------------------------------------------------------------------- the datasheet


def _one_line(text: object) -> str:
    return " ".join(str(text).split())


def _readme(
    data: Mapping[str, Any],
    manifest_sources: Mapping[str, Mapping[str, Any]],
    parts: list[tuple[str, int]],
    join_files: tuple[str, ...],
    sample_count: int,
) -> str:
    """The datasheet: deterministic text built from the manifest's content."""
    counts = data["counts"]
    lines: list[str] = []
    if data["profile"] == "private":
        lines += [_PRIVATE_LINE, ""]
    lines += [
        "# pastsearch topic index",
        "",
        "## What this is",
        "",
        f"A dated topic-to-URL index in the format {EXPORT_FORMAT} {EXPORT_FORMAT_VERSION}, "
        f"profile {data['profile']}, made by pastsearch {data['versions']['pastsearch']} "
        f"at {data['created_at']}.",
        "Each row says that a source pointed at a URL under a topic label by a given day. "
        "Rows hold pointers, labels and the short titles and descriptions a directory gave; "
        "they never hold page text.",
        f"URLs are keyed with the canonicaliser {data['versions']['canonicaliser']}; "
        "the original URL is always kept beside its key.",
    ]
    if data["git_commit"]:
        lines.append(f"Built from commit {data['git_commit']}.")
    for note in data["notes"]:
        lines.append(_one_line(note))
    lines += ["", "## Licences and attribution", ""]
    if not data["licences"]:
        lines.append("No rows were written, so no source needs attribution.")
    for source_id in sorted(data["licences"]):
        entry = manifest_sources.get(source_id)
        entry = entry if isinstance(entry, Mapping) else {}
        name = _one_line(entry.get("name") or source_id)
        licence = _one_line(entry.get("licence") or "unknown")
        licence_url = entry.get("licence_url") or "no licence URL given"
        lines.append(f"- {name} ({source_id}): licence {licence}, {licence_url}.")
        if data["licences"][source_id] != licence:
            lines.append(f"  The rows of this export say licence {data['licences'][source_id]}.")
        notes = _one_line(entry.get("notes") or "")
        if notes:
            lines.append(f"  {notes}")
        if source_id in _ATTRIBUTION:
            lines.append(f"  {_ATTRIBUTION[source_id]}")
    lines += [
        "",
        "## What a date means",
        "",
        "An evidence date shows only that a page existed by that day: a directory listed it, "
        "or an article cited or linked it, then. It does not date the page's text, and the "
        "text an archive holds for the URL may be from another day.",
        "",
        "## Counts",
        "",
        f"- Rows read: {counts['rows_read']}",
        f"- Rows after aggregation: {counts['rows_aggregated']}",
        f"- Rows written: {counts['rows_written']}",
        f"- Dropped by the exclusion ledger: {counts['dropped_excluded']}",
        f"- Dropped by licence: {counts['dropped_licence']}",
        f"- Dropped for over-long text: {counts['dropped_text_cap']}",
        f"- Dropped as invalid: {counts['dropped_invalid']}",
        f"- Resolved rows: {counts['resolved_rows']} "
        f"(fraction {data['resolved_fraction']}), CDXJ lines: {counts['cdxj_lines']}",
    ]
    for source_id in sorted(counts["by_source"]):
        span = data["date_spans"][source_id]
        lines.append(
            f"- {source_id}: {counts['by_source'][source_id]} rows, "
            f"evidence dates {span['from']} to {span['to']}"
        )
    for year in sorted(counts["by_year"]):
        lines.append(f"- {year}: {counts['by_year'][year]} rows")
    if data["lanes_absent"]:
        lines.append(f"- Evidence lanes with no rows: {', '.join(data['lanes_absent'])}")
    lines += ["", "## Known biases", ""]
    lines += [f"- {_one_line(bias)}" for bias in data["known_biases"]] or ["- None stated."]
    freshness = data["ledger"]["freshness"]
    by_reason = freshness.get("by_reason") if isinstance(freshness, Mapping) else None
    reasons = (
        ", ".join(
            f"{reason} {number}"
            for reason, number in sorted(by_reason.items())
            if isinstance(number, int) and number
        )
        if isinstance(by_reason, Mapping)
        else ""
    )
    active = freshness.get("active", "unknown") if isinstance(freshness, Mapping) else "unknown"
    lines += [
        "",
        "## Exclusions",
        "",
        f"Every row was checked against the exclusion ledger, version {data['ledger']['version']}.",
        f"Active entries: {active}" + (f" ({reasons})." if reasons else "."),
        f"Rows dropped by it: {counts['dropped_excluded']}. "
        "The ledger's prefixes and origins are not part of this export.",
        "",
        "## Files",
        "",
    ]
    for path, rows in parts:
        lines.append(f"- `{path}`: {rows} rows, all twenty columns inside the file.")
    lines.append(f"- `sample/evidence.jsonl`: the first {sample_count} rows, as JSON Lines.")
    lines.append("- `schema/evidence.schema.json`: the JSON Schema of one row.")
    for name in join_files:
        lines.append(f"- `join/{name}`: the CDXJ join projection of the resolved rows.")
    lines.append("- `README.md`: this datasheet.")
    lines.append("- `manifest.json`: inputs, versions, counts and the SHA-256 of every file.")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------- export


def export(
    out_dir: str | os.PathLike[str],
    *,
    data_root: str | os.PathLike[str],
    exclusions: Any,
    profile: str = "public",
    sources: Mapping[str, Mapping[str, Any]] | None = None,
    resolutions: str | os.PathLike[str] | None = None,
    publish_resolutions: bool = False,
    clock: Callable[[], float] = time.time,
    git_commit: str | None = None,
    known_biases: Sequence[str] = DEFAULT_KNOWN_BIASES,
    sample_rows: int = 100,
    rows_per_file: int = 1_000_000,
    lines_per_block: int = 3000,
) -> Manifest:
    """Export the evidence under ``data_root`` into the empty folder ``out_dir``; the manifest.

    ``exclusions`` is required: anything with ``filter(rows, key) -> list``,
    ``version() -> str`` and ``freshness() -> dict``, in practice an
    ``ExclusionLedger``. ``sources`` is a licence manifest as
    ``licences.load_sources`` returns it (None: the packaged one).
    ``resolutions`` is a resolution file (url, evidence_year, urlkey,
    capture_ts, digest, first_ts, with its metadata) whose facts are joined on
    (url, evidence_year).

    Rows are aggregated over (source_id, input_sha256, url, label, label_kind,
    evidence_year, source_item): the earliest evidence date, the summed count,
    the smallest other values. Each row then passes, in this order, the
    ledger (keyed by its URL with no time, so any active exclusion of the URL
    drops it), the licence gate (``"export"`` for public, ``"serve_local"``
    for private) and, for public only, the licence-column check and the row
    check (text caps, then ``schema.validate_row``). Resolution facts reach a
    public export only with ``publish_resolutions`` and a manifest that marks
    the file's own resolution_source redistributable; otherwise they are left
    out and a note says why.

    Raises ValueError, before anything is read or written, for an unknown
    profile, an out_dir that exists and is not empty, a missing or unusable
    ``exclusions``, a sample_rows below 0, a rows_per_file or lines_per_block
    below 1, or another bad argument. Raises ExportError (a ValueError) when
    no evidence file exists, when one has another schema version or other
    columns, or when the resolution file is not one. A failure after out_dir
    was made removes what this run wrote.
    """
    # Step 1: arguments, before anything is read.
    if not isinstance(profile, str) or profile not in PROFILES:
        raise ValueError(f"profile must be one of {', '.join(PROFILES)}")
    out_path = _local_path(out_dir, "out_dir")
    if out_path.exists() and (not out_path.is_dir() or any(out_path.iterdir())):
        raise ValueError("out_dir exists and is not an empty folder")
    root = _local_path(data_root, "data_root")
    _whole(sample_rows, "sample_rows", 0)
    _whole(rows_per_file, "rows_per_file", 1)
    _whole(lines_per_block, "lines_per_block", 1)
    if not isinstance(publish_resolutions, bool):
        raise ValueError("publish_resolutions must be true or false")
    if not callable(clock):
        raise ValueError("clock must be callable")
    if git_commit is not None and (
        not isinstance(git_commit, str) or not git_commit.strip() or len(git_commit.split()) != 1
    ):
        raise ValueError("git_commit must be one word of text, or None")
    biases = _check_biases(known_biases)
    if sources is not None and not isinstance(sources, Mapping):
        raise ValueError("sources must be a licence manifest mapping, or None")
    if resolutions is not None:
        _local_path(resolutions, "resolutions")
    ledger_version, freshness = _check_exclusions(exclusions)
    manifest_sources: Mapping[str, Mapping[str, Any]] = (
        licences.load_sources() if sources is None else sources
    )
    public = profile == "public"
    now = clock()
    if isinstance(now, bool) or not isinstance(now, (int, float)):
        raise ValueError("clock() must return Unix seconds")
    created_at = util.to_iso(datetime.fromtimestamp(now, UTC))

    con = duckdb.connect(":memory:")
    created = False
    staging = out_path / f".staging-{os.getpid()}"
    try:
        con.execute("SET threads=1")
        # Step 2: the evidence files.
        files = schema.evidence_files(root)
        if not files:
            raise ExportError("no evidence files were found under data_root")
        _check_evidence(con, files, root)
        paths = [path.as_posix() for path in files]

        # Step 4, first half: the resolution file is checked before anything is written.
        resolution_source: str | None = None
        keep_facts = False
        notes: list[str] = []
        if resolutions is not None:
            resolution_source = _load_resolutions(con, resolutions)
            if not public:
                keep_facts = True
            elif not publish_resolutions:
                notes.append(
                    f"Resolution facts from {resolution_source} were left out: "
                    "publish_resolutions is off."
                )
            elif not licences.redistributable(resolution_source, manifest_sources):
                notes.append(
                    f"Resolution facts from {resolution_source} were left out: the licence "
                    f"manifest does not mark {resolution_source} redistributable."
                )
            else:
                keep_facts = True

        created = not out_path.exists()
        out_path.mkdir(parents=True, exist_ok=True)
        staging.mkdir()
        con.execute(f"SET temp_directory={_sql_path(staging / 'duckdb')}")

        # Step 3: aggregate.
        con.execute(
            "CREATE TEMP TABLE agg AS SELECT "
            f"{_AGG_KEY}, min(evidence_date) AS evidence_date, "
            'CAST(sum("count") AS BIGINT) AS "count", min(title) AS title, '
            "min(description) AS description, min(urlkey_guess) AS urlkey_guess, "
            "min(canonicaliser) AS canonicaliser, min(evidence_basis) AS evidence_basis, "
            "min(licence) AS licence, min(extractor_version) AS extractor_version "
            f"FROM read_parquet(?, hive_partitioning = false) GROUP BY {_AGG_KEY}",
            [paths],
        )
        read_inputs = con.execute(
            "SELECT source_id, input_sha256, min(licence), min(extractor_version), count(*) "
            "FROM read_parquet(?, hive_partitioning = false) GROUP BY source_id, input_sha256 "
            "ORDER BY source_id, input_sha256",
            [paths],
        ).fetchall()
        rows_read = sum(int(row[4]) for row in read_inputs)
        aggregated = con.execute("SELECT count(*) FROM agg").fetchone()
        rows_aggregated = int(aggregated[0]) if aggregated else 0

        # Step 4, second half: the join, or the facts left out.
        if keep_facts:
            facts = (
                "r.urlkey AS urlkey, r.capture_ts AS capture_ts, r.digest AS digest, "
                "(r.url IS NOT NULL) AS resolved, r.first_ts AS first_ts"
            )
            join = "LEFT JOIN res AS r ON a.url = r.url AND a.evidence_year = r.evidence_year"
        else:
            facts = (
                "CAST(NULL AS VARCHAR) AS urlkey, CAST(NULL AS VARCHAR) AS capture_ts, "
                "CAST(NULL AS VARCHAR) AS digest, false AS resolved, "
                "CAST(NULL AS VARCHAR) AS first_ts"
            )
            join = ""
        stream = con.execute(
            "SELECT a.url, a.urlkey_guess, a.canonicaliser, a.evidence_date, a.evidence_year, "
            "a.evidence_basis, a.label, a.label_kind, a.count, a.title, a.description, "
            "a.source_id, a.source_item, a.licence, a.input_sha256, a.extractor_version, "
            f"{facts} FROM agg AS a {join} ORDER BY {_STREAM_ORDER}"
        )
        names = [column[0] for column in stream.description]

        # Step 5: filter in batches, stage the survivors.
        tally = _Tally()
        parts = _Parts(out_path, rows_per_file)
        sample: list[dict[str, Any]] = []
        join_path = staging / "join.jsonl"
        try:
            with open(join_path, "w", encoding="utf-8", newline="\n") as join_handle:
                while True:
                    chunk = stream.fetchmany(_BATCH_ROWS)
                    if not chunk:
                        break
                    batch = [dict(zip(names, values, strict=True)) for values in chunk]
                    for record, first_ts in _filter_batch(
                        batch,
                        public=public,
                        exclusions=exclusions,
                        manifest_sources=manifest_sources,
                        tally=tally,
                    ):
                        parts.add(record)
                        tally.add(record)
                        if len(sample) < sample_rows:
                            sample.append(record)
                        if record["resolved"]:
                            join_handle.write(_jsonl(_join_row(record, first_ts)))
        finally:
            parts.close()

        # Step 6: the Parquet parts.
        written_parts = parts.write(profile)

        # Step 7: the join projection, only when published resolved rows exist.
        cdxj_lines = 0
        join_files: tuple[str, ...] = ()
        if tally.resolved_rows:
            report = cdxj.write_cdxj(
                _read_jsonl(join_path),
                out_path / "join",
                name="topicindex",
                lines_per_block=lines_per_block,
            )
            cdxj_lines = report.lines
            join_files = report.files

        # Step 8: the sample. Step 9: the schema.
        _write_text(out_path / "sample" / "evidence.jsonl", "".join(_jsonl(row) for row in sample))
        _write_text(
            out_path / "schema" / "evidence.schema.json", _json_document(schema.json_schema())
        )

        con.close()
        shutil.rmtree(staging)

        # The manifest's content, then the datasheet built from it, then the manifest.
        inputs = []
        for source_id, input_sha256, licence, extractor, count in read_inputs:
            key = (source_id, input_sha256)
            if key in tally.input_licences:
                licence = min(tally.input_licences[key])
                extractor = min(tally.input_extractors[key])
            elif public:
                continue
            inputs.append(
                {
                    "source_id": source_id,
                    "input_sha256": input_sha256,
                    "licence": licence,
                    "extractor_version": extractor,
                    "rows_read": int(count),
                }
            )
        written = tally.rows_written
        data: dict[str, Any] = {
            "format": EXPORT_FORMAT,
            "format_version": EXPORT_FORMAT_VERSION,
            "profile": profile,
            "created_at": created_at,
            "versions": {
                "pastsearch": pastsearch.__version__,
                "evidence_schema": schema.EVIDENCE_SCHEMA_VERSION,
                "canonicaliser": surt.CANONICALISER_VERSION,
                "extractors": sorted(tally.extractors),
            },
            "git_commit": git_commit,
            "inputs": inputs,
            "licences": {sid: min(values) for sid, values in sorted(tally.licences.items())},
            "ledger": {"version": ledger_version, "freshness": freshness},
            "counts": {
                "rows_read": rows_read,
                "rows_aggregated": rows_aggregated,
                "rows_written": written,
                "dropped_excluded": tally.dropped_excluded,
                "dropped_licence": tally.dropped_licence,
                "dropped_text_cap": tally.dropped_text_cap,
                "dropped_invalid": tally.dropped_invalid,
                "resolved_rows": tally.resolved_rows,
                "cdxj_lines": cdxj_lines,
                "by_source": dict(sorted(tally.by_source.items())),
                "by_year": dict(sorted(tally.by_year.items())),
            },
            "resolved_fraction": round(tally.resolved_rows / written, 4) if written else 0.0,
            "resolved_fractions": {
                sid: {
                    year: round(tally.resolved_by[sid][year] / number, 4)
                    for year, number in sorted(years.items())
                }
                for sid, years in sorted(tally.written_by.items())
            },
            "date_spans": {
                sid: {"from": span[0], "to": span[1]} for sid, span in sorted(tally.spans.items())
            },
            "known_biases": biases,
            "lanes_absent": sorted(set(EVIDENCE_LANES) - set(tally.by_source)),
            "resolution": {"source": resolution_source, "published": keep_facts},
            "files": [],
            "notes": notes,
        }
        # Step 10: the datasheet.
        _write_text(
            out_path / "README.md",
            _readme(data, manifest_sources, written_parts, join_files, len(sample)),
        )
        # Step 11: the manifest, last.
        data["files"] = _file_list(out_path)
        manifest_path = out_path / "manifest.json"
        _write_text(manifest_path, _json_document(data))
    except BaseException:
        con.close()
        if out_path.is_dir() and (created or staging.exists() or any(out_path.iterdir())):
            _clean(out_path, created)
        raise
    return Manifest(path=manifest_path, data=copy.deepcopy(data))
