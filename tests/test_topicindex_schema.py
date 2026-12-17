"""Tests for pastsearch.topicindex.schema: the evidence row, its checks and its Parquet files."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

import pytest

from pastsearch import models, surt
from pastsearch.topicindex import schema
from tests.topicindex_helpers import (
    SHA_DMOZ,
    SHA_WIKI,
    make_row,
    parquet_kv,
    read_parquet,
    sort_rows,
    wiki_row,
)

# --------------------------------------------------------------------- validate_row


def test_validate_row_accepts_a_good_row_and_returns_a_new_ordered_dict() -> None:
    row = make_row()
    shuffled = dict(reversed(list(row.items())))
    clean = schema.validate_row(shuffled)
    assert clean == row
    assert list(clean) == list(schema.column_names())
    assert clean is not shuffled


def test_validate_row_accepts_a_resolved_row_and_a_wikipedia_row() -> None:
    resolved = make_row(
        urlkey="com,example)/a", capture_ts="20150401000000", digest="ABCDEFGH", resolved=True
    )
    assert schema.validate_row(resolved)["resolved"] is True
    assert schema.validate_row(wiki_row())["title"] is None


def _resolved(**extra: Any) -> dict[str, Any]:
    base = {
        "urlkey": "com,example)/a",
        "capture_ts": "20150401000000",
        "digest": "ABCDEFGH",
        "resolved": True,
    }
    base.update(extra)
    return base


FAULTS: list[tuple[str, dict[str, Any], str]] = [
    ("count is a bool", {"count": True}, "count"),
    ("count is text", {"count": "1"}, "count"),
    ("count below 1", {"count": 0}, "count"),
    ("year is text", {"evidence_year": "2015"}, "evidence_year"),
    ("resolved is an int", {"resolved": 0}, "resolved"),
    ("url is a number", {"url": 5}, "url"),
    ("label is null", {"label": None}, "label"),
    ("licence is null", {"licence": None}, "licence"),
    ("evidence_date is null", {"evidence_date": None}, "evidence_date"),
    ("label is empty", {"label": ""}, "label"),
    ("label too long", {"label": "L" * 1025}, "label"),
    ("title too long", {"title": "T" * 257}, "title"),
    ("description too long", {"description": "D" * 201}, "description"),
    ("url not http", {"url": "ftp://example.com/a"}, "url"),
    ("url is a mailto", {"url": "mailto:someone@example.com"}, "url"),
    ("url with user and password", {"url": "http://user:pw@example.com/a"}, "url"),
    ("url with a user only", {"url": "https://someone@example.com/a"}, "url"),
    ("url not readable", {"url": "http://[::1/a"}, "url"),
    ("urlkey_guess differs", {"urlkey_guess": "com,example)/b"}, "urlkey_guess"),
    ("canonicaliser differs", {"canonicaliser": "other/1"}, "canonicaliser"),
    ("evidence_date with slashes", {"evidence_date": "2015/03/27"}, "evidence_date"),
    ("evidence_date not a day", {"evidence_date": "2015-02-30"}, "evidence_date"),
    ("evidence_year differs", {"evidence_year": 2014}, "evidence_year"),
    ("basis unknown", {"evidence_basis": "url_date"}, "evidence_basis"),
    ("label_kind unknown", {"label_kind": "category"}, "label_kind"),
    ("source_id unknown", {"source_id": "geocities"}, "source_id"),
    ("sha upper case", {"input_sha256": SHA_DMOZ.upper()}, "input_sha256"),
    ("sha too short", {"input_sha256": SHA_DMOZ[:63]}, "input_sha256"),
    ("capture_ts short", _resolved(capture_ts="200905"), "capture_ts"),
    ("capture_ts a dash", _resolved(capture_ts="-"), "capture_ts"),
    ("resolved without facts", {"resolved": True}, "resolved"),
    ("facts without resolved", _resolved(resolved=False), "resolved"),
    ("resolved with two facts", _resolved(digest=None), "resolved"),
]


@pytest.mark.parametrize(
    ("overrides", "column"), [(f[1], f[2]) for f in FAULTS], ids=[f[0] for f in FAULTS]
)
def test_validate_row_rejects_each_fault_and_names_the_column(
    overrides: dict[str, Any], column: str
) -> None:
    row = make_row()
    row.update(overrides)
    if isinstance(overrides.get("url"), str):
        # Keep the guess in step with the URL where one exists, so only the URL rule fails.
        with contextlib.suppress(ValueError):
            row["urlkey_guess"] = surt.urlkey_guess(overrides["url"])
    with pytest.raises(ValueError, match=f"'{column}'"):
        schema.validate_row(row)


def test_validate_row_rejects_a_missing_or_an_extra_key() -> None:
    row = make_row()
    del row["source_item"]
    with pytest.raises(ValueError, match="source_item"):
        schema.validate_row(row)
    row = make_row(desc="An old spelling")
    with pytest.raises(ValueError, match="desc"):
        schema.validate_row(row)
    with pytest.raises(ValueError):
        schema.validate_row([("url", "http://example.com/")])  # type: ignore[arg-type]


def test_validate_row_never_repeats_a_credential_from_the_url() -> None:
    url = "http://someone:hunter2secret@example.com/a"
    row = make_row(url=url, urlkey_guess=surt.urlkey_guess(url))
    with pytest.raises(ValueError) as caught:
        schema.validate_row(row)
    assert "hunter2secret" not in str(caught.value)
    assert "someone" not in str(caught.value)


# --------------------------------------------------------------------- json_schema


def test_json_schema_agrees_with_the_columns() -> None:
    doc = schema.json_schema()
    assert doc["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert doc["title"] == "pastsearch evidence row"
    assert doc["type"] == "object"
    assert doc["additionalProperties"] is False
    assert doc["required"] == list(schema.column_names())
    assert list(doc["properties"]) == [column.name for column in schema.EVIDENCE_COLUMNS]
    json_types = {"VARCHAR": "string", "INTEGER": "integer", "BOOLEAN": "boolean"}
    for column in schema.EVIDENCE_COLUMNS:
        spec = doc["properties"][column.name]
        expected = json_types[column.sql_type]
        assert spec["type"] == ([expected, "null"] if column.nullable else expected), column.name
        assert spec["description"] == column.doc
        if column.name in schema.TEXT_LIMITS:
            assert spec["maxLength"] == schema.TEXT_LIMITS[column.name]
        else:
            assert "maxLength" not in spec
    props = doc["properties"]
    assert props["capture_ts"]["pattern"] == "^[0-9]{14}$"
    assert props["evidence_date"]["pattern"] == "^[0-9]{4}-[0-9]{2}-[0-9]{2}$"
    assert props["input_sha256"]["pattern"] == "^[0-9a-f]{64}$"
    assert props["evidence_basis"]["enum"] == list(models.EVIDENCE_BASES)
    assert props["label_kind"]["enum"] == list(schema.LABEL_KINDS)
    assert props["source_id"]["enum"] == list(models.SOURCES)
    # A new dict each time: changing one copy leaves the next alone.
    doc["required"].clear()
    assert schema.json_schema()["required"] == list(schema.column_names())


def test_the_column_table_matches_the_contract() -> None:
    assert len(schema.EVIDENCE_COLUMNS) == 20
    assert schema.column_names()[:3] == ("url", "urlkey_guess", "urlkey")
    assert schema.column_names()[-1] == "extractor_version"
    nullable = {column.name for column in schema.EVIDENCE_COLUMNS if column.nullable}
    assert nullable == {"urlkey", "capture_ts", "digest", "title", "description", "source_item"}
    assert schema.duckdb_columns().startswith("{'url': 'VARCHAR', 'urlkey_guess': 'VARCHAR'")
    assert "'resolved': 'BOOLEAN'" in schema.duckdb_columns()
    assert "'count': 'INTEGER'" in schema.duckdb_columns()


# --------------------------------------------------------------------- writing


def _rows_2009_2015() -> list[dict[str, Any]]:
    return [
        make_row(url="http://example.com/b", label="Top/Arts/Music/Jazz", source_item="dmoz:11"),
        make_row(url="http://example.com/a"),
        make_row(url="http://example.com/a", count=2),
        make_row(url="http://example.net/old", evidence_date="2009-07-01", title=None),
        make_row(url="https://example.org/x", evidence_date="2009-01-31", description=None),
    ]


def _all_rows(data_root: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in schema.evidence_files(data_root):
        rows.extend(read_parquet(path))
    return rows


def test_write_evidence_round_trips(tmp_path: Path) -> None:
    rows = _rows_2009_2015()
    report = schema.write_evidence(rows, tmp_path, source_id="dmoz", input_sha256=SHA_DMOZ)
    assert report.rows_written == 5
    assert report.rows_by_year == {2009: 2, 2015: 3}
    assert report.removed == 0
    assert sort_rows(_all_rows(tmp_path)) == sort_rows(rows)
    for path in schema.evidence_files(tmp_path):
        assert list(read_parquet(path)[0]) == list(schema.column_names())


def test_files_are_split_by_year_with_the_metadata_and_no_key_value_folders(tmp_path: Path) -> None:
    report = schema.write_evidence(
        _rows_2009_2015(), tmp_path, source_id="dmoz", input_sha256=SHA_DMOZ
    )
    sha16 = SHA_DMOZ[:16]
    assert report.files == (
        f"evidence/dmoz/2009/{sha16}-00000.parquet",
        f"evidence/dmoz/2015/{sha16}-00000.parquet",
    )
    for rel in report.files:
        path = tmp_path / rel
        assert path.is_file()
        assert "=" not in rel
        assert parquet_kv(path) == {
            "pastsearch_evidence_schema": "1",
            "source_id": "dmoz",
            "input_sha256": SHA_DMOZ,
        }
        years = {row["evidence_year"] for row in read_parquet(path)}
        assert years == {int(path.parent.name)}
    for folder in (tmp_path / "evidence").rglob("*"):
        assert "=" not in folder.name
    # Each file is sorted by every column in schema order (url first, then count, ...).
    rows = read_parquet(tmp_path / report.files[1])
    assert [(row["url"], row["count"]) for row in rows] == [
        ("http://example.com/a", 1),
        ("http://example.com/a", 2),
        ("http://example.com/b", 1),
    ]


def test_the_same_rows_give_byte_identical_files(tmp_path: Path) -> None:
    first = schema.write_evidence(
        _rows_2009_2015(), tmp_path / "one", source_id="dmoz", input_sha256=SHA_DMOZ
    )
    second = schema.write_evidence(
        list(reversed(_rows_2009_2015())), tmp_path / "two", source_id="dmoz", input_sha256=SHA_DMOZ
    )
    assert first.files == second.files
    for rel in first.files:
        assert (tmp_path / "one" / rel).read_bytes() == (tmp_path / "two" / rel).read_bytes()
    before = {rel: (tmp_path / "one" / rel).read_bytes() for rel in first.files}
    again = schema.write_evidence(
        _rows_2009_2015(), tmp_path / "one", source_id="dmoz", input_sha256=SHA_DMOZ
    )
    assert again.removed == 2
    assert {rel: (tmp_path / "one" / rel).read_bytes() for rel in again.files} == before


def test_a_rerun_replaces_the_old_parts_even_with_fewer_parts(tmp_path: Path) -> None:
    rows = [make_row(url=f"http://example.com/p{n}") for n in range(5)]
    first = schema.write_evidence(
        rows, tmp_path, source_id="dmoz", input_sha256=SHA_DMOZ, flush_rows=2
    )
    assert len(first.files) == 3
    assert [Path(rel).name[-13:] for rel in first.files] == [
        "00000.parquet",
        "00001.parquet",
        "00002.parquet",
    ]
    second = schema.write_evidence(
        rows[:1], tmp_path, source_id="dmoz", input_sha256=SHA_DMOZ, flush_rows=2
    )
    assert second.removed == 3
    assert len(second.files) == 1
    assert [p.relative_to(tmp_path).as_posix() for p in schema.evidence_files(tmp_path)] == list(
        second.files
    )
    assert _all_rows(tmp_path) == [rows[0]]


def test_a_rerun_leaves_other_inputs_alone_and_zero_rows_remove_the_old_files(
    tmp_path: Path,
) -> None:
    schema.write_evidence([make_row()], tmp_path, source_id="dmoz", input_sha256=SHA_DMOZ)
    other = make_row(input_sha256=SHA_WIKI)
    kept = schema.write_evidence([other], tmp_path, source_id="dmoz", input_sha256=SHA_WIKI)
    empty = schema.write_evidence([], tmp_path, source_id="dmoz", input_sha256=SHA_DMOZ)
    assert empty.rows_written == 0
    assert empty.files == ()
    assert empty.removed == 1
    assert [p.relative_to(tmp_path).as_posix() for p in schema.evidence_files(tmp_path)] == list(
        kept.files
    )


def test_a_failure_after_the_first_flush_leaves_the_earlier_files_as_they_were(
    tmp_path: Path,
) -> None:
    flush_rows = 2
    good = [make_row(url=f"http://example.com/old{n}") for n in range(3)]
    old = schema.write_evidence(
        good, tmp_path, source_id="dmoz", input_sha256=SHA_DMOZ, flush_rows=flush_rows
    )
    before = {rel: (tmp_path / rel).read_bytes() for rel in old.files}

    new = [make_row(url=f"http://example.com/new{n}") for n in range(flush_rows)]
    new.append(make_row(count=0))  # position flush_rows + 1
    new.append(make_row(url="http://example.com/never"))
    seen: list[int] = []

    def rows() -> Any:
        for index, row in enumerate(new):
            seen.append(index)
            yield row

    with pytest.raises(ValueError, match=r"row 2: column 'count'"):
        schema.write_evidence(
            rows(), tmp_path, source_id="dmoz", input_sha256=SHA_DMOZ, flush_rows=flush_rows
        )
    assert seen == [0, 1, 2]
    after = {
        p.relative_to(tmp_path).as_posix(): p.read_bytes() for p in schema.evidence_files(tmp_path)
    }
    assert after == before
    assert not list((tmp_path / "evidence" / "dmoz").glob(".staging-*"))
    assert not list((tmp_path / "evidence" / "dmoz").glob(".replaced-*"))


def test_write_evidence_refuses_bad_arguments_and_foreign_rows(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="source_id"):
        schema.write_evidence([], tmp_path, source_id="geocities", input_sha256=SHA_DMOZ)
    with pytest.raises(ValueError, match="input_sha256"):
        schema.write_evidence([], tmp_path, source_id="dmoz", input_sha256="abc")
    with pytest.raises(ValueError, match="flush_rows"):
        schema.write_evidence([], tmp_path, source_id="dmoz", input_sha256=SHA_DMOZ, flush_rows=0)
    with pytest.raises(ValueError, match="remote inputs are refused"):
        schema.write_evidence(
            [], "https://example.com/data", source_id="dmoz", input_sha256=SHA_DMOZ
        )
    with pytest.raises(ValueError, match="source_id differs"):
        schema.write_evidence(
            [wiki_row(input_sha256=SHA_DMOZ)], tmp_path, source_id="dmoz", input_sha256=SHA_DMOZ
        )
    with pytest.raises(ValueError, match="input_sha256 differs"):
        schema.write_evidence([make_row()], tmp_path, source_id="dmoz", input_sha256=SHA_WIKI)
    with pytest.raises(ValueError, match="single row"):
        schema.write_evidence(make_row(), tmp_path, source_id="dmoz", input_sha256=SHA_DMOZ)  # type: ignore[arg-type]
    assert schema.evidence_files(tmp_path) == []


# --------------------------------------------------------------------- paths


def test_evidence_path_and_evidence_files(tmp_path: Path) -> None:
    path = schema.evidence_path(tmp_path, "dmoz", 2015, SHA_DMOZ, 7)
    assert path == tmp_path / "evidence" / "dmoz" / "2015" / f"{SHA_DMOZ[:16]}-00007.parquet"
    with pytest.raises(ValueError):
        schema.evidence_path(tmp_path, "dmoz", 2015, SHA_DMOZ, 100_000)
    with pytest.raises(ValueError):
        schema.evidence_path(tmp_path, "nowhere", 2015, SHA_DMOZ, 0)

    schema.write_evidence(_rows_2009_2015(), tmp_path, source_id="dmoz", input_sha256=SHA_DMOZ)
    schema.write_evidence([wiki_row()], tmp_path, source_id="wikipedia", input_sha256=SHA_WIKI)
    stray = tmp_path / "evidence" / "dmoz" / f".staging-{SHA_DMOZ[:16]}" / "2015"
    stray.mkdir(parents=True)
    (stray / f"{SHA_DMOZ[:16]}-00000.parquet").write_bytes(b"not a part")
    (tmp_path / "evidence" / "dmoz" / "2015" / "notes.txt").write_text("x", encoding="utf-8")

    found = [p.relative_to(tmp_path).as_posix() for p in schema.evidence_files(tmp_path)]
    assert found == [
        f"evidence/dmoz/2009/{SHA_DMOZ[:16]}-00000.parquet",
        f"evidence/dmoz/2015/{SHA_DMOZ[:16]}-00000.parquet",
        f"evidence/wikipedia/2009/{SHA_WIKI[:16]}-00000.parquet",
    ]
    assert len(schema.evidence_files(tmp_path, source_ids=["wikipedia"])) == 1
    assert len(schema.evidence_files(tmp_path, years=[2015])) == 1
    assert schema.evidence_files(tmp_path / "missing") == []
    with pytest.raises(ValueError):
        schema.evidence_files(tmp_path, source_ids="dmoz")
