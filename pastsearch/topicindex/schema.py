"""The evidence row of the open topic index, and the Parquet files that hold it.

One evidence row says that a source (a DMOZ listing, a Wikipedia citation or
link) pointed at a URL under a topic label by a given day. Every writer
(``pastsearch.sources``) and every reader (``pastsearch.topicindex.export``
and the archive-side join) uses the one schema defined here: twenty columns,
in a fixed order, with the rules of ``validate_row``.

Files live at ``<data_root>/evidence/<source_id>/<year>/<sha16>-<part>.parquet``,
where ``sha16`` is the first 16 hex digits of the input file's SHA-256. One
file holds one source, one input and one evidence year, its rows sorted by
every column in schema order, with the key-value metadata
``{"pastsearch_evidence_schema": "1", "source_id": ..., "input_sha256": ...}``.
``write_evidence`` replaces every earlier file of the same input, so a rerun
of an ingest gives the same tree as a first run.

This module must never:

- accept a row that breaks a rule of ``validate_row``: a URL with user info,
  a urlkey guess that is not ``surt.urlkey_guess(url)``, a resolved flag that
  disagrees with its fields;
- leave a half-written input behind: new files are staged and moved into
  place only when every row was written, and the old files come back if the
  move fails;
- echo a URL or any other row value in an error message, because a URL may
  carry a credential.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

import duckdb

from pastsearch import models, surt

__all__ = [
    "EVIDENCE_COLUMNS",
    "EVIDENCE_KV_KEY",
    "EVIDENCE_SCHEMA_VERSION",
    "LABEL_KINDS",
    "TEXT_LIMITS",
    "Column",
    "WriteReport",
    "column_names",
    "duckdb_columns",
    "evidence_files",
    "evidence_path",
    "json_schema",
    "validate_row",
    "write_evidence",
]

# The version of this schema, written into every evidence file's metadata.
EVIDENCE_SCHEMA_VERSION: int = 1

# The key-value metadata key that carries EVIDENCE_SCHEMA_VERSION.
EVIDENCE_KV_KEY: str = "pastsearch_evidence_schema"

# What kind of topic label a row carries.
LABEL_KINDS: tuple[str, ...] = (
    "dir",
    "wiki_cite",
    "wiki_link",
    "wiki_link_first_seen",
    "tag",
    "anchor",
    "title",
)

# The longest text, in characters, each capped column may hold.
TEXT_LIMITS: Mapping[str, int] = MappingProxyType(
    {"url": 2048, "label": 1024, "title": 256, "description": 200}
)


@dataclass(frozen=True)
class Column:
    """One column of the evidence schema.

    ``sql_type`` is the DuckDB type ("VARCHAR", "INTEGER" or "BOOLEAN"),
    ``nullable`` says whether the column may hold null, and ``doc`` is one
    sentence used in the JSON Schema and the export's datasheet.
    """

    name: str
    sql_type: str
    nullable: bool
    doc: str


# The twenty columns of an evidence row, in file order.
EVIDENCE_COLUMNS: tuple[Column, ...] = (
    Column(
        "url",
        "VARCHAR",
        False,
        "The http or https URL as the source gave it, unwrapped from any archive replay link.",
    ),
    Column(
        "urlkey_guess",
        "VARCHAR",
        False,
        "The urlkey that surt.urlkey_guess gives the URL, the join key before resolution.",
    ),
    Column("urlkey", "VARCHAR", True, "The archive's own urlkey, set only on a resolved row."),
    Column(
        "capture_ts",
        "VARCHAR",
        True,
        "The 14-digit timestamp of the resolved capture, set only on a resolved row.",
    ),
    Column(
        "digest",
        "VARCHAR",
        True,
        "The payload digest of the resolved capture as the CDX gives it, set only on a resolved row.",
    ),
    Column(
        "resolved", "BOOLEAN", False, "True exactly when urlkey, capture_ts and digest are set."
    ),
    Column(
        "canonicaliser",
        "VARCHAR",
        False,
        "The version of the canonicaliser that made urlkey_guess.",
    ),
    Column(
        "evidence_date",
        "VARCHAR",
        False,
        "The day of the pointer as YYYY-MM-DD: the page existed by that day.",
    ),
    Column("evidence_year", "INTEGER", False, "The year of evidence_date."),
    Column(
        "evidence_basis",
        "VARCHAR",
        False,
        "What kind of pointer dates the row: a listing, a citation, a bookmark or a post.",
    ),
    Column(
        "label",
        "VARCHAR",
        False,
        "The topic label, such as a directory path or a Wikipedia article title.",
    ),
    Column("label_kind", "VARCHAR", False, "What kind of topic label the row carries."),
    Column(
        "count",
        "INTEGER",
        False,
        "How often the pointer occurs in the unit named by source_item, at least 1.",
    ),
    Column("title", "VARCHAR", True, "The title the source gave the URL, when it gave one."),
    Column(
        "description",
        "VARCHAR",
        True,
        "The description the source gave the URL, when it gave one.",
    ),
    Column(
        "source_id", "VARCHAR", False, "The source of the row, as the licence manifest names it."
    ),
    Column(
        "source_item",
        "VARCHAR",
        True,
        "The unit of the source that holds the pointer, such as a directory category or an article.",
    ),
    Column(
        "licence",
        "VARCHAR",
        False,
        "The licence the licence manifest gave the source when the row was written.",
    ),
    Column(
        "input_sha256",
        "VARCHAR",
        False,
        "The SHA-256 of the input file's bytes, in lower-case hex.",
    ),
    Column("extractor_version", "VARCHAR", False, "The version of the module that wrote the row."),
)


@dataclass(frozen=True)
class WriteReport:
    """What ``write_evidence`` did.

    ``files`` are POSIX paths relative to ``data_root``, sorted;
    ``rows_by_year`` counts the rows written per evidence year; ``removed``
    counts the earlier part files of the same input that were deleted.
    """

    rows_written: int
    files: tuple[str, ...]
    rows_by_year: dict[int, int]
    removed: int


_NAMES: tuple[str, ...] = tuple(column.name for column in EVIDENCE_COLUMNS)
_NAME_SET = frozenset(_NAMES)
_INT32_MIN = -(2**31)
_INT32_MAX = 2**31 - 1
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_TS14_RE = re.compile(r"[0-9]{14}")
_DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_SOURCE_DIR_RE = re.compile(r"[a-z][a-z0-9_]*")
_YEAR_DIR_RE = re.compile(r"[0-9]{4}")
_PART_RE = re.compile(r"[0-9a-f]{16}-[0-9]{5}\.parquet")
_KV_KEY_RE = re.compile(r"[a-z_][a-z0-9_]*")
_MAX_PART = 99_999
_PATTERNS: Mapping[str, str] = MappingProxyType(
    {
        "capture_ts": "^[0-9]{14}$",
        "evidence_date": "^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
        "input_sha256": "^[0-9a-f]{64}$",
    }
)
_JSON_TYPES: Mapping[str, str] = MappingProxyType(
    {"VARCHAR": "string", "INTEGER": "integer", "BOOLEAN": "boolean"}
)


# --------------------------------------------------------------------- the schema


def column_names() -> tuple[str, ...]:
    """The twenty column names of an evidence row, in file order."""
    return _NAMES


def duckdb_columns() -> str:
    """The ``columns`` map literal for DuckDB's ``read_json``, in file order.

    For example ``{'url': 'VARCHAR', 'urlkey_guess': 'VARCHAR', ...}``.
    """
    inner = ", ".join(f"'{column.name}': '{column.sql_type}'" for column in EVIDENCE_COLUMNS)
    return "{" + inner + "}"


def _enums() -> dict[str, tuple[str, ...]]:
    return {
        "evidence_basis": tuple(models.EVIDENCE_BASES),
        "label_kind": LABEL_KINDS,
        "source_id": tuple(models.SOURCES),
    }


def json_schema() -> dict[str, Any]:
    """A JSON Schema (draft 2020-12) for one evidence row, as a new dict on every call.

    Every column is a required property with its JSON type ("null" added for
    nullable columns), its ``Column.doc`` as the description, ``maxLength``
    from ``TEXT_LIMITS``, the patterns of capture_ts, evidence_date and
    input_sha256, and enums for evidence_basis, label_kind and source_id.
    No other property is allowed.
    """
    enums = _enums()
    properties: dict[str, Any] = {}
    for column in EVIDENCE_COLUMNS:
        json_type = _JSON_TYPES[column.sql_type]
        spec: dict[str, Any] = {
            "type": [json_type, "null"] if column.nullable else json_type,
            "description": column.doc,
        }
        if column.name in TEXT_LIMITS:
            spec["maxLength"] = TEXT_LIMITS[column.name]
        if column.name == "label":
            spec["minLength"] = 1
        if column.name == "count":
            spec["minimum"] = 1
        if column.name in _PATTERNS:
            spec["pattern"] = _PATTERNS[column.name]
        if column.name in enums:
            spec["enum"] = list(enums[column.name])
        properties[column.name] = spec
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "pastsearch evidence row",
        "type": "object",
        "additionalProperties": False,
        "required": list(_NAMES),
        "properties": properties,
    }


# --------------------------------------------------------------------- validation


def _short(value: object) -> str:
    text = repr(value)
    return text if len(text) <= 80 else text[:77] + "..."


def _check_value(column: Column, value: object) -> None:
    """ValueError naming the column when ``value`` breaks its type or text rules."""
    name = column.name
    if column.sql_type == "VARCHAR":
        if not isinstance(value, str):
            raise ValueError(f"column {name!r} must be text, got {type(value).__name__}")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError(f"column {name!r} is not valid Unicode text") from None
        limit = TEXT_LIMITS.get(name)
        if limit is not None and len(value) > limit:
            raise ValueError(f"column {name!r} is longer than {limit} characters")
    elif column.sql_type == "INTEGER":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"column {name!r} must be a whole number, got {type(value).__name__}")
        if not _INT32_MIN <= value <= _INT32_MAX:
            raise ValueError(f"column {name!r} is outside the INTEGER range")
    elif not isinstance(value, bool):
        raise ValueError(f"column {name!r} must be true or false, got {type(value).__name__}")


def _check_url(url: str) -> None:
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("column 'url' must start with http:// or https://")
    try:
        parts = urlsplit(url)
        username, password = parts.username, parts.password
    except ValueError:
        raise ValueError("column 'url' is not a readable URL") from None
    if username is not None or password is not None:
        raise ValueError("column 'url' carries user info before the host")


def validate_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """A checked copy of one evidence row: a new dict with exactly the twenty keys, in order.

    Raises ValueError naming the column when a key is missing or extra; a
    value has the wrong type (count and evidence_year are ints and not bools,
    resolved is a bool); a non-null column holds None; a text is longer than
    ``TEXT_LIMITS`` or the label is empty; url does not start with http:// or
    https:// or carries user info; urlkey_guess is not ``surt.urlkey_guess(url)``;
    canonicaliser is not ``surt.CANONICALISER_VERSION``; evidence_date is not
    a real YYYY-MM-DD day or evidence_year is not its year; evidence_basis,
    label_kind or source_id is not one of ``models.EVIDENCE_BASES``,
    ``LABEL_KINDS`` or ``models.SOURCES``; count is below 1; input_sha256 is
    not 64 lower-case hex digits; capture_ts is set and is not 14 digits; or
    resolved disagrees with whether urlkey, capture_ts and digest are all set.
    The message never repeats a row value.
    """
    if not isinstance(row, Mapping):
        raise ValueError(f"an evidence row must be a mapping, got {type(row).__name__}")
    for name in _NAMES:
        if name not in row:
            raise ValueError(f"evidence row is missing column {name!r}")
    extra = sorted(_short(key) for key in row if key not in _NAME_SET)
    if extra:
        raise ValueError(f"evidence row has unknown column {extra[0]}")

    out: dict[str, Any] = {}
    for column in EVIDENCE_COLUMNS:
        value = row[column.name]
        if value is None:
            if not column.nullable:
                raise ValueError(f"column {column.name!r} must not be null")
        else:
            _check_value(column, value)
        out[column.name] = value

    url: str = out["url"]
    _check_url(url)
    try:
        guess = surt.urlkey_guess(url)
    except ValueError:
        raise ValueError("column 'url' has no usable host for a urlkey") from None
    if out["urlkey_guess"] != guess:
        raise ValueError("column 'urlkey_guess' differs from surt.urlkey_guess(url)")
    if out["canonicaliser"] != surt.CANONICALISER_VERSION:
        raise ValueError(f"column 'canonicaliser' must be {surt.CANONICALISER_VERSION!r}")

    day: str = out["evidence_date"]
    if not _DAY_RE.fullmatch(day):
        raise ValueError("column 'evidence_date' must be YYYY-MM-DD")
    try:
        date.fromisoformat(day)
    except ValueError:
        raise ValueError("column 'evidence_date' is not a real day") from None
    if out["evidence_year"] != int(day[:4]):
        raise ValueError("column 'evidence_year' differs from the year of evidence_date")

    for name, allowed in _enums().items():
        if out[name] not in allowed:
            raise ValueError(f"column {name!r} must be one of {', '.join(allowed)}")
    if not out["label"]:
        raise ValueError("column 'label' must not be empty")
    if out["count"] < 1:
        raise ValueError("column 'count' must be at least 1")
    if not _SHA256_RE.fullmatch(out["input_sha256"]):
        raise ValueError("column 'input_sha256' must be 64 lower-case hex digits")
    capture_ts = out["capture_ts"]
    if capture_ts is not None and not _TS14_RE.fullmatch(capture_ts):
        raise ValueError("column 'capture_ts' must be 14 digits")
    complete = all(out[name] is not None for name in ("urlkey", "capture_ts", "digest"))
    if out["resolved"] != complete:
        raise ValueError(
            "column 'resolved' disagrees with whether urlkey, capture_ts and digest are set"
        )
    return out


# --------------------------------------------------------------------- paths


def _local_dir(path: str | os.PathLike[str], what: str = "data_root") -> Path:
    if not isinstance(path, (str, os.PathLike)):
        raise ValueError(f"{what} must be a str or a path, got {type(path).__name__}")
    text = os.fspath(path)
    if not isinstance(text, str) or not text:
        raise ValueError(f"{what} must be a non-empty text path")
    if "://" in text:
        raise ValueError(f"remote inputs are refused: {text[:80]}")
    return Path(text)


def _check_source_id(source_id: object) -> str:
    if not isinstance(source_id, str) or source_id not in models.SOURCES:
        raise ValueError(f"source_id must be one of {', '.join(models.SOURCES)}")
    return source_id


def _check_sha(input_sha256: object) -> str:
    if not isinstance(input_sha256, str) or not _SHA256_RE.fullmatch(input_sha256):
        raise ValueError("input_sha256 must be 64 lower-case hex digits")
    return input_sha256


def _check_year(year: object) -> int:
    if isinstance(year, bool) or not isinstance(year, int) or not 1 <= year <= 9999:
        raise ValueError("year must be a whole number from 1 to 9999")
    return year


def evidence_path(
    data_root: str | os.PathLike[str], source_id: str, year: int, input_sha256: str, part: int
) -> Path:
    """The path of one evidence part file.

    ``<data_root>/evidence/<source_id>/<year>/<input_sha256[:16]>-<part:05d>.parquet``,
    with the year written as four digits. A source_id not in
    ``models.SOURCES``, a year outside 1..9999, a bad input_sha256, a part
    outside 0..99999 or a remote data_root raises ValueError.
    """
    root = _local_dir(data_root)
    _check_source_id(source_id)
    _check_year(year)
    _check_sha(input_sha256)
    if isinstance(part, bool) or not isinstance(part, int) or not 0 <= part <= _MAX_PART:
        raise ValueError(f"part must be a whole number from 0 to {_MAX_PART}")
    return root / "evidence" / source_id / f"{year:04d}" / f"{input_sha256[:16]}-{part:05d}.parquet"


def _texts(values: Iterable[str], what: str) -> frozenset[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise ValueError(f"{what} must be an iterable of text, not a single string")
    found = list(values)
    if not all(isinstance(value, str) for value in found):
        raise ValueError(f"{what} must hold text only")
    return frozenset(found)


def _years(values: Iterable[int]) -> frozenset[int]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise ValueError("years must be an iterable of whole numbers")
    found = list(values)
    if any(isinstance(value, bool) or not isinstance(value, int) for value in found):
        raise ValueError("years must hold whole numbers only")
    return frozenset(found)


def evidence_files(
    data_root: str | os.PathLike[str],
    source_ids: Iterable[str] | None = None,
    years: Iterable[int] | None = None,
) -> list[Path]:
    """The evidence part files that exist under ``data_root``, sorted by their POSIX path.

    Only ``evidence/<source>/<yyyy>/<sha16>-<nnnnn>.parquet`` files count:
    staging folders, temporary files and anything else are ignored.
    ``source_ids`` and ``years``, when given, keep only those sources and
    evidence years. A missing evidence folder gives an empty list. A bare
    string as ``source_ids``, a non-integer year or a remote data_root raises
    ValueError.
    """
    root = _local_dir(data_root) / "evidence"
    wanted_sources = None if source_ids is None else _texts(source_ids, "source_ids")
    wanted_years = None if years is None else _years(years)
    if not root.is_dir():
        return []
    found: list[Path] = []
    for source_dir in root.iterdir():
        if not source_dir.is_dir() or not _SOURCE_DIR_RE.fullmatch(source_dir.name):
            continue
        if wanted_sources is not None and source_dir.name not in wanted_sources:
            continue
        for year_dir in source_dir.iterdir():
            if not year_dir.is_dir() or not _YEAR_DIR_RE.fullmatch(year_dir.name):
                continue
            if wanted_years is not None and int(year_dir.name) not in wanted_years:
                continue
            found.extend(
                path
                for path in year_dir.iterdir()
                if _PART_RE.fullmatch(path.name) and path.is_file()
            )
    return sorted(found, key=lambda path: path.as_posix())


# --------------------------------------------------------------------- writing


def _sql_path(path: Path) -> str:
    return "'" + path.as_posix().replace("'", "''") + "'"


def _kv_literal(metadata: Mapping[str, str]) -> str:
    parts = []
    for key, value in metadata.items():
        if not _KV_KEY_RE.fullmatch(key):
            raise ValueError(f"metadata key {key!r} is not a plain name")
        parts.append(f"{key}: '" + str(value).replace("'", "''") + "'")
    return "{" + ", ".join(parts) + "}"


def _write_parquet(
    rows: Iterable[Mapping[str, Any]],
    target: Path,
    metadata: Mapping[str, str],
    order_by: str = "ALL",
) -> None:
    """Write evidence rows to ``target`` through JSONL and DuckDB, then move it into place."""
    pid = os.getpid()
    tmp_json = target.with_name(f"{target.name}.tmp-{pid}.jsonl")
    tmp_parquet = target.with_name(f"{target.name}.tmp-{pid}")
    try:
        with open(tmp_json, "w", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                handle.write(
                    json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    + "\n"
                )
        columns = ", ".join(_NAMES)
        con = duckdb.connect(":memory:")
        try:
            con.execute("SET threads=1")
            con.execute(
                f"COPY (SELECT {columns} FROM read_json({_sql_path(tmp_json)}, "
                f"format='newline_delimited', columns={duckdb_columns()}, "
                f"hive_partitioning = false) "
                f"ORDER BY {order_by}) TO {_sql_path(tmp_parquet)} "
                f"(FORMAT parquet, COMPRESSION zstd, KV_METADATA {_kv_literal(metadata)})"
            )
        finally:
            con.close()
        os.replace(tmp_parquet, target)
    finally:
        tmp_json.unlink(missing_ok=True)
        tmp_parquet.unlink(missing_ok=True)


def _input_parts(base: Path, sha16: str) -> list[Path]:
    """The existing part files of one input under ``<data_root>/evidence/<source_id>``."""
    if not base.is_dir():
        return []
    found = []
    for year_dir in base.iterdir():
        if year_dir.is_dir() and _YEAR_DIR_RE.fullmatch(year_dir.name):
            for path in year_dir.glob(f"{sha16}-*.parquet"):
                if _PART_RE.fullmatch(path.name) and path.is_file():
                    found.append(path)
    return sorted(found, key=lambda path: path.as_posix())


def _remove_empty_year_dirs(base: Path) -> None:
    if not base.is_dir():
        return
    for year_dir in base.iterdir():
        if year_dir.is_dir() and _YEAR_DIR_RE.fullmatch(year_dir.name):
            try:
                year_dir.rmdir()
            except OSError:
                pass  # not empty


class _Staging:
    """Rows buffered for one input, flushed as numbered parts per year into a staging folder."""

    def __init__(self, folder: Path, sha16: str, metadata: Mapping[str, str]) -> None:
        self.folder = folder
        self.sha16 = sha16
        self.metadata = metadata
        self.next_part: dict[int, int] = {}
        self.by_year: dict[int, int] = {}

    def flush(self, buffer: list[dict[str, Any]]) -> None:
        groups: dict[int, list[dict[str, Any]]] = {}
        for row in buffer:
            groups.setdefault(row["evidence_year"], []).append(row)
        for year in sorted(groups):
            part = self.next_part.get(year, 0)
            if part > _MAX_PART:
                raise ValueError(f"more than {_MAX_PART + 1} parts for one year; raise flush_rows")
            self.next_part[year] = part + 1
            target = self.folder / f"{year:04d}" / f"{self.sha16}-{part:05d}.parquet"
            target.parent.mkdir(parents=True, exist_ok=True)
            _write_parquet(groups[year], target, self.metadata)
            self.by_year[year] = self.by_year.get(year, 0) + len(groups[year])


def _commit(base: Path, staging: Path, sha16: str) -> tuple[list[Path], int]:
    """Swap the input's old part files for the staged ones; on failure put the old ones back."""
    trash = base / f".replaced-{sha16}"
    if trash.exists():
        shutil.rmtree(trash)
    old = _input_parts(base, sha16)
    staged = sorted(staging.glob("*/*.parquet"), key=lambda path: path.as_posix())
    moved_out: list[tuple[Path, Path]] = []
    placed: list[Path] = []
    try:
        for path in old:
            aside = trash / path.parent.name / path.name
            aside.parent.mkdir(parents=True, exist_ok=True)
            os.replace(path, aside)
            moved_out.append((path, aside))
        for path in staged:
            target = base / path.parent.name / path.name
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(path, target)
            placed.append(target)
    except BaseException:
        for target in placed:
            target.unlink(missing_ok=True)
        for original, aside in moved_out:
            original.parent.mkdir(parents=True, exist_ok=True)
            os.replace(aside, original)
        shutil.rmtree(trash, ignore_errors=True)
        raise
    shutil.rmtree(trash, ignore_errors=True)
    return placed, len(old)


