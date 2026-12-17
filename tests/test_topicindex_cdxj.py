"""Tests for pastsearch.topicindex.cdxj: sorted CDXJ lines in gzip blocks, and lookups through the index."""

from __future__ import annotations

import gzip
import importlib.util
import math
from pathlib import Path
from typing import Any

import pytest

from pastsearch.topicindex import cdxj


def _row(urlkey: str, ts: str, **fields: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"urlkey": urlkey, "capture_ts": ts, "url": "http://example.com/"}
    row.update(fields)
    return row


def _data_lines(folder: Path, name: str = "topicindex") -> list[str]:
    raw = gzip.decompress((folder / f"{name}.cdxj.gz").read_bytes()).decode("utf-8")
    return raw.splitlines()


def _idx_lines(folder: Path, name: str = "topicindex") -> list[list[str]]:
    text = (folder / f"{name}.idx").read_text(encoding="utf-8")
    return [line.split("\t") for line in text.splitlines()]


# --------------------------------------------------------------------- lines


def test_cdxj_line_has_the_fixed_form() -> None:
    line = cdxj.cdxj_line("com,example)/a", "20090501120000", {"b": 2, "a": "caf\u00e9"})
    assert line == 'com,example)/a 20090501120000 {"a":"caf\\u00e9","b":2}'
    assert line.isascii()
    record = cdxj.parse_cdxj_line(line + "\n")
    assert record == cdxj.CdxjRecord("com,example)/a", "20090501120000", {"a": "caf\u00e9", "b": 2})


@pytest.mark.parametrize(
    "timestamp", ["-", "2009", "200905011200", "200905011200000", "2009050112000x", ""]
)
def test_cdxj_line_refuses_a_dash_and_short_or_long_timestamps(timestamp: str) -> None:
    with pytest.raises(ValueError, match="14 digits"):
        cdxj.cdxj_line("com,example)/a", timestamp, {})


@pytest.mark.parametrize(
    "urlkey", ["", "com,example)/a b", "com,example)/a\tb", "com,example)/\x01"]
)
def test_cdxj_line_refuses_a_bad_urlkey(urlkey: str) -> None:
    with pytest.raises(ValueError, match="urlkey"):
        cdxj.cdxj_line(urlkey, "20090501120000", {})


def test_cdxj_line_refuses_fields_json_cannot_write() -> None:
    with pytest.raises(ValueError, match="JSON"):
        cdxj.cdxj_line("com,example)/a", "20090501120000", {"x": {1, 2}})
    with pytest.raises(ValueError, match="JSON"):
        cdxj.cdxj_line("com,example)/a", "20090501120000", {"x": math.nan})
    with pytest.raises(ValueError, match="mapping"):
        cdxj.cdxj_line("com,example)/a", "20090501120000", [("x", 1)])  # type: ignore[arg-type]


def test_parse_cdxj_line_refuses_malformed_lines() -> None:
    for line in (
        "com,example)/a 20090501120000",
        "com,example)/a - {}",
        "k 20090501120000 [1]",
        "k 20090501120000 {x",
    ):
        with pytest.raises(ValueError):
            cdxj.parse_cdxj_line(line)


# --------------------------------------------------------------------- writing


def test_rows_written_then_iterated_come_back_as_the_sorted_input(tmp_path: Path) -> None:
    rows = [
        _row("org,example)/z", "20100101000000", label="Z", count=2),
        _row("com,example)/a", "20090501120000", label="A", first_ts="20080101000000"),
        _row("com,example)/a", "20080101000000", label="A", digest=None),
        _row("net,example)/m", "20120101000000", label="M"),
    ]
    report = cdxj.write_cdxj(rows, tmp_path, lines_per_block=2)
    assert report == cdxj.CdxjWriteReport(
        lines=4, blocks=2, files=("topicindex.cdxj.gz", "topicindex.idx", "topicindex.loc")
    )
    expected = sorted(
        cdxj.cdxj_line(
            row["urlkey"],
            row["capture_ts"],
            {k: v for k, v in row.items() if k not in ("urlkey", "capture_ts") and v is not None},
        )
        for row in rows
    )
    records = list(cdxj.CdxjIndex(tmp_path))
    assert [cdxj.cdxj_line(r.urlkey, r.timestamp, r.fields) for r in records] == expected
    assert [(r.urlkey, r.timestamp) for r in records] == [
        ("com,example)/a", "20080101000000"),
        ("com,example)/a", "20090501120000"),
        ("net,example)/m", "20120101000000"),
        ("org,example)/z", "20100101000000"),
    ]
    # None values never become fields, and the key columns are not repeated as fields.
    assert "digest" not in records[0].fields
    assert "urlkey" not in records[0].fields and "capture_ts" not in records[0].fields
    assert (tmp_path / "topicindex.loc").read_text(
        encoding="utf-8"
    ) == "topicindex\ttopicindex.cdxj.gz\n"


