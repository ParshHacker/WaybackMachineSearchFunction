"""Tests for pastsearch.topicindex.census: the CDX census and the join of evidence to captures.

Every CDX and Parquet file is built here, in tmp_path, from invented data on
example.com, example.org and example.net. Nothing touches the network.
"""

from __future__ import annotations

import gzip
import json
import re
import socket
import types
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import duckdb
import pytest

from pastsearch.topicindex import census as census_mod
from pastsearch.topicindex.census import (
    CDX_FORMATS,
    census,
    detect_format,
    join_to_cdx,
    load_sql,
    main,
)

# ------------------------------------------------------------------ the generated CDX fixture

_TLDS = ("com", "org", "net")
_MIMES = (
    "text/html",
    "text/html",
    "text/html",
    "image/jpeg",
    "application/pdf",
    "text/plain",
    "warc/revisit",
    "text/html;charset=utf-8",
)
_STATUSES = ("200", "200", "200", "301", "404", "-", "500")


class _Line:
    """One generated capture, and how each layout writes it."""

    def __init__(self, i: int) -> None:
        self.i = i
        tld = _TLDS[i % 3]
        site = (i * 7) % 163
        host = f"site{site}.example.{tld}"
        self.host_key = f"{tld},example,site{site}"
        # A few pages per host get most of the captures, so the fan-out top list is uneven.
        page = 0 if i % 5 == 0 else (i * 13) % 17
        path = "/" if page == 0 else f"/p{page}.html"
        self.urlkey = f"{self.host_key}){path}"
        self.original = f"http://{host}{path}"
        if i % 97 == 0:
            # A comma and a quote must stay plain characters.
            self.original = f'http://{host}{path}?a,"b"'
        year = 1996 + (i * 11) % 30
        month = 1 + i % 12
        day = 1 + i % 28
        self.timestamp = f"{year:04d}{month:02d}{day:02d}{i % 24:02d}{i % 60:02d}{(i * 7) % 60:02d}"
        if i % 251 == 0:
            self.timestamp = "-"  # no year: counted as a line, not in "years"
        elif i % 199 == 0:
            self.timestamp = "x" + self.timestamp[1:]  # not a numeric year either
        self.mimetype: str | None = _MIMES[i % len(_MIMES)]
        self.status: str | None = _STATUSES[(i // 3) % len(_STATUSES)]
        self.digest = f"D{i % 389:05d}"

    def cdx11(self) -> str:
        return (
            f"{self.urlkey} {self.timestamp} {self.original} {self.mimetype} {self.status} "
            f"{self.digest} - - 1234 {self.i * 10} crawl-{self.i % 4}.warc.gz"
        )

    def cdx9(self) -> str:
        return (
            f"{self.urlkey} {self.timestamp} {self.original} {self.mimetype} {self.status} "
            f"{self.digest} - {self.i * 10} crawl-{self.i % 4}.warc.gz"
        )

    def cdxj(self) -> str:
        fields: dict[str, Any] = {"url": self.original, "digest": self.digest, "length": "1234"}
        if self.i % 23 == 0:
            self.mimetype = None  # no "mime" key: counted under "-"
        else:
            fields["mime"] = self.mimetype
        if self.i % 29 == 0:
            self.status = None  # no "status" key: counted under "-"
        elif self.i % 2 == 0 and self.status != "-":
            fields["status"] = int(self.status)  # a number, as some writers give it
        else:
            fields["status"] = self.status
        return f"{self.urlkey} {self.timestamp} {json.dumps(fields)}"


def _gzip_members(lines: Sequence[str], per_member: int) -> bytes:
    """Concatenated gzip members, as a ZipNum CDX shard holds them."""
    out = b""
    for start in range(0, len(lines), per_member):
        out += gzip.compress(
            "".join(f"{line}\n" for line in lines[start : start + per_member]).encode()
        )
    return out


def _make_fixture(folder: Path) -> tuple[list[Path], list[_Line], dict[str, str]]:
    """10,000 generated lines over six files in all three layouts, two of them gzipped."""
    lines = [_Line(i) for i in range(10_000)]
    plan = [
        ("part-a.cdx", "cdx11", 0, 3000, "plain"),
        ("part-b.cdx.gz", "cdx11", 3000, 5000, "gzip"),
        ("part-c.cdx", "cdx9", 5000, 6500, "crlf"),
        ("part-d.cdx9.gz", "cdx9", 6500, 7500, "gzip"),
        ("part-e.cdxj", "cdxj", 7500, 9000, "plain"),
        ("part-f.cdxj.gz", "cdxj", 9000, 10_000, "gzip"),
    ]
    paths: list[Path] = []
    formats: dict[str, str] = {}
    for name, layout, start, end, how in plan:
        texts = [getattr(line, layout)() for line in lines[start:end]]
        if layout == "cdx11":
            texts.insert(0, " CDX N b a m s k r M S V g")
        elif layout == "cdx9":
            texts.insert(0, " CDX N b a m s k r V g")
        texts.insert(len(texts) // 2, "")  # a blank line in the middle
        path = folder / name
        if how == "gzip":
            path.write_bytes(_gzip_members(texts, 700))
        elif how == "crlf":
            path.write_bytes("".join(f"{text}\r\n" for text in texts).encode())
        else:
            path.write_bytes("".join(f"{text}\n" for text in texts).encode())
        paths.append(path)
        formats[path.as_posix()] = layout
    return paths, lines, formats


def _top(counter: Counter[str], n: int) -> list[list[Any]]:
    return [
        [key, count] for key, count in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[:n]
    ]


def _expected(lines: Sequence[_Line], top_n: int) -> dict[str, Any]:
    """The census values, computed without DuckDB."""
    return {
        "lines": len(lines),
        "distinct_urlkeys": len({line.urlkey for line in lines}),
        "distinct_hosts": len({line.urlkey.split(")", 1)[0] for line in lines}),
        "years": dict(
            Counter(
                line.timestamp[:4]
                for line in lines
                if re.fullmatch(r"[0-9]{4}", line.timestamp[:4])
            )
        ),
        "status": dict(Counter(line.status or "-" for line in lines)),
        "mime_top": _top(Counter(line.mimetype or "-" for line in lines), top_n),
        "fanout_top": _top(Counter(line.urlkey for line in lines), top_n),
    }


@pytest.fixture(scope="module")
def cdx_fixture(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[list[Path], dict[str, Any], dict[str, str]]:
    folder = tmp_path_factory.mktemp("census")
    paths, lines, formats = _make_fixture(folder)
    return paths, _expected(lines, 15), formats


class _Ticks:
    """A perf_clock that returns the given readings in turn, then repeats the last."""

    def __init__(self, *readings: float) -> None:
        self.readings = list(readings)
        self.calls = 0

    def __call__(self) -> float:
        reading = self.readings[min(self.calls, len(self.readings) - 1)]
        self.calls += 1
        return reading


# ------------------------------------------------------------------ census


def test_exact_census_matches_the_generator(cdx_fixture: Any) -> None:
    paths, expected, formats = cdx_fixture
    result = census(paths, exact=True, top_n=15)
    assert set(result) == {
        "files", "formats", "exact", "lines", "distinct_urlkeys", "distinct_hosts", "years",
        "status", "mime_top", "fanout_top", "seconds", "threads", "lines_per_core_second",
    }  # fmt: skip
    assert result["files"] == [path.as_posix() for path in paths]
    assert result["formats"] == formats
    assert set(result["formats"].values()) == set(CDX_FORMATS)
    assert result["exact"] is True
    for key, value in expected.items():
        assert result[key] == value, key
    # The generator really produced the awkward cases the counts must handle.
    assert expected["lines"] == 10_000
    assert sum(expected["years"].values()) < 10_000
    assert "-" in expected["status"]
    assert len(expected["fanout_top"]) == 15
    assert expected["fanout_top"][0][1] > expected["fanout_top"][-1][1]
    assert result["threads"] == 1


def test_approximate_census_is_within_five_percent(cdx_fixture: Any) -> None:
    paths, expected, _ = cdx_fixture
    result = census(paths, top_n=15)
    assert result["exact"] is False
    for key in ("distinct_urlkeys", "distinct_hosts"):
        assert abs(result[key] - expected[key]) <= 0.05 * expected[key], key
    # Everything but the two distinct counts is exact either way.
    for key in ("lines", "years", "status", "mime_top", "fanout_top"):
        assert result[key] == expected[key], key


def test_the_exact_flag_chooses_the_distinct_function(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "one.cdx"
    path.write_text("com,example)/ 20090101000000 http://example.com/ text/html 200 A - - 1 0 f\n")
    assert all("approx_count_distinct" not in sql for sql in load_sql("census.sql").values())
    executed: list[str] = []
    real_connect = duckdb.connect

    class Recorder:
        def __init__(self, con: duckdb.DuckDBPyConnection) -> None:
            self.con = con

        def execute(self, sql: str, params: Any = None) -> Any:
            executed.append(sql)
            return self.con.execute(sql, params or [])

        def close(self) -> None:
            self.con.close()

    monkeypatch.setattr(
        census_mod, "duckdb", types.SimpleNamespace(connect=lambda *a: Recorder(real_connect(*a)))
    )
    for exact, wanted, unwanted in (
        (True, "count(DISTINCT ", "approx_count_distinct("),
        (False, "approx_count_distinct(", "count(DISTINCT "),
    ):
        executed.clear()
        census([path], exact=exact)
        assert sum(wanted in sql for sql in executed) == 2
        assert not any(unwanted in sql or "APPROX_DISTINCT(" in sql for sql in executed)
    with pytest.raises(ValueError, match="exact"):
        census([path], exact="yes")  # type: ignore[arg-type]


def test_lines_per_core_second_follows_the_injected_clock(cdx_fixture: Any) -> None:
    paths, expected, _ = cdx_fixture
    clock = _Ticks(100.0, 102.5)
    result = census(paths, exact=True, threads=2, perf_clock=clock)
    assert clock.calls == 2
    assert result["seconds"] == 2.5
    assert result["threads"] == 2
    assert result["lines_per_core_second"] == round(expected["lines"] / (2.5 * 2), 1) == 2000.0

    still = census(paths[:1], perf_clock=_Ticks(7.0, 7.0))
    assert still["seconds"] == 0.0
    assert still["lines_per_core_second"] == 0.0


def test_remote_paths_are_refused_before_anything_is_opened(tmp_path: Path) -> None:
    missing = tmp_path / "missing.cdx"  # opening it would raise FileNotFoundError instead
    for remote in ("http://example.com/a.cdx", "https://example.org/b.cdx.gz", "s3://bucket/c.cdx"):
        with pytest.raises(ValueError, match="remote inputs are refused"):
            census([missing, remote])
        with pytest.raises(ValueError, match="remote inputs are refused"):
            detect_format(remote)
        with pytest.raises(ValueError, match="remote inputs are refused"):
            join_to_cdx([missing], [remote], tmp_path / "out.parquet")
        with pytest.raises(ValueError, match="remote inputs are refused"):
            join_to_cdx([remote], [missing], tmp_path / "out.parquet")
        with pytest.raises(ValueError, match="remote inputs are refused"):
            join_to_cdx([missing], [missing], remote)
        with pytest.raises(ValueError, match="remote inputs are refused"):
            join_to_cdx([missing], [missing], tmp_path / "out.parquet", urlkeys_path=remote)
    assert not (tmp_path / "out.parquet").exists()


def test_census_refuses_bad_arguments(tmp_path: Path) -> None:
    path = tmp_path / "one.cdx"
    path.write_text("com,example)/ 20090101000000 http://example.com/ text/html 200 A - - 1 0 f\n")
    with pytest.raises(ValueError, match="engine"):
        census([path], engine="spark")
    with pytest.raises(ValueError, match="empty"):
        census([])
    with pytest.raises(ValueError, match="list of paths"):
        census(str(path))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="twice"):
        census([path, str(path)])
    with pytest.raises(ValueError, match="top_n"):
        census([path], top_n=0)
    with pytest.raises(ValueError, match="threads"):
        census([path], threads=0)
    with pytest.raises(ValueError, match="threads"):
        census([path], threads=True)  # type: ignore[arg-type]
    with pytest.raises(FileNotFoundError):
        census([tmp_path / "missing.cdx"])


def test_detect_format_reads_the_first_real_line(tmp_path: Path) -> None:
    cases = {
        "a.cdx": (
            " CDX N b a m s k r M S V g\n\n" + "k 20090101000000 u m s d r M S V g\n",
            "cdx11",
        ),
        "b.cdx": ("k 20090101000000 u m s d r V g\r\n", "cdx9"),
        "c.cdxj": ('k 20090101000000 {"url": "http://example.com/"}\n', "cdxj"),
        # A CDXJ line wins even when its JSON splits into 9 or 11 fields.
        "d.cdxj": ('k 20090101000000 {"a": 1, "b": 2, "c": 3, "d": 4}\n', "cdxj"),
    }
    for name, (text, layout) in cases.items():
        plain = tmp_path / name
        plain.write_bytes(text.encode())
        assert detect_format(plain) == layout
        packed = tmp_path / f"{name}.gz"
        packed.write_bytes(gzip.compress(text.encode()))
        assert detect_format(packed) == layout

    bad = {
        "eight.cdx": b"k 20090101000000 u m s d r g\n",
        "short-ts.cdxj": b'k 2009 {"url": "x"}\n',
        "header-only.cdx": b" CDX N b a m s k r M S V g\n\n",
        "empty.cdx": b"",
    }
    for name, data in bad.items():
        path = tmp_path / name
        path.write_bytes(data)
        with pytest.raises(ValueError):
            detect_format(path)
    broken = tmp_path / "broken.cdx.gz"
    broken.write_bytes(b"not gzip at all")
    with pytest.raises(ValueError, match="gzip"):
        detect_format(broken)


def test_load_sql_gives_the_named_blocks() -> None:
    assert set(load_sql("census.sql")) == {
        "lines", "distinct_urlkeys", "distinct_hosts", "years", "status", "mime_top", "fanout_top",
    }  # fmt: skip
    for sql in load_sql("census.sql").values():
        assert re.search(r"\bFROM cdx\b", sql)
    join_blocks = load_sql("join_to_cdx.sql")
    assert {"set_threads", "view_cdx11", "view_cdx9", "view_cdxj", "view_cdx", "captures",
            "resolve", "write_resolutions"} <= set(join_blocks)  # fmt: skip
    for bad in ("../census.sql", "census", "nope.sql", 3):
        with pytest.raises(ValueError):
            load_sql(bad)  # type: ignore[arg-type]


def test_load_sql_refuses_duplicate_and_empty_blocks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(census_mod, "_SQL_DIR", tmp_path)
    (tmp_path / "good.sql").write_text(
        "-- a header comment\n\n-- name: one\n-- a comment\nSELECT 1\n\n-- name: two\nSELECT 2\n",
        encoding="utf-8",
    )
    assert load_sql("good.sql") == {"one": "-- a comment\nSELECT 1", "two": "SELECT 2"}
    files = {
        "dup.sql": "-- name: one\nSELECT 1\n-- name: one\nSELECT 2\n",
        "empty.sql": "-- name: one\nSELECT 1\n-- name: two\n-- only a comment\n\n",
        "loose.sql": "SELECT 0\n-- name: one\nSELECT 1\n",
        "none.sql": "-- nothing here\n",
        "badname.sql": "-- name: One Two\nSELECT 1\n",
    }
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
        with pytest.raises(ValueError):
            load_sql(name)


# ------------------------------------------------------------------ join_to_cdx


def _write_parquet(path: Path, rows: Sequence[dict[str, Any]], columns: dict[str, str]) -> Path:
    """A Parquet file written as contract 3.4 says: JSONL, then DuckDB's COPY."""
    staging = path.with_name(path.name + ".jsonl")
    staging.write_text(
        "".join(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n" for row in rows),
        encoding="utf-8",
        newline="\n",
    )
    names = ", ".join(columns)
    types = "{" + ", ".join(f"'{name}': '{kind}'" for name, kind in columns.items()) + "}"
    con = duckdb.connect(":memory:")
    con.execute("SET threads=1")
    con.execute(
        f"COPY (SELECT {names} FROM read_json('{staging.as_posix()}', format='newline_delimited', "
        f"columns={types}) ORDER BY ALL) TO '{path.as_posix()}' (FORMAT parquet, COMPRESSION zstd)"
    )
    con.close()
    staging.unlink()
    return path


_EVIDENCE_COLUMNS = {
    "url": "VARCHAR",
    "urlkey_guess": "VARCHAR",
    "evidence_date": "VARCHAR",
    "evidence_year": "INTEGER",
    "source_id": "VARCHAR",
}


def _evidence(url: str, key: str, day: str, source: str = "dmoz") -> dict[str, Any]:
    return {
        "url": url,
        "urlkey_guess": key,
        "evidence_date": day,
        "evidence_year": int(day[:4]),
        "source_id": source,
    }


def _cdx(
    key: str, ts: str, status: str = "200", mime: str = "text/html", digest: str = "AAA"
) -> str:
    return f"{key} {ts} http://x.example.com/ {mime} {status} {digest} - - 100 0 f.warc.gz"


A, KA = "http://example.com/a", "com,example)/a"
B, KB = "http://example.com/b", "com,example)/b"
C, KC = "http://example.org/c", "org,example)/c"
D, KD = "http://example.org/d", "org,example)/d"
E, KE = "http://example.net/e", "net,example)/e"


@pytest.fixture
def join_inputs(tmp_path: Path) -> tuple[list[Path], list[Path]]:
    """Evidence for five URLs and CDX files (two layouts) that test each rule of the choice."""
    first = _write_parquet(
        tmp_path / "evidence-1.parquet",
        [
            _evidence(A, KA, "2009-08-01", "dmoz"),
            _evidence(A, KA, "2010-02-01", "dmoz"),
            _evidence(B, KB, "2010-03-10", "wikipedia"),
            _evidence(C, KC, "2011-01-05", "dmoz"),
        ],
        _EVIDENCE_COLUMNS,
    )
    second = _write_parquet(
        tmp_path / "evidence-2.parquet",
        [
            _evidence(A, KA, "2009-06-15", "wikipedia"),  # the earlier day of (A, 2009)
            _evidence(D, KD, "2012-01-01", "wikipedia"),
            _evidence(E, KE, "2014-01-01", "wikipedia"),
        ],
        _EVIDENCE_COLUMNS,
    )
    cdx11 = tmp_path / "captures.cdx"
    cdx11.write_text(
        "\n".join(
            [
                " CDX N b a m s k r M S V g",
                # A, 2009: nearest to 2009-06-15 in 2009 is 06-10 (5 days), not 06-25 (10 days)
                # and not 2008-06-15 (another year). first_ts of digest DA1 is 2008-03-01.
                _cdx(KA, "20080301000000", digest="DA1"),
                _cdx(KA, "20070101000000", mime="image/png", digest="DA1"),  # not html
                _cdx(KA, "20080615000000", digest="DA0"),
                _cdx(KA, "20090101000000", digest="DA2"),
                _cdx(KA, "20090610000000", digest="DA1"),
                _cdx(KA, "20090625000000", digest="DA3"),
                _cdx(KA, "20090615000000", status="404", digest="DA4"),  # not 2xx
                _cdx(KA, "20090615000000", mime="image/png", digest="DA5"),  # not html
                _cdx(KA, "20090615000001", status="-", mime="warc/revisit", digest="DA6"),
                # A, 2010: one capture in the year.
                _cdx(KA, "20101231000000", digest="DA7"),
                # B: 03-09 and 03-11 are one day away each: the earlier wins, then the smaller digest.
                _cdx(KB, "20100311000000", digest="AAA"),
                _cdx(KB, "20100309000000", digest="QQQ"),
                _cdx(KB, "20100309000000", digest="PPP"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    cdxj = tmp_path / "captures.cdxj.gz"
    fallback = [
        # C: nothing in 2011; 2010-12-20 (16 days) beats 2012-01-01 (361 days).
        (KC, "20101220000000", {"url": C, "mime": "text/html", "status": "200", "digest": "DC1"}),
        (KC, "20120101000000", {"url": C, "mime": "text/html", "status": "200", "digest": "DC2"}),
        # D: nothing in 2012; exactly 365 days before 2012-01-01 is inside the window.
        (KD, "20110101000000", {"url": D, "mime": "text/html; charset=utf-8", "status": 200,
                                "digest": "DD1"}),
        # E: nothing in 2014; 365 days and one second away is outside it.
        (KE, "20121231235959", {"url": E, "mime": "text/html", "status": "200", "digest": "DE1"}),
    ]  # fmt: skip
    cdxj.write_bytes(
        gzip.compress(
            "".join(f"{key} {ts} {json.dumps(fields)}\n" for key, ts, fields in fallback).encode()
        )
    )
    return [first, second], [cdx11, cdxj]


def _read_resolutions(
    path: Path,
) -> tuple[list[tuple[Any, ...]], list[tuple[str, str]], dict[str, str]]:
    con = duckdb.connect(":memory:")
    rows = con.execute("SELECT * FROM read_parquet(?)", [[path.as_posix()]]).fetchall()
    columns = con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [[path.as_posix()]]).fetchall()
    meta = {
        key.decode(): value.decode()
        for key, value in con.execute(
            "SELECT key, value FROM parquet_kv_metadata(?)", [path.as_posix()]
        ).fetchall()
    }
    con.close()
    return rows, [(name, kind) for name, kind, *_ in columns], meta


def test_join_picks_the_nearest_capture_by_each_rule(
    join_inputs: tuple[list[Path], list[Path]], tmp_path: Path
) -> None:
    evidence, cdx = join_inputs
    out = tmp_path / "out" / "resolutions.parquet"
    result = join_to_cdx(evidence, cdx, out)
    assert result == {
        "wanted": 6,
        "resolved": 5,
        "resolved_fraction": round(5 / 6, 4),
        "out": out.as_posix(),
        "resolution_source": "wayback",
        "key": "urlkey_guess",
    }
    rows, columns, meta = _read_resolutions(out)
    assert columns == [
        ("url", "VARCHAR"),
        ("evidence_year", "INTEGER"),
        ("urlkey", "VARCHAR"),
        ("capture_ts", "VARCHAR"),
        ("digest", "VARCHAR"),
        ("first_ts", "VARCHAR"),
    ]
    assert meta == {
        "pastsearch_resolution_schema": "1",
        "resolution_source": "wayback",
        "key": "urlkey_guess",
    }
    assert rows == [
        # in-year nearest; non-2xx and non-html captures closer to the day are ignored;
        # first_ts is the earliest html capture with the same urlkey and digest.
        (A, 2009, KA, "20090610000000", "DA1", "20080301000000"),
        (A, 2010, KA, "20101231000000", "DA7", "20101231000000"),
        # the tie goes to the earlier capture, then the smaller digest
        (B, 2010, KB, "20100309000000", "PPP", "20100309000000"),
        # the fallback within the window, from the CDXJ file
        (C, 2011, KC, "20101220000000", "DC1", "20101220000000"),
        (D, 2012, KD, "20110101000000", "DD1", "20110101000000"),
        # E has no row: its only capture is one second beyond the window
    ]
    # One row per (url, evidence_year), in url then year order.
    keys = [(row[0], row[1]) for row in rows]
    assert keys == sorted(set(keys))


def test_join_window_days_moves_the_fallback(
    join_inputs: tuple[list[Path], list[Path]], tmp_path: Path
) -> None:
    evidence, cdx = join_inputs
    narrow = join_to_cdx(evidence, cdx, tmp_path / "narrow.parquet", window_days=16)
    rows, _, _ = _read_resolutions(tmp_path / "narrow.parquet")
    assert narrow["resolved"] == 4  # C still resolves (16 days), D no longer does
    assert [row[0] for row in rows] == [A, A, B, C]
    wide = join_to_cdx(evidence, cdx, tmp_path / "wide.parquet", window_days=366)
    rows, _, _ = _read_resolutions(tmp_path / "wide.parquet")
    assert wide["resolved"] == 6
    assert (E, 2014, KE, "20121231235959", "DE1", "20121231235959") in rows
    assert [row[0] for row in rows] == [A, A, B, E, C, D]  # byte order: example.net < .org
    none = join_to_cdx(evidence, cdx, tmp_path / "none.parquet", window_days=0)
    assert none["resolved"] == 3  # in-year choices only


def test_join_with_a_urlkeys_file(
    join_inputs: tuple[list[Path], list[Path]], tmp_path: Path
) -> None:
    evidence, cdx = join_inputs
    # The Archive's canonicaliser may key a URL differently from the guess: B is keyed as A here.
    csv_path = tmp_path / "urlkeys.csv"
    # A urlkey holds commas, so the CSV quotes it.
    csv_path.write_text(f'url,urlkey\n{A},"{KA}"\n"{B}","{KA}"\n', encoding="utf-8")
    result = join_to_cdx(evidence, cdx, tmp_path / "by-csv.parquet", urlkeys_path=csv_path)
    rows, _, meta = _read_resolutions(tmp_path / "by-csv.parquet")
    assert result["key"] == meta["key"] == "urlkeys_file"
    assert result["wanted"] == 6
    assert [(row[0], row[1], row[2], row[3]) for row in rows] == [
        (A, 2009, KA, "20090610000000"),
        (A, 2010, KA, "20101231000000"),
        (B, 2010, KA, "20101231000000"),
    ]
    pq_path = _write_parquet(
        tmp_path / "urlkeys.parquet",
        [{"url": A, "urlkey": KA}, {"url": B, "urlkey": KA}],
        {"url": "VARCHAR", "urlkey": "VARCHAR"},
    )
    join_to_cdx(evidence, cdx, tmp_path / "by-parquet.parquet", urlkeys_path=pq_path)
    assert _read_resolutions(tmp_path / "by-parquet.parquet")[0] == rows

    wrong_header = tmp_path / "wrong.csv"
    wrong_header.write_text(f"address,key\n{A},{KA}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="url,urlkey"):
        join_to_cdx(evidence, cdx, tmp_path / "x.parquet", urlkeys_path=wrong_header)
    wrong_columns = _write_parquet(
        tmp_path / "wrong.parquet", [{"url": A, "key": KA}], {"url": "VARCHAR", "key": "VARCHAR"}
    )
    with pytest.raises(ValueError, match="url and urlkey"):
        join_to_cdx(evidence, cdx, tmp_path / "x.parquet", urlkeys_path=wrong_columns)
    assert not (tmp_path / "x.parquet").exists()


def test_join_names_its_source_and_checks_arguments(
    join_inputs: tuple[list[Path], list[Path]], tmp_path: Path
) -> None:
    evidence, cdx = join_inputs
    out = tmp_path / "cc.parquet"
    result = join_to_cdx(evidence, cdx, out, resolution_source="commoncrawl")
    assert result["resolution_source"] == "commoncrawl"
    assert _read_resolutions(out)[2]["resolution_source"] == "commoncrawl"
    for source in ("", "Wayback", "1way", "way back", "way-back", "x'); DROP TABLE t; --", None):
        with pytest.raises(ValueError, match="resolution_source"):
            join_to_cdx(evidence, cdx, tmp_path / "bad.parquet", resolution_source=source)  # type: ignore[arg-type]
    for days in (-1, 1.5, True, "365"):
        with pytest.raises(ValueError, match="window_days"):
            join_to_cdx(evidence, cdx, tmp_path / "bad.parquet", window_days=days)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="threads"):
        join_to_cdx(evidence, cdx, tmp_path / "bad.parquet", threads=0)
    with pytest.raises(ValueError, match="empty"):
        join_to_cdx([], cdx, tmp_path / "bad.parquet")
    lacking = _write_parquet(tmp_path / "lacking.parquet", [{"url": A}], {"url": "VARCHAR"})
    with pytest.raises(ValueError, match="could not read"):
        join_to_cdx([lacking], cdx, tmp_path / "bad.parquet")
    assert not (tmp_path / "bad.parquet").exists()
    assert not list(tmp_path.glob("bad.parquet.tmp-*"))


def test_join_output_is_reproducible(
    join_inputs: tuple[list[Path], list[Path]], tmp_path: Path
) -> None:
    evidence, cdx = join_inputs
    join_to_cdx(evidence, cdx, tmp_path / "one.parquet")
    join_to_cdx(evidence, cdx, tmp_path / "two.parquet")
    assert (tmp_path / "one.parquet").read_bytes() == (tmp_path / "two.parquet").read_bytes()


def test_join_with_no_wanted_rows(tmp_path: Path) -> None:
    evidence = _write_parquet(tmp_path / "empty.parquet", [], _EVIDENCE_COLUMNS)
    cdx = tmp_path / "c.cdx"
    cdx.write_text(_cdx(KA, "20090101000000") + "\n", encoding="utf-8")
    result = join_to_cdx([evidence], [cdx], tmp_path / "out.parquet")
    assert (result["wanted"], result["resolved"], result["resolved_fraction"]) == (0, 0, 0.0)
    assert _read_resolutions(tmp_path / "out.parquet")[0] == []


# ------------------------------------------------------------------ the command line


def test_main_runs_the_census(cdx_fixture: Any, capsys: pytest.CaptureFixture[str]) -> None:
    paths, expected, _ = cdx_fixture
    code = main(["--exact", "--top", "15", "--threads", "2", *map(str, paths)])
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out.endswith("}\n")
    printed = json.loads(captured.out)
    assert printed["lines"] == expected["lines"]
    assert printed["distinct_urlkeys"] == expected["distinct_urlkeys"]
    assert printed["fanout_top"] == expected["fanout_top"]
    assert printed["threads"] == 2


def test_main_runs_the_join(
    join_inputs: tuple[list[Path], list[Path]], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    evidence, cdx = join_inputs
    out = tmp_path / "cli.parquet"
    argv = ["join", "--evidence", *map(str, evidence), "--cdx", *map(str, cdx), "--out", str(out),
            "--source", "wayback", "--window-days", "16"]  # fmt: skip
    assert main(argv) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["resolved"] == 4
    assert printed["out"] == out.as_posix()
    assert len(_read_resolutions(out)[0]) == 4


def test_main_reports_bad_input_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["https://example.com/a.cdx"]) == 2
    captured = capsys.readouterr()
    assert "remote inputs are refused" in captured.err
    assert captured.out == ""
    assert main(["join", "--evidence", "e.parquet", "--cdx", "c.cdx", "--out", "o.parquet",
                 "--source", "Bad Source"]) == 2  # fmt: skip
    assert "resolution_source" in capsys.readouterr().err
    assert main([str(tmp_path / "missing.cdx")]) == 2
    assert main([]) == 2  # a usage error
    assert main(["--help"]) == 0


# ------------------------------------------------------------------ no network


class _NoSocket:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("the archive-side jobs must not open a socket")


def test_no_socket_is_opened(
    monkeypatch: pytest.MonkeyPatch,
    cdx_fixture: Any,
    join_inputs: tuple[list[Path], list[Path]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(socket, "socket", _NoSocket)
    with pytest.raises(AssertionError):
        socket.socket()
    paths, expected, _ = cdx_fixture
    assert main(["--exact", *map(str, paths)]) == 0
    assert json.loads(capsys.readouterr().out)["lines"] == expected["lines"]
    evidence, cdx = join_inputs
    out = tmp_path / "offline.parquet"
    argv = ["join", "--evidence", *map(str, evidence), "--cdx", *map(str, cdx), "--out", str(out)]
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)["resolved"] == 5
