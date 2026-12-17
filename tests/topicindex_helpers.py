"""Helpers for the topic-index tests: evidence rows, hand-written Parquet files and their readers.

Every URL is on example.com, example.org or example.net, and every file is
built in the test's own tmp_path. Hand-written files go straight through
DuckDB in the way the contract fixes (JSON Lines, then COPY), so tests can
make files that ``schema.write_evidence`` would refuse.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import duckdb

from pastsearch import licences, surt
from pastsearch.topicindex import schema

SHA_DMOZ = hashlib.sha256(b"dmoz content.rdf.u8 test input").hexdigest()
SHA_WIKI = hashlib.sha256(b"wikipedia citations test input").hexdigest()
SHA_HN = hashlib.sha256(b"hn posts test input").hexdigest()
SHA_HAND = hashlib.sha256(b"hand-written test input").hexdigest()
SHA_CC0 = hashlib.sha256(b"dmoz with another licence").hexdigest()
SHA_OTHER = hashlib.sha256(b"another dmoz test input").hexdigest()

_NOT_ALNUM = re.compile(r"[^a-z0-9]")


def make_row(**overrides: Any) -> dict[str, Any]:
    """A valid DMOZ evidence row, with ``overrides`` applied.

    The urlkey guess follows a new url, and the year follows a new
    evidence_date, unless the overrides set them too.
    """
    url = overrides.get("url", "http://example.com/a")
    day = overrides.get("evidence_date", "2015-03-27")
    row: dict[str, Any] = {
        "url": url,
        "urlkey_guess": surt.urlkey_guess(url),
        "urlkey": None,
        "capture_ts": None,
        "digest": None,
        "resolved": False,
        "canonicaliser": surt.CANONICALISER_VERSION,
        "evidence_date": day,
        "evidence_year": int(day[:4]),
        "evidence_basis": "listing",
        "label": "Top/Arts/Music",
        "label_kind": "dir",
        "count": 1,
        "title": "Example music",
        "description": "A site about music.",
        "source_id": "dmoz",
        "source_item": "dmoz:10",
        "licence": "CC-BY-3.0",
        "input_sha256": SHA_DMOZ,
        "extractor_version": "dmoz-test/1",
    }
    row.update(overrides)
    return row


def wiki_row(**overrides: Any) -> dict[str, Any]:
    """A valid Wikipedia citation row, with ``overrides`` applied."""
    base: dict[str, Any] = {
        "url": "https://example.org/history",
        "evidence_date": "2009-05-01",
        "evidence_basis": "citation",
        "label": "History of example",
        "label_kind": "wiki_cite",
        "title": None,
        "description": None,
        "source_id": "wikipedia",
        "source_item": "enwiki:12345",
        "licence": "CC-BY-SA-4.0",
        "input_sha256": SHA_WIKI,
        "extractor_version": "wikipedia-test/1",
    }
    base.update(overrides)
    return make_row(**base)


def sql_path(path: Path) -> str:
    """A path inlined into SQL as a quoted literal."""
    return "'" + path.as_posix().replace("'", "''") + "'"


def write_parquet_by_hand(
    rows: Iterable[Mapping[str, Any]],
    target: Path,
    columns: Mapping[str, str],
    metadata: Mapping[str, str],
    order_by: str = "ALL",
) -> Path:
    """Write ``rows`` to ``target`` through JSON Lines and DuckDB, with the given columns and metadata."""
    target.parent.mkdir(parents=True, exist_ok=True)
    jsonl = target.with_name(target.name + ".jsonl")
    with open(jsonl, "w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(dict(row), ensure_ascii=False, sort_keys=True) + "\n")
    column_map = "{" + ", ".join(f"'{name}': '{kind}'" for name, kind in columns.items()) + "}"
    kv = "{" + ", ".join(f"{key}: '{value}'" for key, value in metadata.items()) + "}"
    names = ", ".join(f'"{name}"' for name in columns)
    con = duckdb.connect(":memory:")
    try:
        con.execute("SET threads=1")
        con.execute(
            f"COPY (SELECT {names} FROM read_json({sql_path(jsonl)}, format='newline_delimited', "
            f"columns={column_map}) ORDER BY {order_by}) TO {sql_path(target)} "
            f"(FORMAT parquet, COMPRESSION zstd, KV_METADATA {kv})"
        )
    finally:
        con.close()
    jsonl.unlink()
    return target


def write_evidence_by_hand(
    data_root: Path,
    rows: list[Mapping[str, Any]],
    *,
    source_id: str,
    input_sha256: str,
    year: int,
    part: int = 0,
    schema_version: str = "1",
) -> Path:
    """An evidence file at its 4.1 path, order and metadata, without ``write_evidence``'s checks."""
    target = (
        data_root
        / "evidence"
        / source_id
        / f"{year:04d}"
        / f"{input_sha256[:16]}-{part:05d}.parquet"
    )
    columns = {column.name: column.sql_type for column in schema.EVIDENCE_COLUMNS}
    metadata = {
        "pastsearch_evidence_schema": schema_version,
        "source_id": source_id,
        "input_sha256": input_sha256,
    }
    return write_parquet_by_hand(rows, target, columns, metadata)