def test_byte_order_holds_for_underscores_capitals_and_digits(tmp_path: Path) -> None:
    keys = [
        "com,example)/a",
        "com,example)/_",
        "com,example)/B",
        "com,example)/1",
        "com,example)/b",
        "com,example)/A",
    ]
    cdxj.write_cdxj([_row(key, "20090101000000") for key in keys], tmp_path)
    lines = _data_lines(tmp_path)
    assert [line.split(" ")[0] for line in lines] == [
        "com,example)/1",
        "com,example)/A",
        "com,example)/B",
        "com,example)/_",
        "com,example)/a",
        "com,example)/b",
    ]
    assert lines == sorted(lines, key=lambda line: line.encode("utf-8"))


def test_an_exact_duplicate_is_written_once_and_presorted_checks_the_order(tmp_path: Path) -> None:
    rows = [_row("com,example)/a", "20090101000000"), _row("com,example)/a", "20090101000000")]
    assert cdxj.write_cdxj(rows, tmp_path / "dup").lines == 1
    ordered = [_row("com,example)/a", "20090101000000"), _row("com,example)/b", "20090101000000")]
    assert cdxj.write_cdxj(ordered, tmp_path / "pre", presorted=True).lines == 2
    with pytest.raises(ValueError, match="not sorted"):
        cdxj.write_cdxj(list(reversed(ordered)), tmp_path / "bad", presorted=True)
    assert not (tmp_path / "bad" / "topicindex.cdxj.gz").exists()
    assert not list((tmp_path / "bad").iterdir())


def test_write_cdxj_refuses_bad_rows_and_arguments(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="14 digits"):
        cdxj.write_cdxj([_row("com,example)/a", "-")], tmp_path)
    with pytest.raises(ValueError, match="capture_ts"):
        cdxj.write_cdxj([{"urlkey": "com,example)/a"}], tmp_path)
    with pytest.raises(ValueError, match="lines_per_block"):
        cdxj.write_cdxj([], tmp_path, lines_per_block=0)
    with pytest.raises(ValueError, match="name"):
        cdxj.write_cdxj([], tmp_path, name="../escape")
    with pytest.raises(ValueError, match="remote inputs are refused"):
        cdxj.write_cdxj([], "https://example.com/out")
    assert not list(tmp_path.iterdir())


def test_zero_rows_write_all_three_files(tmp_path: Path) -> None:
    report = cdxj.write_cdxj([], tmp_path)
    assert report.lines == 0 and report.blocks == 0
    assert (tmp_path / "topicindex.cdxj.gz").read_bytes() == b""
    assert (tmp_path / "topicindex.idx").read_bytes() == b""
    assert (tmp_path / "topicindex.loc").is_file()
    index = cdxj.CdxjIndex(tmp_path / "topicindex.idx")
    assert index.blocks == 0
    assert index.lookup("com,example)/a") == []
    assert list(index) == []


# --------------------------------------------------------------------- blocks and lookups


def _spanning_rows() -> list[dict[str, Any]]:
    rows = [_row("org,example)/a", f"2001010100000{n}") for n in range(2)]
    rows += [_row("org,example)/x", f"200{n}0101000000", n=n) for n in range(1, 8)]
    rows += [_row("org,example)/z", f"2010010100000{n}") for n in range(2)]
    return rows


def test_one_urlkey_spans_three_blocks_and_lookups_at_block_edges_work(tmp_path: Path) -> None:
    report = cdxj.write_cdxj(_spanning_rows(), tmp_path, lines_per_block=3)
    assert report.lines == 11 and report.blocks == 4
    idx = _idx_lines(tmp_path)
    assert [fields[0] for fields in idx] == [
        "org,example)/a 20010101000000",
        "org,example)/x 20020101000000",
        "org,example)/x 20050101000000",
        "org,example)/z 20100101000000",
    ]
    assert [fields[4] for fields in idx] == ["0", "1", "2", "3"]
    assert all(fields[1] == "topicindex" for fields in idx)
    index = cdxj.CdxjIndex(tmp_path)
    assert index.blocks == 4

    found = index.lookup("org,example)/x")
    assert [r.fields["n"] for r in found] == [1, 2, 3, 4, 5, 6, 7]
    # x1 is the last line of block 0; x2 and x4 the first and last of block 1; x7 the last of block 2.
    for n in (1, 2, 4, 5, 7):
        ts = f"200{n}0101000000"
        assert [r.fields["n"] for r in index.lookup("org,example)/x", ts, ts)] == [n]
    assert [r.timestamp for r in index.lookup("org,example)/a")] == [
        "20010101000000",
        "20010101000001",
    ]
    assert [r.timestamp for r in index.lookup("org,example)/z")] == [
        "20100101000000",
        "20100101000001",
    ]
    assert index.lookup("org,example)/") == []
    assert index.lookup("org,example)/m") == []
    assert index.lookup("com,example)/a") == []
    assert index.lookup("org,example)/zz") == []