def write_evidence(
    rows: Iterable[Mapping[str, Any]],
    data_root: str | os.PathLike[str],
    *,
    source_id: str,
    input_sha256: str,
    flush_rows: int = 200_000,
) -> WriteReport:
    """Write the evidence rows of one input, replacing every earlier file of that input.

    Every row is checked with ``validate_row``, and its source_id and
    input_sha256 must equal the arguments. Rows are buffered; at every
    ``flush_rows`` rows and at the end the buffer is split by evidence year
    and each year becomes that year's next part file, sorted by every column,
    with the evidence metadata. Files are staged in
    ``<data_root>/evidence/<source_id>/.staging-<sha16>/`` (an old staging
    folder is removed first). On success every earlier part file of the input
    is deleted (counted in ``removed``) and the staged files take their place;
    zero rows write nothing and still remove the old files. On any exception
    the staging folder is removed, the earlier files are left as they were,
    and the exception is raised again.

    A source_id not in ``models.SOURCES``, a bad input_sha256, a flush_rows
    below 1, a remote data_root or a bad row raises ValueError (the message
    names the row's position and column, never its values).
    """
    root = _local_dir(data_root)
    _check_source_id(source_id)
    _check_sha(input_sha256)
    if isinstance(flush_rows, bool) or not isinstance(flush_rows, int) or flush_rows < 1:
        raise ValueError("flush_rows must be a whole number of at least 1")
    if isinstance(rows, (str, bytes, Mapping)) or not isinstance(rows, Iterable):
        raise ValueError("rows must be an iterable of rows, not a single row or a string")

    sha16 = input_sha256[:16]
    base = root / "evidence" / source_id
    staging_dir = base / f".staging-{sha16}"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True)
    metadata = {
        EVIDENCE_KV_KEY: str(EVIDENCE_SCHEMA_VERSION),
        "source_id": source_id,
        "input_sha256": input_sha256,
    }
    staging = _Staging(staging_dir, sha16, metadata)
    try:
        buffer: list[dict[str, Any]] = []
        for index, row in enumerate(rows):
            try:
                clean = validate_row(row)
            except ValueError as exc:
                raise ValueError(f"row {index}: {exc}") from None
            if clean["source_id"] != source_id:
                raise ValueError(f"row {index}: source_id differs from the source_id argument")
            if clean["input_sha256"] != input_sha256:
                raise ValueError(
                    f"row {index}: input_sha256 differs from the input_sha256 argument"
                )
            buffer.append(clean)
            if len(buffer) >= flush_rows:
                staging.flush(buffer)
                buffer = []
        if buffer:
            staging.flush(buffer)
        placed, removed = _commit(base, staging_dir, sha16)
    except BaseException:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    shutil.rmtree(staging_dir, ignore_errors=True)
    _remove_empty_year_dirs(base)
    files = tuple(sorted(path.relative_to(root).as_posix() for path in placed))
    by_year = {year: staging.by_year[year] for year in sorted(staging.by_year)}
    return WriteReport(
        rows_written=sum(by_year.values()),
        files=files,
        rows_by_year=by_year,
        removed=removed,
    )
