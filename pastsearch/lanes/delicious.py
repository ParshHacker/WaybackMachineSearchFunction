"""The Delicious lane: who bookmarked what, when, from the SocialBM0311 dump (local mode only).

The dump (Delicious, 2003 to March 2011) is one bookmark per line, fields
separated by tabs (research/BRIEF_CORRECTIONS.md):

====  ================================================================
0     an md5 of the URL (ignored)
1     the user id (used only to de-duplicate during ingest, never stored)
2     the URL (``http://`` or ``https://``, else the row is bad)
3     Unix seconds, UTC, rounded to the day (a whole number, else bad)
4...  the tags, one per tab-separated field (``fields[4:]``)
====  ================================================================

``ingest`` reads such files with DuckDB, line by line as one column, and
writes ``bookmarks/year=YYYY/*.parquet`` (columns ``url, url_key, host, ts,
tags``) and ``manifest.json`` under ``cfg.delicious_root``. Each stored row is
one person's first bookmark of a URL, with no identity attached: the user id
de-duplicates ``(user, url_key)`` across all files, keeping the earliest
bookmark, and is then dropped. So the number of rows for a URL in a window is
the number of distinct people whose first bookmark of it falls in the
window, which is what a hit's ``evidence_count`` means.

``DeliciousLane`` searches those files for a question's words as tags in a
window. A bookmark shows only that a page existed and what someone called it
then, never what it said: the hit's page has no capture (period label ``U``),
and its date is the bookmark's (``evidence_basis="bookmark"``). The licence is
research-only, so the lane runs in local mode only (``lanes.build`` refuses it
in shared mode) and nothing derived from it is exported.

This module must never make a request, never write a user id anywhere (the
output files, the manifest, a log line or an error message), never put an
``author_*`` tag or any other person identifier into a hit, and never keep a
DuckDB connection open between calls.

Not measured: ingest time and memory on the full 42 GB dump (340 million
lines), and query time on its 340 million rows. DuckDB spills to a folder
inside the temporary ingest folder.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import time
import unicodedata
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb

from pastsearch.config import Config
from pastsearch.lanes import (
    MAX_LANE_LIMIT,
    REASON_DISABLED,
    REASON_NOT_INGESTED,
    LaneResult,
    Window,
    check_search_args,
)
from pastsearch.models import Hit, Page, date_basis_for
from pastsearch.util import DateLike, host_of, to_iso, url_key

if TYPE_CHECKING:
    from pastsearch.app import App

__all__ = [
    "BOOKMARKS_DIR",
    "MANIFEST_NAME",
    "MANIFEST_SCHEMA",
    "MAX_TOKENS",
    "POPULATION_NOTE",
    "REASON_UNREADABLE",
    "TOP_TAGS",
    "DeliciousLane",
    "ingest",
    "normalise_tag",
    "query_tokens",
]

log = logging.getLogger("pastsearch")

# The output layout under cfg.delicious_root.
BOOKMARKS_DIR = "bookmarks"
MANIFEST_NAME = "manifest.json"
MANIFEST_SCHEMA = 1

# At most this many query words are looked up as tags.
MAX_TOKENS = 10
# A hit carries at most this many of its URL's tags; co_tagged compares this many.
TOP_TAGS = 5
# co_tagged: a URL must share at least this many of the given URL's top tags.
CO_TAG_MIN_SHARED = 2

# The note every searched result carries (DESIGN invariant 8: who the evidence speaks for).
POPULATION_NOTE: tuple[str, str] = (
    "population",
    "Delicious bookmarkers of the time, not the general public",
)
# The reason of an "error" result when the ingested files cannot be read.
REASON_UNREADABLE = "the Delicious data could not be read"

# A temporary ingest folder inside delicious_root: <prefix><random hex>.
_TMP_PREFIX = ".ingest-"
# Unix seconds of 2100-01-01T00:00:00Z; a later bookmark time is malformed.
_TS_MAX = 4_102_444_800
# A tag that names a person by value (as in Algolia's HN "_tags"); never put in a hit.
_PERSON_TAG_RE = re.compile(r"author_", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[0-9a-z]+")
_SCHEME_RE = re.compile(r"https?://", re.IGNORECASE)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# Rows fetched from DuckDB per round trip when Python has to look at every one.
_BATCH = 50_000

# Errors that mean the ingested files cannot be read (a missing or corrupt file).
_READ_ERRORS: tuple[type[BaseException], ...] = (
    duckdb.IOException,
    duckdb.InvalidInputException,
    OSError,
)


# ------------------------------------------------------------------- helpers


def normalise_tag(tag: str) -> str:
    """A tag as it is stored: NFKC-normalised, lower-cased, stripped ("" means none)."""
    return unicodedata.normalize("NFKC", tag).lower().strip()


def query_tokens(query: str) -> list[str]:
    """The words of ``query`` the lane looks up as tags: ``[0-9a-z]+`` runs after NFKC and lower-casing.

    De-duplicated with their order kept, at most ``MAX_TOKENS``. ``ValueError``
    when ``query`` is not text.
    """
    if not isinstance(query, str):
        raise ValueError(f"the query must be text, got {type(query).__name__}")
    tokens: list[str] = []
    for token in _TOKEN_RE.findall(unicodedata.normalize("NFKC", query).lower()):
        if token not in tokens:
            tokens.append(token)
            if len(tokens) == MAX_TOKENS:
                break
    return tokens


def _epoch_iso(seconds: int) -> str | None:
    """ISO-8601 UTC text of whole Unix seconds (section 3.1: never ``to_iso(seconds)``)."""
    try:
        return to_iso(_EPOCH + timedelta(seconds=int(seconds)))
    except (OverflowError, ValueError):
        return None


def _sql_str(text: str) -> str:
    """``text`` as a SQL string literal (file paths only; values go in as parameters)."""
    return "'" + text.replace("'", "''") + "'"


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def _read_manifest(root: Path) -> dict[str, Any] | None:
    """The ingest manifest under ``root``; None when it is missing, unreadable or of another schema."""
    try:
        data = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != MANIFEST_SCHEMA:
        return None
    return data


def _parquet_files(root: Path) -> list[str]:
    """Every bookmark file under ``root``, as POSIX text, sorted (no glob is handed to DuckDB)."""
    folder = root / BOOKMARKS_DIR
    if not folder.is_dir():
        return []
    return sorted(path.as_posix() for path in folder.glob("year=*/*.parquet") if path.is_file())


def _top_tags(counts: list[tuple[str, int]], n: int = TOP_TAGS) -> list[str]:
    """The ``n`` most frequent tags (ties alphabetical), never a tag that names a person."""
    ranked = sorted(counts, key=lambda pair: (-pair[1], pair[0]))
    return [tag for tag, _ in ranked if not _PERSON_TAG_RE.match(tag)][:n]


_YEAR_FOLDER_RE = re.compile(r"/year=(-?[0-9]{1,6})/[^/]+$")


def _in_years(files: list[str], first: int | None, last: int | None) -> list[str]:
    """The files whose own ``year=YYYY`` folder lies in ``first..last`` (None: open).

    Only the folder a file sits in is read, never a folder further up the
    path. A file whose folder names no year is kept; ``ts`` decides its rows.
    """
    kept: list[str] = []
    for name in files:
        found = _YEAR_FOLDER_RE.search(name)
        year = int(found.group(1)) if found else None
        if year is not None and (
            (first is not None and year < first) or (last is not None and year > last)
        ):
            continue
        kept.append(name)
    return kept


def _bookmarks(files: list[str], window: Window) -> tuple[str, dict[str, Any]]:
    """A FROM-WHERE source of the bookmark rows inside ``window``, and its parameters.

    The year folders prune files here, in Python; ``ts`` (Unix seconds)
    decides. The files are read with ``hive_partitioning = false``: with it
    on, DuckDB reads every ``name=value`` folder anywhere in a path as a
    column, so a data root under a folder named like ``url=x`` or ``ts=1``
    would replace that column of every row. When no file is in the window's
    years one file is still read (DuckDB refuses an empty list) and ``ts``
    leaves none of its rows.
    """
    where = ["true"]
    params: dict[str, Any] = {}
    first = last = None
    start, end = window.epoch()
    if start is not None and window.start is not None:
        where.append("ts >= $t0")
        params.update(t0=start)
        first = window.start.year
    if end is not None and window.end is not None:
        where.append("ts <= $t1")
        params.update(t1=end)
        last = window.end.year
    params["files"] = _in_years(files, first, last) or files[:1]
    source = "read_parquet($files::VARCHAR[], hive_partitioning = false) WHERE " + " AND ".join(
        where
    )
    return source, params


# -------------------------------------------------------------------- ingest


def _input_files(paths: object) -> list[Path]:
    """The input files, checked; ``ValueError`` names an input by its position, never its path."""
    if isinstance(paths, str | bytes | os.PathLike) or not isinstance(paths, Sequence):
        raise ValueError("paths must be a list of Delicious files, not a single path")
    files: list[Path] = []
    for number, item in enumerate(paths, start=1):
        if not isinstance(item, str | os.PathLike) or not str(os.fspath(item)).strip():
            raise ValueError(f"input {number} is not a path")
        path = Path(os.fspath(item))
        if not path.is_file():
            raise ValueError(f"input {number} is not a file")
        files.append(path)
    if not files:
        raise ValueError("no Delicious files were given")
    return files


def _reader(files: list[Path]) -> str:
    """A read_csv call giving each physical line of ``files`` as one VARCHAR column ``line``.

    The delimiter is chr(1), which no line holds, and quoting is off, so a
    line comes back whole. A line that is not UTF-8 (or too long) is skipped
    by the reader and listed in the ``ps_rejects`` table. With ``strict_mode``
    off a CR ends a line too, so a CRLF file yields an empty line after each
    row; empty lines are dropped by the caller.
    """
    listed = ", ".join(_sql_str(path.resolve().as_posix()) for path in files)
    options = ", ".join(
        [
            "columns = {'line': 'VARCHAR'}",
            "header = false",
            "auto_detect = false",
            "delim = chr(1)",
            "quote = ''",
            "escape = ''",
            r"new_line = '\n'",
            "strict_mode = false",
            "ignore_errors = true",
            "store_rejects = true",
            "rejects_table = 'ps_rejects'",
            "rejects_scan = 'ps_reject_scans'",
            "hive_partitioning = false",
        ]
    )
    return f"read_csv([{listed}], {options})"


def _write_ndjson(
    con: duckdb.DuckDBPyConnection,
    query: str,
    path: Path,
    row: Callable[[str], dict[str, str]],
) -> None:
    """Run ``query`` (one VARCHAR column) and write ``row(value)`` for each result as JSON lines.

    DuckDB in this build cannot call Python functions from SQL (that needs
    numpy), so the two Python-only steps (``util.url_key`` and NFKC) run here,
    once per distinct value, and DuckDB reads the answers back.
    """
    cursor = con.execute(query)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        while batch := cursor.fetchmany(_BATCH):
            for (value,) in batch:
                handle.write(json.dumps(row(value)) + "\n")


def _read_ndjson(path: Path, columns: Sequence[str]) -> str:
    spec = ", ".join(f"{name}: 'VARCHAR'" for name in columns)
    return (
        f"read_json({_sql_str(path.resolve().as_posix())}, "
        f"format = 'newline_delimited', columns = {{{spec}}}, hive_partitioning = false)"
    )


def _count(con: duckdb.DuckDBPyConnection, query: str) -> int:
    row = con.execute(query).fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def _rejected_lines(con: duckdb.DuckDBPyConnection) -> int:
    """Lines the CSV reader skipped (not UTF-8, too long), each counted once."""
    try:
        return _count(
            con, "SELECT count(*) FROM (SELECT DISTINCT scan_id, file_id, line FROM ps_rejects)"
        )
    except duckdb.CatalogException:  # no table: nothing was rejected
        return 0


def _build(files: list[Path], work: Path) -> dict[str, Any]:
    """Read ``files`` and write ``work/bookmarks``; return the counts and the time range.

    Only ``work`` is written. The user id lives only inside this DuckDB
    connection (in memory, spilling to ``work/spill``) and is dropped before
    anything is written.
    """
    spill = work / "spill"
    spill.mkdir()
    con = duckdb.connect(
        config={"temp_directory": spill.as_posix(), "preserve_insertion_order": False}
    )
    try:
        con.execute(
            "CREATE TABLE lines AS SELECT string_split(rtrim(line, chr(13)), chr(9)) AS f "
            f"FROM {_reader(files)} "
            "WHERE line IS NOT NULL AND rtrim(line, chr(13)) <> ''"
        )
        rows_read = _count(con, "SELECT count(*) FROM lines") + _rejected_lines(con)
        # The time is checked as digits: TRY_CAST('1.5' AS BIGINT) rounds instead of failing.
        con.execute(
            "CREATE TABLE valid AS "
            "SELECT row_number() OVER () AS rid, f[2] AS uid, f[3] AS url, "
            "TRY_CAST(f[4] AS BIGINT) AS ts, f[5:] AS raw_tags FROM lines "
            "WHERE len(f) >= 4 AND f[2] <> '' "
            "AND regexp_matches(f[3], '^[Hh][Tt][Tt][Pp][Ss]?://') "
            "AND regexp_full_match(f[4], '[0-9]{1,11}') "
            f"AND TRY_CAST(f[4] AS BIGINT) < {_TS_MAX}"
        )
        con.execute("DROP TABLE lines")

        urls_file = work / "urls.ndjson"
        _write_ndjson(
            con,
            "SELECT DISTINCT url FROM valid",
            urls_file,
            lambda url: {"url": url, "url_key": url_key(url), "host": host_of(url)},
        )
        con.execute(
            "CREATE TABLE url_keys AS SELECT * FROM "
            + _read_ndjson(urls_file, ("url", "url_key", "host"))
        )
        # Printable ASCII tags are normalised in SQL (NFKC leaves them alone); the rest in Python.
        tags_file = work / "tags.ndjson"
        _write_ndjson(
            con,
            "SELECT DISTINCT t FROM (SELECT unnest(raw_tags) AS t FROM valid) "
            "WHERE NOT regexp_full_match(t, '[ -~]*')",
            tags_file,
            lambda tag: {"raw": tag, "norm": normalise_tag(tag)},
        )
        con.execute(
            "CREATE TABLE tag_norms AS SELECT * FROM " + _read_ndjson(tags_file, ("raw", "norm"))
        )
        con.execute(
            "CREATE TABLE row_tags AS "
            "SELECT rid, list_sort(list_distinct(list(tag))) AS tags FROM ("
            "  SELECT x.rid, CASE WHEN regexp_full_match(x.t, '[ -~]*') "
            "         THEN trim(lower(x.t)) ELSE n.norm END AS tag"
            "  FROM (SELECT rid, unnest(raw_tags) AS t FROM valid) AS x"
            "  LEFT JOIN tag_norms AS n ON n.raw = x.t"
            ") WHERE tag IS NOT NULL AND tag <> '' GROUP BY rid"
        )
        rows_keyed = _count(
            con,
            "SELECT count(*) FROM valid AS v JOIN url_keys AS k ON k.url = v.url "
            "WHERE k.url_key <> ''",
        )
        # One row per (person, url_key): the earliest bookmark (ties: the smaller URL, then tags).
        con.execute(
            "CREATE TABLE kept AS "
            "SELECT k.url_key AS url_key, min(struct_pack(ts := v.ts, url := v.url, "
            "  host := k.host, tags := coalesce(r.tags, []::VARCHAR[]))) AS b "
            "FROM valid AS v JOIN url_keys AS k ON k.url = v.url "
            "LEFT JOIN row_tags AS r ON r.rid = v.rid "
            "WHERE k.url_key <> '' GROUP BY v.uid, k.url_key"
        )
        for table in ("valid", "row_tags", "tag_norms", "url_keys"):
            con.execute(f"DROP TABLE {table}")  # the user id is gone from here on
        rows_kept, urls, min_ts, max_ts = con.execute(
            "SELECT count(*), count(DISTINCT url_key), min(b.ts), max(b.ts) FROM kept"
        ).fetchall()[0]
        out = work / BOOKMARKS_DIR
        con.execute(
            "COPY (SELECT b.url AS url, url_key, b.host AS host, b.ts AS ts, b.tags AS tags, "
            "year(make_timestamp(b.ts * 1000000)) AS year FROM kept) "
            f"TO {_sql_str(out.resolve().as_posix())} "
            "(FORMAT parquet, PARTITION_BY (year), COMPRESSION zstd)"
        )
        out.mkdir(exist_ok=True)  # no rows: an empty folder
    finally:
        con.close()
    rows_kept = int(rows_kept)
    return {
        "rows_read": rows_read,
        "rows_kept": rows_kept,
        "bad_rows": rows_read - rows_keyed,
        "duplicates": rows_keyed - rows_kept,
        "urls": int(urls),
        "min_ts": None if min_ts is None else _epoch_iso(int(min_ts)),
        "max_ts": None if max_ts is None else _epoch_iso(int(max_ts)),
    }


def _swap_in(root: Path, work: Path) -> None:
    """Move ``work``'s bookmarks and manifest into ``root``; on failure put the old ones back.

    The old manifest leaves first and the new one arrives last, so a search
    running meanwhile sees either the old data, no data, or the new data.
    """
    previous = work / "previous"
    previous.mkdir()
    for name in (MANIFEST_NAME, BOOKMARKS_DIR):
        if (root / name).exists():
            os.replace(root / name, previous / name)
    try:
        os.replace(work / BOOKMARKS_DIR, root / BOOKMARKS_DIR)
        os.replace(work / MANIFEST_NAME, root / MANIFEST_NAME)
    except BaseException:
        for name in (MANIFEST_NAME, BOOKMARKS_DIR):
            if not (previous / name).exists():
                continue
            if (root / name).exists():
                _remove(root / name)
            os.replace(previous / name, root / name)
        raise


def ingest(
    cfg: Config,
    paths: Sequence[str | os.PathLike[str]],
    *,
    wall_clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Read Delicious files (the tab format above) into ``cfg.delicious_root``; return the report.

    Every line is read; a bad row is counted and never stops the ingest. A
    row is bad when it has fewer than 4 fields, an empty user id (it could
    not be told apart from another person's), a URL that is not
    ``http(s)://`` with a host, or a time that is not whole Unix seconds
    before 2100; a line the reader cannot decode (not UTF-8) is bad too.
    Blank lines are not rows. Tags are NFKC-normalised, lower-cased and
    stripped; empty ones are dropped and duplicates within a row removed. A
    row with no tags is kept. Rows are de-duplicated on ``(user id,
    util.url_key(url))`` across all files, keeping the earliest bookmark;
    the user id is then dropped and written nowhere.

    Writes ``bookmarks/year=YYYY/*.parquet`` (``url, url_key, host, ts``
    Unix seconds, ``tags``) and ``manifest.json`` (``schema, rows, urls,
    min_ts, max_ts, files`` (base names), ``ingested_at`` from
    ``wall_clock``). The new data is built in a temporary folder inside
    ``cfg.delicious_root`` and moved into place at the end, replacing the
    previous ingest; a failed ingest leaves the previous data whole and
    removes its temporary folder. Nothing else under ``cfg.delicious_root``
    is touched, except temporary folders a crashed ingest left behind. Run
    one ingest at a time.

    Returns ``{"files", "rows_read", "rows_kept", "bad_rows", "duplicates",
    "urls", "min_ts", "max_ts"}`` (ISO times, None when no row was kept).
    Raises ``ValueError`` for an empty ``paths``, a single path not in a
    list, or an input that is not a file (named by its position, never its
    path); ``OSError`` passes through. Makes no request.
    """
    files = _input_files(paths)
    root = Path(cfg.delicious_root)
    root.mkdir(parents=True, exist_ok=True)
    for stale in root.glob(_TMP_PREFIX + "*"):
        _remove(stale)  # left by an ingest that was killed
    work = root / (_TMP_PREFIX + secrets.token_hex(8))
    work.mkdir()
    try:
        counts = _build(files, work)
        manifest = {
            "schema": MANIFEST_SCHEMA,
            "rows": counts["rows_kept"],
            "urls": counts["urls"],
            "min_ts": counts["min_ts"],
            "max_ts": counts["max_ts"],
            "files": [path.name for path in files],
            "ingested_at": _epoch_iso(int(wall_clock())),
        }
        (work / MANIFEST_NAME).write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        _swap_in(root, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return {"files": len(files), **counts}


# ---------------------------------------------------------------------- lane


class DeliciousLane:
    """The ``delicious`` search lane (source id ``delicious``; not remote; local mode only).

    Built with the app (``DeliciousLane(app)``); the constructor only keeps
    it. Each ``search`` or ``co_tagged`` opens its own in-memory DuckDB
    connection over the ingested files and closes it before returning.
    """

    name = "delicious"
    source_id = "delicious"
    remote = False

    def __init__(self, app: App) -> None:
        """Keep ``app``; nothing is read or opened here."""
        self._app = app

    def available(self, app: App) -> tuple[bool, str]:
        """``(False, REASON_DISABLED)`` when ``cfg.enable_delicious`` is off;
        ``(False, REASON_NOT_INGESTED)`` when ``delicious_root`` holds no readable
        manifest of this schema; else ``(True, "")``. Never raises for the files' content.
        """
        if not app.cfg.enable_delicious:
            return False, REASON_DISABLED
        if _read_manifest(Path(app.cfg.delicious_root)) is None:
            return False, REASON_NOT_INGESTED
        return True, ""

    def _ready_files(self) -> tuple[list[str] | None, LaneResult | None]:
        """The bookmark files when the lane can run, else the result that says why not."""
        ok, why = self.available(self._app)
        if not ok:
            status = "not_ingested" if why == REASON_NOT_INGESTED else "not_enabled"
            return None, LaneResult([], status, why)
        return _parquet_files(Path(self._app.cfg.delicious_root)), None

    def search(self, query: str, date_from: DateLike, date_to: DateLike, limit: int) -> LaneResult:
        """URLs bookmarked in the window with a tag equal to one of the query's words.

        ``ValueError`` for a query that is empty after strip or over 500
        characters, a ``limit`` outside 1..500 or a bad window
        (``lanes.check_search_args``). The words are ``query_tokens(query)``;
        none gives a ``searched`` result with no hits. The bookmark rows
        whose ``ts`` is in the window and whose tags hold a word are grouped
        by ``url_key``; each group gives ``Hit(page=Page(url, host_of(url),
        source="delicious", date_basis="bookmark", n_users=users),
        lane="delicious", score=matched + users / (users + 10),
        evidence_date=<earliest bookmark, ISO>, evidence_basis="bookmark",
        evidence_count=users, extra={"tags": <the group's 5 most frequent tags,
        ties alphabetical, never an author_* tag>})``, where ``users`` is the
        group's row count (distinct people whose first bookmark is in the
        window), ``matched`` the number of distinct words among its tags and
        ``url`` the smallest URL of the group. Ordered by ``matched`` then
        ``users`` (both descending), then ``url_key``; at most ``limit``. A
        ``searched`` result carries ``POPULATION_NOTE`` and the window's
        pair of dates.

        Turned off or not ingested: ``not_enabled`` or ``not_ingested`` with
        the reason, nothing read. Files that cannot be read: ``error`` with
        ``REASON_UNREADABLE``. Never makes a request.
        """
        text, window, count = check_search_args(query, date_from, date_to, limit)
        bounds = window.to_dict()
        pair = (bounds["from"], bounds["to"])
        files, refused = self._ready_files()
        if refused is not None:
            refused.window = pair
            return refused
        tokens = query_tokens(text)
        if not tokens or not files:
            return LaneResult([], "searched", window=pair, notes=[POPULATION_NOTE])
        source, params = _bookmarks(files, window)
        params.update(tokens=tokens)
        matching = f"SELECT url_key, url, ts, tags FROM {source} AND list_has_any(tags, $tokens)"
        try:
            with duckdb.connect() as con:
                groups = con.execute(
                    "SELECT url_key, min(url) AS url, count(*) AS users, min(ts) AS first_ts, "
                    "len(list_distinct(list_intersect(flatten(list(tags)), $tokens))) AS matched "
                    f"FROM ({matching}) GROUP BY url_key "
                    "ORDER BY matched DESC, users DESC, url_key ASC LIMIT $limit",
                    {**params, "limit": count},
                ).fetchall()
                counts: dict[str, list[tuple[str, int]]] = {key: [] for key, *_ in groups}
                if groups:
                    rows = con.execute(
                        "SELECT url_key, tag, count(*) FROM ("
                        f"  SELECT url_key, unnest(tags) AS tag FROM ({matching})"
                        "  WHERE list_contains($keys, url_key)"
                        ") GROUP BY url_key, tag",
                        {**params, "keys": list(counts)},
                    ).fetchall()
                    for key, tag, n in rows:
                        counts[key].append((tag, int(n)))
        except _READ_ERRORS:
            log.warning("pastsearch: the Delicious files could not be read")
            return LaneResult([], "error", REASON_UNREADABLE, window=pair)
        hits = [self._hit(*group, counts[group[0]]) for group in groups]
        return LaneResult(hits, "searched", window=pair, notes=[POPULATION_NOTE])

    @staticmethod
    def _hit(
        key: str, url: str, users: int, first_ts: int, matched: int, tags: list[tuple[str, int]]
    ) -> Hit:
        users, matched = int(users), int(matched)
        page = Page(
            url,
            host_of(url),
            source="delicious",
            date_basis=date_basis_for(None, None, bookmark=True),
            n_users=users,
        )
        return Hit(
            page=page,
            lane="delicious",
            score=matched + users / (users + 10),
            evidence_date=_epoch_iso(int(first_ts)),
            evidence_basis="bookmark",
            evidence_count=users,
            extra={"tags": _top_tags(tags)},
        )

    def co_tagged(
        self, url: str, date_from: DateLike, date_to: DateLike, limit: int = 10
    ) -> list[str]:
        """URLs that share at least 2 of ``url``'s 5 most frequent tags in the window.

        ``url``'s tags are counted over its bookmark rows in the window (ties
        alphabetical, never an ``author_*`` tag); fewer than 2 gives ``[]``.
        Other URLs (by ``url_key``) are ordered by the number of those tags
        they carry in the window, descending, then by ``url_key``; at most
        ``limit``, each as the smallest URL of its group. ``[]`` when the lane
        is turned off or not ingested, and when the files cannot be read.

        ``ValueError`` for a ``url`` that is not ``http(s)://`` with a host, a
        ``limit`` outside 1..500 or a bad window. Never makes a request.
        """
        if not isinstance(url, str) or not _SCHEME_RE.match(url.strip()) or not url_key(url):
            raise ValueError("url must be an http(s) address with a host")
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= MAX_LANE_LIMIT
        ):
            raise ValueError(f"limit must be a whole number from 1 to {MAX_LANE_LIMIT}")
        window = Window.of(date_from, date_to)
        files, refused = self._ready_files()
        if refused is not None or not files:
            return []
        source, params = _bookmarks(files, window)
        key = url_key(url)
        try:
            with duckdb.connect() as con:
                own = con.execute(
                    "SELECT tag, count(*) FROM ("
                    f"  SELECT unnest(tags) AS tag FROM {source} AND url_key = $key"
                    ") GROUP BY tag",
                    {**params, "key": key},
                ).fetchall()
                top = _top_tags([(tag, int(n)) for tag, n in own])
                if len(top) < CO_TAG_MIN_SHARED:
                    return []
                rows = con.execute(
                    "SELECT min(url) AS url, url_key, "
                    "len(list_distinct(list_intersect(flatten(list(tags)), $top))) AS shared "
                    f"FROM {source} AND url_key <> $key AND list_has_any(tags, $top) "
                    "GROUP BY url_key HAVING shared >= $least "
                    "ORDER BY shared DESC, url_key ASC LIMIT $limit",
                    {**params, "key": key, "top": top, "least": CO_TAG_MIN_SHARED, "limit": limit},
                ).fetchall()
        except _READ_ERRORS:
            log.warning("pastsearch: the Delicious files could not be read")
            return []
        return [str(found) for found, _, _ in rows]