def test_lookup_reads_only_the_blocks_it_needs(tmp_path: Path) -> None:
    cdxj.write_cdxj(_spanning_rows(), tmp_path, lines_per_block=3)
    idx = _idx_lines(tmp_path)
    data = bytearray((tmp_path / "topicindex.cdxj.gz").read_bytes())
    # Spoil the last block (the z lines): lookups of other keys must not touch it.
    offset, length = int(idx[3][2]), int(idx[3][3])
    data[offset + 10 : offset + length] = b"\x00" * (length - 10)
    (tmp_path / "topicindex.cdxj.gz").write_bytes(bytes(data))
    index = cdxj.CdxjIndex(tmp_path)
    assert len(index.lookup("org,example)/x")) == 7
    assert len(index.lookup("org,example)/a")) == 2
    with pytest.raises(ValueError, match="decompress"):
        index.lookup("org,example)/z")


def test_lookup_bounds(tmp_path: Path) -> None:
    cdxj.write_cdxj(_spanning_rows(), tmp_path, lines_per_block=3)
    index = cdxj.CdxjIndex(tmp_path)
    key = "org,example)/x"
    assert [r.fields["n"] for r in index.lookup(key, "2003", "2005")] == [3, 4, 5]
    assert [r.fields["n"] for r in index.lookup(key, None, "2002")] == [1, 2]
    assert [r.fields["n"] for r in index.lookup(key, "2006-06-01", "")] == [7]
    assert [r.fields["n"] for r in index.lookup(key, " ", None)] == [1, 2, 3, 4, 5, 6, 7]
    with pytest.raises(ValueError, match="after"):
        index.lookup(key, "2006", "2003")
    with pytest.raises(ValueError, match="readable"):
        index.lookup(key, "not a date")
    with pytest.raises(ValueError, match="urlkey"):
        index.lookup("org,example)/x y")


def test_every_member_decompresses_alone_from_its_offset_and_length(tmp_path: Path) -> None:
    cdxj.write_cdxj(_spanning_rows(), tmp_path, lines_per_block=3)
    data = (tmp_path / "topicindex.cdxj.gz").read_bytes()
    all_lines: list[str] = []
    end = 0
    for fields in _idx_lines(tmp_path):
        offset, length = int(fields[2]), int(fields[3])
        assert offset == end
        end = offset + length
        lines = gzip.decompress(data[offset : offset + length]).decode("utf-8").splitlines()
        assert 1 <= len(lines) <= 3
        assert " ".join(lines[0].split(" ")[:2]) == fields[0]
        all_lines.extend(lines)
        assert data[offset + 4 : offset + 8] == b"\x00\x00\x00\x00"  # mtime 0
    assert end == len(data)
    assert all_lines == _data_lines(tmp_path)


def test_the_bytes_are_reproducible(tmp_path: Path) -> None:
    rows = _spanning_rows()
    cdxj.write_cdxj(rows, tmp_path / "one", lines_per_block=3)
    cdxj.write_cdxj(list(reversed(rows)), tmp_path / "two", lines_per_block=3)
    for name in ("topicindex.cdxj.gz", "topicindex.idx", "topicindex.loc"):
        assert (tmp_path / "one" / name).read_bytes() == (tmp_path / "two" / name).read_bytes()


def test_the_index_refuses_missing_and_malformed_files(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        cdxj.CdxjIndex(tmp_path / "nothing.idx")
    cdxj.write_cdxj(_spanning_rows(), tmp_path / "ok", lines_per_block=3)
    (tmp_path / "ok" / "topicindex.cdxj.gz").unlink()
    with pytest.raises(FileNotFoundError):
        cdxj.CdxjIndex(tmp_path / "ok")

    cdxj.write_cdxj(_spanning_rows(), tmp_path / "bad", lines_per_block=3)
    idx = tmp_path / "bad" / "topicindex.idx"
    good = idx.read_text(encoding="utf-8")
    for spoilt in (
        good.replace("\ttopicindex\t", "\ttopicindex ", 1),
        good.replace("\t0\n", "\t9\n", 1),
        good.replace("org,example)/a 20010101000000", "org,example)/a -", 1),
    ):
        idx.write_text(spoilt, encoding="utf-8", newline="\n")
        with pytest.raises(ValueError):
            cdxj.CdxjIndex(idx)
    (tmp_path / "bad" / "second.idx").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="exactly one"):
        cdxj.CdxjIndex(tmp_path / "bad")
    with pytest.raises(ValueError, match="remote inputs are refused"):
        cdxj.CdxjIndex("https://example.com/topicindex.idx")


@pytest.mark.skipif(importlib.util.find_spec("pywb") is None, reason="pywb is not installed")
def test_pywb_reads_the_lines(tmp_path: Path) -> None:  # pragma: no cover - pywb absent here
    from pywb.warcserver.index.cdxobject import CDXObject  # type: ignore[import-not-found]

    cdxj.write_cdxj(_spanning_rows(), tmp_path, lines_per_block=3)
    for line in _data_lines(tmp_path):
        obj = CDXObject(line.encode("utf-8"))
        assert obj["urlkey"] == line.split(" ")[0]
        assert obj["timestamp"] == line.split(" ")[1]
