"""Archive-side jobs over local CDX files: a census of what they hold, and the join to evidence.

These jobs are meant to run where the CDX files are, typically on the Archive's
side, with DuckDB reading the files in place. They never use the network: every
path argument is local only, and a path holding ``://`` is refused before
anything is opened.

``census(cdx_paths)``
    Counts lines, distinct urlkeys and hosts (HyperLogLog by default, exact on
    request), lines per year and per status code, the most common MIME types
    and the urlkeys with the most captures. It sizes a join before it is run.

``join_to_cdx(evidence_paths, cdx_paths, out_path)``
    Resolves evidence rows (section 4.1 of the Track B contract) to captures:
    for each (url, evidence_year) the 2xx text/html capture nearest to the
    evidence day, in the same year when there is one, else within
    ``window_days`` days. It writes the resolution file of section 4.2, which
    ``pastsearch.topicindex.export`` reads. The file names its
    ``resolution_source`` in its own metadata, and the export decides from that
    name whether the facts may be published.

CDX files come in three layouts (``CDX_FORMATS``), told apart by their first
line (``detect_format``); a run may mix them. Each file becomes one DuckDB view
and the views are joined into the view ``cdx(urlkey, timestamp, original,
mimetype, statuscode, digest, length)``, all VARCHAR. The SQL lives in
``sql/census.sql`` and ``sql/join_to_cdx.sql`` as named blocks (``load_sql``).

Run from the command line:

    python -m pastsearch.topicindex.census [--exact] [--top N] [--threads N] FILE...
    python -m pastsearch.topicindex.census join --evidence FILE... --cdx FILE...
        --out PATH [--urlkeys PATH] [--source ID] [--window-days N] [--threads N]

[M] The CDX 9- and 11-field orders and the CDXJ JSON key names are as recalled
from the CDX format documentation; check them against a real sample.
[M] The Archive's own canonicaliser differs from ``surt.urlkey_guess``, so a real
join supplies a urlkeys file made with it (``urlkeys_path``).
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import time
import zlib
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import duckdb

__all__ = ["CDX_FORMATS", "census", "detect_format", "join_to_cdx", "load_sql", "main"]

CDX_FORMATS: tuple[str, ...] = ("cdx11", "cdx9", "cdxj")

_SQL_DIR = Path(__file__).parent / "sql"
_SQL_NAME_RE = re.compile(r"[a-z0-9_]+\.sql")
_BLOCK_LINE_RE = re.compile(r"-- name:(?P<key>.*)")
_BLOCK_KEY_RE = re.compile(r"[a-z_][a-z0-9_]*")
_CDXJ_LINE_RE = re.compile(r"^\S+ [0-9]{14} \{")
_SOURCE_RE = re.compile(r"[a-z][a-z0-9_]*")
_PLACEHOLDER_RE = re.compile(r"\{\{[a-z_]+\}\}")
_PARQUET_MAGIC = b"PAR1"
_URLKEYS_CSV_HEADER = "url,urlkey"

# The census blocks, in the order they run; the last two take top_n as their one ?.
_CENSUS_BLOCKS: tuple[str, ...] = (
    "lines",
    "distinct_urlkeys",
    "distinct_hosts",
    "years",
    "status",
    "mime_top",
    "fanout_top",
)
_TOP_BLOCKS = frozenset({"mime_top", "fanout_top"})

# DuckDB errors that come from the files read, not from this module: a file that is
# missing, malformed, not UTF-8, or lacks a column.
_INPUT_ERRORS: tuple[type[Exception], ...] = (
    duckdb.InvalidInputException,
    duckdb.IOException,
    duckdb.ConversionException,
    duckdb.BinderException,
    duckdb.OutOfRangeException,
)


# ------------------------------------------------------------------ inputs


def _local(path: object, what: str) -> Path:
    """A local path; refuses a remote one (``://``) before anything is opened."""
    if not isinstance(path, (str, os.PathLike)):
        raise ValueError(f"{what} must be a path, not {type(path).__name__}")
    text = os.fspath(path)
    if not isinstance(text, str):
        raise ValueError(f"{what} must be a text path, not bytes")
    if "://" in text:
        raise ValueError(f"remote inputs are refused: {text[:80]}")
    if not text.strip():
        raise ValueError(f"{what} is empty")
    return Path(text)


def _local_list(values: object, what: str) -> list[Path]:
    """A non-empty list of distinct local paths; every one is checked before any is opened."""
    if isinstance(values, (str, bytes, os.PathLike)) or not isinstance(values, Sequence):
        raise ValueError(f"{what} must be a list of paths")
    paths = [_local(value, what) for value in values]
    if not paths:
        raise ValueError(f"{what} is empty")
    seen: set[str] = set()
    for path in paths:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            raise ValueError(f"{what} names {path.as_posix()} twice")
        seen.add(key)
    return paths


def _positive_int(value: object, what: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{what} must be an integer of at least {minimum}, not {value!r}")
    return value


def detect_format(path: str | os.PathLike[str]) -> str:
    """The layout of a CDX file: ``"cdxj"``, ``"cdx11"`` or ``"cdx9"``.

    Reads the first line that is not blank and does not start with ``" CDX"``
    (a header line); a name ending ``.gz`` is read through gzip. A line that
    matches ``^\\S+ [0-9]{14} \\{`` is CDXJ, a line of 11 space-separated fields
    is the 11-field CDX and one of 9 fields the 9-field CDX. Raises ValueError
    for a remote path, a file with no such line, a line of any other shape or a
    broken gzip stream, and FileNotFoundError for a missing file.
    """
    local = _local(path, "CDX path")
    name = local.as_posix()
    opener: Callable[..., Any] = gzip.open if local.name.endswith(".gz") else open
    try:
        with opener(local, "rb") as handle:
            for raw in handle:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if not line.strip() or line.startswith(" CDX"):
                    continue
                if _CDXJ_LINE_RE.match(line):
                    return "cdxj"
                fields = len(line.split(" "))
                if fields == 11:
                    return "cdx11"
                if fields == 9:
                    return "cdx9"
                raise ValueError(f"{name}: not a CDX line (it has {fields} fields)")
    except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
        raise ValueError(f"{name}: not a readable gzip file ({exc})") from exc
    raise ValueError(f"{name}: no CDX line found")


# ------------------------------------------------------------------ SQL files


def _parse_sql(text: str, name: str) -> dict[str, str]:
    """{block name: SQL} from the text of a SQL file of ``-- name: <key>`` blocks."""
    blocks: dict[str, list[str]] = {}
    current: str | None = None
    for number, line in enumerate(text.splitlines(), 1):
        found = _BLOCK_LINE_RE.fullmatch(line.rstrip())
        if found:
            key = found.group("key").strip()
            if not _BLOCK_KEY_RE.fullmatch(key):
                raise ValueError(f"{name} line {number}: bad block name {key!r}")
            if key in blocks:
                raise ValueError(f"{name} line {number}: duplicate block {key!r}")
            blocks[key] = []
            current = key
        elif current is None:
            if line.strip() and not line.lstrip().startswith("--"):
                raise ValueError(f"{name} line {number}: SQL before the first '-- name:' line")
        else:
            blocks[current].append(line)
    if not blocks:
        raise ValueError(f"{name} holds no '-- name:' block")
    parsed: dict[str, str] = {}
    for key, lines in blocks.items():
        statement = [line for line in lines if line.strip() and not line.lstrip().startswith("--")]
        if not statement:
            raise ValueError(f"{name}: block {key!r} is empty")
        parsed[key] = "\n".join(lines).strip()
    return parsed


def load_sql(name: str) -> dict[str, str]:
    """The named blocks of one of this package's SQL files, as {key: sql}.

    ``name`` is a file name in ``pastsearch/topicindex/sql/``, such as
    ``"census.sql"``. The file is UTF-8 and made of blocks, each starting with
    a line ``-- name: <key>``; only blank and comment lines may come before the
    first block. Comment lines inside a block are kept in its SQL. Raises
    ValueError for a name that is not such a file, a duplicate block name, a
    malformed block name or a block holding no SQL.
    """
    if not isinstance(name, str) or not _SQL_NAME_RE.fullmatch(name):
        raise ValueError(f"not a SQL file name: {name!r}")
    path = _SQL_DIR / name
    if not path.is_file():
        raise ValueError(f"no SQL file named {name!r}")
    return _parse_sql(path.read_text(encoding="utf-8"), name)


def _fill(sql: str, **values: str) -> str:
    """Put each value in place of its ``{{key}}`` placeholder; every placeholder must be filled."""
    for key, value in values.items():
        sql = sql.replace("{{" + key + "}}", value)
    left = _PLACEHOLDER_RE.search(sql)
    if left:
        raise RuntimeError(f"SQL placeholder {left.group(0)} was not filled")
    return sql


def _sql_literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _path_literal(path: Path) -> str:
    return _sql_literal(path.as_posix())


def _first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return text.splitlines()[0] if text else type(exc).__name__


def _create_cdx_view(
    con: duckdb.DuckDBPyConnection,
    paths: Sequence[Path],
    formats: dict[str, str],
    blocks: dict[str, str],
) -> None:
    """One view per CDX file in its own layout, joined into the view ``cdx``."""
    parts = []
    for index, path in enumerate(paths):
        view = f"cdx_part_{index}"
        layout = formats[path.as_posix()]
        con.execute(_fill(blocks[f"view_{layout}"], view=view, path=_path_literal(path)))
        parts.append(_fill(blocks["view_cdx_part"], view=view))
    con.execute(_fill(blocks["view_cdx"], union="\nUNION ALL\n".join(parts)))


def _formats(paths: Sequence[Path]) -> dict[str, str]:
    return {path.as_posix(): detect_format(path) for path in paths}


# ------------------------------------------------------------------ census


def census(
    cdx_paths: Sequence[str | os.PathLike[str]],
    *,
    engine: str = "duckdb",
    exact: bool = False,
    top_n: int = 20,
    threads: int = 1,
    perf_clock: Callable[[], float] = time.perf_counter,
) -> dict[str, Any]:
    """Count what local CDX files hold, without the network.

    Returns exactly these keys: ``files`` (the paths, POSIX style), ``formats``
    ({path: layout}), ``exact``, ``lines``, ``distinct_urlkeys``,
    ``distinct_hosts`` (the part of a urlkey before its first ``)``), ``years``
    ({"yyyy": lines}, only timestamps starting with four digits), ``status``
    ({code: lines}, a missing code counted under ``"-"``), ``mime_top`` and
    ``fanout_top`` ([[value, lines], ...], lines descending then value
    ascending, at most ``top_n``; fan-out is the number of lines a urlkey
    has), ``seconds`` (the ``perf_clock`` delta, rounded to 3 places),
    ``threads`` and ``lines_per_core_second`` (``lines / (seconds * threads)``
    rounded to 1 place, 0.0 when seconds is 0).

    With ``exact`` False the two distinct counts are HyperLogLog estimates
    (DuckDB's ``approx_count_distinct``, typically within a few percent);
    every other count is exact either way. Raises ValueError for an engine
    other than ``"duckdb"``, an empty or repeated path list, a remote path,
    ``top_n`` or ``threads`` below 1, or a file DuckDB cannot read.
    """
    if engine != "duckdb":
        raise ValueError(f"unknown engine {engine!r}; only 'duckdb' is supported")
    if not isinstance(exact, bool):
        raise ValueError(f"exact must be True or False, not {exact!r}")
    paths = _local_list(cdx_paths, "cdx_paths")
    top_n = _positive_int(top_n, "top_n")
    threads = _positive_int(threads, "threads")

    start = perf_clock()
    formats = _formats(paths)
    queries = load_sql("census.sql")
    shared = load_sql("join_to_cdx.sql")
    distinct = "count(DISTINCT " if exact else "approx_count_distinct("
    results: dict[str, list[tuple[Any, ...]]] = {}
    con = duckdb.connect(":memory:")
    try:
        con.execute(_fill(shared["set_threads"], threads=str(threads)))
        _create_cdx_view(con, paths, formats, shared)
        for key in _CENSUS_BLOCKS:
            sql = queries[key].replace("APPROX_DISTINCT(", distinct)
            params = [top_n] if key in _TOP_BLOCKS else []
            results[key] = con.execute(sql, params).fetchall()
    except _INPUT_ERRORS as exc:
        raise ValueError(f"census could not read the CDX files: {_first_line(exc)}") from exc
    finally:
        con.close()
    seconds = round(perf_clock() - start, 3)

    lines = int(results["lines"][0][0])
    per_core = round(lines / (seconds * threads), 1) if seconds else 0.0
    return {
        "files": [path.as_posix() for path in paths],
        "formats": formats,
        "exact": exact,
        "lines": lines,
        "distinct_urlkeys": int(results["distinct_urlkeys"][0][0]),
        "distinct_hosts": int(results["distinct_hosts"][0][0]),
        "years": {str(year): int(n) for year, n in results["years"]},
        "status": {str(code): int(n) for code, n in results["status"]},
        "mime_top": [[str(mime), int(n)] for mime, n in results["mime_top"]],
        "fanout_top": [[str(urlkey), int(n)] for urlkey, n in results["fanout_top"]],
        "seconds": seconds,
        "threads": threads,
        "lines_per_core_second": per_core,
    }


# ------------------------------------------------------------------ join


def _urlkeys_layout(path: Path) -> str:
    """``"parquet"`` (by its magic bytes) or ``"csv"`` (whose header must be ``url,urlkey``)."""
    with open(path, "rb") as handle:
        head = handle.read(len(_PARQUET_MAGIC))
    if head == _PARQUET_MAGIC:
        return "parquet"
    with open(path, encoding="utf-8-sig", newline="") as handle:
        header = handle.readline().rstrip("\r\n")
    if header != _URLKEYS_CSV_HEADER:
        raise ValueError(
            f"{path.as_posix()}: a urlkeys file is Parquet, or CSV with the header "
            f"{_URLKEYS_CSV_HEADER!r}"
        )
    return "csv"


def join_to_cdx(
    evidence_paths: Sequence[str | os.PathLike[str]],
    cdx_paths: Sequence[str | os.PathLike[str]],
    out_path: str | os.PathLike[str],
    *,
    urlkeys_path: str | os.PathLike[str] | None = None,
    resolution_source: str = "wayback",
    window_days: int = 365,
    threads: int = 1,
) -> dict[str, Any]:
    """Resolve evidence rows to CDX captures and write the resolution file (contract 4.2).

    ``evidence_paths`` are evidence Parquet files (contract 4.1; the caller
    expands globs) holding at least url, urlkey_guess, evidence_date and
    evidence_year. Each (url, evidence_year) is wanted once, dated by its
    earliest evidence_date at 00:00:00. Its urlkey is the evidence's
    urlkey_guess, or, with ``urlkeys_path``, the urlkey that file gives the URL
    (Parquet, or CSV with the header ``url,urlkey``).

    A capture is a CDX line with a 2xx status, a ``text/html`` MIME type
    (parameters ignored), a real 14-digit timestamp and a digest. The chosen
    capture is the one nearest the evidence day, in absolute seconds, among
    the captures of the URL's urlkey in the evidence year; when that year has
    none, among those within ``window_days`` days, inclusive; otherwise the
    URL-year has no row. Ties go to the earlier timestamp, then the smaller
    digest. ``first_ts`` is the earliest capture with the same urlkey and
    digest.

    Writes ``out_path`` (Parquet: url, evidence_year, urlkey, capture_ts,
    digest, first_ts; one row per URL-year, ordered by url then
    evidence_year; metadata pastsearch_resolution_schema "1",
    resolution_source and key, "urlkey_guess" or "urlkeys_file"), atomically.
    Returns {"wanted", "resolved", "resolved_fraction" (4 places, 0.0 when
    nothing is wanted), "out", "resolution_source", "key"}.

    Raises ValueError for a resolution_source not matching ``^[a-z][a-z0-9_]*$``,
    a negative window_days, threads below 1, an empty or repeated path list, a
    remote path, a urlkeys file of another shape, or a file DuckDB cannot read
    (an evidence file lacking a needed column included).
    """
    if not isinstance(resolution_source, str) or not _SOURCE_RE.fullmatch(resolution_source):
        raise ValueError(f"resolution_source must match ^[a-z][a-z0-9_]*$: {resolution_source!r}")
    window_days = _positive_int(window_days, "window_days", minimum=0)
    threads = _positive_int(threads, "threads")
    evidence = _local_list(evidence_paths, "evidence_paths")
    cdx = _local_list(cdx_paths, "cdx_paths")
    out = _local(out_path, "out_path")
    urlkeys = None if urlkeys_path is None else _local(urlkeys_path, "urlkeys_path")

    formats = _formats(cdx)
    layout = None if urlkeys is None else _urlkeys_layout(urlkeys)
    key = "urlkey_guess" if urlkeys is None else "urlkeys_file"
    blocks = load_sql("join_to_cdx.sql")

    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f"{out.name}.tmp-{os.getpid()}")
    con = duckdb.connect(":memory:")
    try:
        con.execute(_fill(blocks["set_threads"], threads=str(threads)))
        _create_cdx_view(con, cdx, formats, blocks)
        con.execute(blocks["load_evidence"], [[path.as_posix() for path in evidence]])
        con.execute(blocks["wanted"])
        if urlkeys is None:
            con.execute(blocks["urlkeys_from_evidence"])
        elif layout == "parquet":
            described = con.execute(blocks["urlkeys_parquet_columns"], [urlkeys.as_posix()])
            columns = {column[0] for column in described.description or ()}
            if not {"url", "urlkey"} <= columns:
                raise ValueError(f"{urlkeys.as_posix()}: a urlkeys file needs url and urlkey")
            con.execute(blocks["urlkeys_from_parquet"], [urlkeys.as_posix()])
        else:
            con.execute(blocks["urlkeys_from_csv"], [urlkeys.as_posix()])
        con.execute(blocks["captures"])
        con.execute(blocks["resolve"], [window_days * 86400])
        wanted = int(con.execute(blocks["count_wanted"]).fetchall()[0][0])
        resolved = int(con.execute(blocks["count_resolved"]).fetchall()[0][0])
        con.execute(
            _fill(
                blocks["write_resolutions"],
                out=_path_literal(tmp),
                source=_sql_literal(resolution_source),
                key=_sql_literal(key),
            )
        )
        con.close()
        os.replace(tmp, out)
    except _INPUT_ERRORS as exc:
        tmp.unlink(missing_ok=True)
        raise ValueError(f"join_to_cdx could not read its inputs: {_first_line(exc)}") from exc
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        con.close()

    return {
        "wanted": wanted,
        "resolved": resolved,
        "resolved_fraction": round(resolved / wanted, 4) if wanted else 0.0,
        "out": out.as_posix(),
        "resolution_source": resolution_source,
        "key": key,
    }


# ------------------------------------------------------------------ command line


def _json_document(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def _census_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pastsearch.topicindex.census",
        description="Count what local CDX files hold. Use 'join' as the first word to resolve "
        "evidence rows to captures instead.",
    )
    parser.add_argument("--exact", action="store_true", help="exact distinct counts")
    parser.add_argument("--top", type=int, default=20, help="length of the top lists")
    parser.add_argument("--threads", type=int, default=1, help="DuckDB threads")
    parser.add_argument("files", nargs="+", metavar="FILE", help="local CDX files")
    return parser


def _join_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pastsearch.topicindex.census join",
        description="Resolve evidence rows to the nearest 2xx text/html capture in local CDX "
        "files and write a resolution file.",
    )
    parser.add_argument("--evidence", nargs="+", required=True, metavar="FILE")
    parser.add_argument("--cdx", nargs="+", required=True, metavar="FILE")
    parser.add_argument("--out", required=True, metavar="PATH")
    parser.add_argument("--urlkeys", default=None, metavar="PATH")
    parser.add_argument("--source", default="wayback", metavar="ID")
    parser.add_argument("--window-days", type=int, default=365, metavar="N")
    parser.add_argument("--threads", type=int, default=1, metavar="N")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the census, or the join when the first argument is ``join``; returns the exit code.

    Prints the result as a JSON document on stdout and returns 0. A ValueError
    or OSError prints its message on stderr and returns 2, as does a usage
    error (argparse prints the usage); ``--help`` returns 0.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if args[:1] == ["join"]:
            options = _join_parser().parse_args(args[1:])
            result = join_to_cdx(
                options.evidence,
                options.cdx,
                options.out,
                urlkeys_path=options.urlkeys,
                resolution_source=options.source,
                window_days=options.window_days,
                threads=options.threads,
            )
        else:
            options = _census_parser().parse_args(args)
            result = census(
                options.files, exact=options.exact, top_n=options.top, threads=options.threads
            )
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    except (ValueError, OSError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    sys.stdout.write(_json_document(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