RESOLUTION_COLUMNS: dict[str, str] = {
    "url": "VARCHAR",
    "evidence_year": "INTEGER",
    "urlkey": "VARCHAR",
    "capture_ts": "VARCHAR",
    "digest": "VARCHAR",
    "first_ts": "VARCHAR",
}


def write_resolutions(
    path: Path,
    rows: list[Mapping[str, Any]],
    *,
    metadata: Mapping[str, str] | None = None,
    columns: Mapping[str, str] | None = None,
) -> Path:
    """A resolution file (4.2) holding ``rows``, ordered by url and evidence_year."""
    meta = (
        {
            "pastsearch_resolution_schema": "1",
            "resolution_source": "wayback",
            "key": "urlkey_guess",
        }
        if metadata is None
        else metadata
    )
    cols = RESOLUTION_COLUMNS if columns is None else columns
    order = "url, evidence_year" if "evidence_year" in cols else "url"
    return write_parquet_by_hand(rows, path, cols, meta, order_by=order)


def read_parquet(path: Path) -> list[dict[str, Any]]:
    """Every row of a Parquet file, as dicts in file order."""
    con = duckdb.connect(":memory:")
    try:
        cursor = con.execute(
            "SELECT * FROM read_parquet(?, hive_partitioning = false)", [[path.as_posix()]]
        )
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, values, strict=True)) for values in cursor.fetchall()]
    finally:
        con.close()


def parquet_columns(path: Path) -> list[str]:
    """The column names of a Parquet file, in order."""
    con = duckdb.connect(":memory:")
    try:
        rows = con.execute(
            "DESCRIBE SELECT * FROM read_parquet(?, hive_partitioning = false)", [[path.as_posix()]]
        ).fetchall()
        return [row[0] for row in rows]
    finally:
        con.close()


def parquet_kv(path: Path) -> dict[str, str]:
    """The key-value metadata of a Parquet file, decoded."""
    con = duckdb.connect(":memory:")
    try:
        rows = con.execute(
            "SELECT key, value FROM parquet_kv_metadata(?)", [path.as_posix()]
        ).fetchall()
        return {key.decode("utf-8"): value.decode("utf-8") for key, value in rows}
    finally:
        con.close()


def sort_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Rows sorted by their JSON text, for comparisons that ignore order."""
    return sorted(
        (dict(row) for row in rows), key=lambda row: json.dumps(row, sort_keys=True, default=str)
    )


def sources_with(**redistributable: str) -> dict[str, dict[str, Any]]:
    """The packaged licence manifest with some sources' ``redistributable`` changed."""
    table = licences.load_sources()
    for source_id, value in redistributable.items():
        table[source_id] = dict(table[source_id], redistributable=value)
    return table


def identifier_like(name: str) -> bool:
    """True when a field name normalises to a member of licences.IDENTIFIER_KEYS."""
    norms = {_NOT_ALNUM.sub("", key.lower()) for key in licences.IDENTIFIER_KEYS}
    return _NOT_ALNUM.sub("", name.lower()) in norms


def field_names(value: object) -> list[str]:
    """Every mapping key in ``value``, at any depth."""
    found: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            found.append(str(key))
            found.extend(field_names(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(field_names(item))
    return found
