"""The CDXJ join projection of the topic index: sorted lines in gzip blocks, with a block index.

Resolved evidence rows (rows whose capture an archive's CDX confirmed) are
written as CDXJ lines, ``<urlkey> <14-digit timestamp> <JSON fields>``, sorted
as Python strings. For these lines that is byte order, the order ``LC_ALL=C
sort`` gives and CDX servers expect. The lines go into ``<name>.cdxj.gz`` as
concatenated gzip members of up to ``LINES_PER_BLOCK`` lines each, so any
block can be read and decompressed alone. ``<name>.idx`` holds one line per
member (its first key, the shard name, the byte offset, the byte length and
the block number) and ``<name>.loc`` names the data file, in the layout of a
ZipNum cluster. ``CdxjIndex`` looks a urlkey up through the index, reading only
the blocks that can hold it.

[M] ZipNum compatibility of the idx and loc layouts with pywb is not checked.

This module must never:

- write a timestamp that is not exactly 14 digits (a ``-`` sorts before the
  digits and CDXJ readers expect a timestamp there);
- write a urlkey that holds whitespace or a control character, because the
  line format and the block search both rely on a urlkey ending at the first
  space;
- write a line that is not sorted, or the same line twice;
- read more of the data file than the blocks a lookup needs.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import unicodedata
import zlib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pastsearch import util
from pastsearch.util import DateLike

__all__ = [
    "LINES_PER_BLOCK",
    "CdxjIndex",
    "CdxjRecord",
    "CdxjWriteReport",
    "cdxj_line",
    "parse_cdxj_line",
    "write_cdxj",
]

# Lines per gzip member: the block size of the Archive's CDX server, pywb and Common Crawl.
LINES_PER_BLOCK: int = 3000

_TS14_RE = re.compile(r"[0-9]{14}")
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-]*")
_GZIP_EXT = ".cdxj.gz"
_IDX_EXT = ".idx"
_LOC_EXT = ".loc"


@dataclass(frozen=True)
class CdxjRecord:
    """One CDXJ line, read back: the urlkey, the 14-digit timestamp and the JSON fields."""

    urlkey: str
    timestamp: str
    fields: dict[str, Any]


@dataclass(frozen=True)
class CdxjWriteReport:
    """What ``write_cdxj`` wrote.

    ``lines`` counts distinct lines written, ``blocks`` the gzip members, and
    ``files`` holds the names of the three files written, sorted.
    """

    lines: int
    blocks: int
    files: tuple[str, ...]


# --------------------------------------------------------------------- lines


def _check_urlkey(urlkey: object) -> str:
    if not isinstance(urlkey, str) or not urlkey:
        raise ValueError("a CDXJ urlkey must be non-empty text")
    for char in urlkey:
        if char.isspace() or unicodedata.category(char) in ("Cc", "Cs"):
            raise ValueError("a CDXJ urlkey must not hold whitespace or control characters")
    return urlkey


def _check_ts14(timestamp: object) -> str:
    if not isinstance(timestamp, str) or not _TS14_RE.fullmatch(timestamp):
        raise ValueError("a CDXJ timestamp must be exactly 14 digits")
    return timestamp


def cdxj_line(urlkey: str, timestamp: str, fields: Mapping[str, Any]) -> str:
    """One CDXJ line, without a newline: ``<urlkey> <timestamp> <JSON>``.

    The JSON is ``json.dumps(fields, ensure_ascii=True, sort_keys=True,
    separators=(",", ":"))``, so the line is ASCII whenever the urlkey is.
    Raises ValueError when urlkey is empty or holds whitespace or a control
    character, when timestamp is not exactly 14 digits (so ``-`` is never
    written), or when fields is not a mapping that JSON can write (NaN and
    infinities included).
    """
    _check_urlkey(urlkey)
    _check_ts14(timestamp)
    if not isinstance(fields, Mapping):
        raise ValueError("CDXJ fields must be a mapping")
    try:
        body = json.dumps(
            dict(fields),
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        raise ValueError("CDXJ fields must be JSON-serialisable") from None
    return f"{urlkey} {timestamp} {body}"


def parse_cdxj_line(line: str) -> CdxjRecord:
    """Read one CDXJ line (a trailing newline is allowed) back into a ``CdxjRecord``.

    Raises ValueError when the line does not have the three parts, when the
    urlkey or the timestamp breaks the rules of ``cdxj_line``, or when the
    third part is not a JSON object.
    """
    if not isinstance(line, str):
        raise ValueError("a CDXJ line must be text")
    text = line[:-1] if line.endswith("\n") else line
    parts = text.split(" ", 2)
    if len(parts) != 3:
        raise ValueError("a CDXJ line must hold a urlkey, a timestamp and JSON fields")
    urlkey, timestamp, body = parts
    _check_urlkey(urlkey)
    _check_ts14(timestamp)
    try:
        fields = json.loads(body)
    except json.JSONDecodeError:
        raise ValueError("the fields of a CDXJ line are not valid JSON") from None
    if not isinstance(fields, dict):
        raise ValueError("the fields of a CDXJ line must be a JSON object")
    return CdxjRecord(urlkey=urlkey, timestamp=timestamp, fields=fields)


# --------------------------------------------------------------------- writing


def _local_path(path: object, what: str) -> Path:
    if not isinstance(path, (str, os.PathLike)):
        raise ValueError(f"{what} must be a str or a path, got {type(path).__name__}")
    text = os.fspath(path)
    if not isinstance(text, str) or not text:
        raise ValueError(f"{what} must be a non-empty text path")
    if "://" in text:
        raise ValueError(f"remote inputs are refused: {text[:80]}")
    return Path(text)


def _row_line(row: object, index: int) -> str:
    if not isinstance(row, Mapping):
        raise ValueError(f"row {index}: a resolved row must be a mapping")
    if "urlkey" not in row or "capture_ts" not in row:
        raise ValueError(f"row {index}: a resolved row needs urlkey and capture_ts")
    fields = {
        key: value
        for key, value in row.items()
        if key not in ("urlkey", "capture_ts") and value is not None
    }
    if not all(isinstance(key, str) for key in fields):
        raise ValueError(f"row {index}: field names must be text")
    try:
        return cdxj_line(row["urlkey"], row["capture_ts"], fields)
    except ValueError as exc:
        raise ValueError(f"row {index}: {exc}") from None


def _sorted_unique(lines: Iterable[str], presorted: bool) -> Iterator[str]:
    """The lines in order, each distinct line once; with presorted, check the order instead."""
    source = lines if presorted else sorted(lines)
    previous: str | None = None
    for index, line in enumerate(source):
        if previous is not None:
            if line == previous:
                continue
            if line < previous:
                raise ValueError(f"row {index}: the rows are not sorted (presorted=True)")
        previous = line
        yield line


def write_cdxj(
    resolved_rows: Iterable[Mapping[str, Any]],
    out_dir: str | os.PathLike[str],
    *,
    name: str = "topicindex",
    lines_per_block: int = LINES_PER_BLOCK,
    presorted: bool = False,
) -> CdxjWriteReport:
    """Write resolved rows as a sorted, block-compressed CDXJ file with its index.

    Each row's ``urlkey`` and ``capture_ts`` (14 digits) form the line's key,
    and every other key whose value is not None becomes a JSON field. Lines
    are sorted as Python strings (byte order for these lines, the ``LC_ALL=C``
    order) and an exact duplicate line is written once. With
    ``presorted=True`` the rows must already come in that order: the first
    line that sorts before its predecessor raises ValueError; without it every
    line is held in memory to be sorted.

    Three files are written into ``out_dir`` (created when missing), each
    through a temporary name and ``os.replace``:

    - ``<name>.cdxj.gz``: concatenated gzip members, each
      ``gzip.compress(block, compresslevel=9, mtime=0)`` of up to
      ``lines_per_block`` lines that each end in ``"\\n"``;
    - ``<name>.idx``: one line per member, ``"<first urlkey> <first
      timestamp>\\t<name>\\t<offset>\\t<length>\\t<block index>\\n"``, blocks
      counted from 0;
    - ``<name>.loc``: the single line ``"<name>\\t<name>.cdxj.gz\\n"``.

    With zero rows the data file and the index are empty. The same rows give
    byte-identical files. A row that is not a mapping, lacks urlkey or
    capture_ts, or breaks a rule of ``cdxj_line``; a name that is not a plain
    file name (letters, digits, ``.``, ``_`` or ``-``, starting with a letter
    or digit); a lines_per_block below 1; or a remote out_dir raises
    ValueError, and then nothing is moved into place.
    """
    folder = _local_path(out_dir, "out_dir")
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ValueError("name must be a plain file name of letters, digits, '.', '_' or '-'")
    if isinstance(lines_per_block, bool) or not isinstance(lines_per_block, int):
        raise ValueError("lines_per_block must be a whole number of at least 1")
    if lines_per_block < 1:
        raise ValueError("lines_per_block must be a whole number of at least 1")
    if not isinstance(presorted, bool):
        raise ValueError("presorted must be true or false")
    if isinstance(resolved_rows, (str, bytes, Mapping)) or not isinstance(resolved_rows, Iterable):
        raise ValueError("resolved_rows must be an iterable of rows, not a single row or a string")

    folder.mkdir(parents=True, exist_ok=True)
    data_name = f"{name}{_GZIP_EXT}"
    finals = {
        "data": folder / data_name,
        "idx": folder / f"{name}{_IDX_EXT}",
        "loc": folder / f"{name}{_LOC_EXT}",
    }
    pid = os.getpid()
    tmps = {key: path.with_name(f"{path.name}.tmp-{pid}") for key, path in finals.items()}
    lines_written = 0
    blocks = 0
    try:
        lines = (_row_line(row, index) for index, row in enumerate(resolved_rows))
        with (
            open(tmps["data"], "wb") as data,
            open(tmps["idx"], "w", encoding="utf-8", newline="\n") as idx,
        ):
            offset = 0
            block: list[str] = []

            def flush() -> None:
                nonlocal offset, blocks
                first = block[0].split(" ", 2)
                member = gzip.compress(
                    "".join(line + "\n" for line in block).encode("utf-8"),
                    compresslevel=9,
                    mtime=0,
                )
                data.write(member)
                idx.write(f"{first[0]} {first[1]}\t{name}\t{offset}\t{len(member)}\t{blocks}\n")
                offset += len(member)
                blocks += 1
                block.clear()

            for line in _sorted_unique(lines, presorted):
                block.append(line)
                lines_written += 1
                if len(block) >= lines_per_block:
                    flush()
            if block:
                flush()
        with open(tmps["loc"], "w", encoding="utf-8", newline="\n") as loc:
            loc.write(f"{name}\t{data_name}\n")
        for key in ("data", "idx", "loc"):
            os.replace(tmps[key], finals[key])
    finally:
        for tmp in tmps.values():
            tmp.unlink(missing_ok=True)
    return CdxjWriteReport(
        lines=lines_written,
        blocks=blocks,
        files=tuple(sorted(path.name for path in finals.values())),
    )


# --------------------------------------------------------------------- reading


@dataclass(frozen=True)
class _Block:
    urlkey: str
    timestamp: str
    offset: int
    length: int


def _parse_idx_line(line: str, number: int, name: str) -> _Block:
    where = f"index line {number + 1}"
    parts = line.split("\t")
    if len(parts) != 5:
        raise ValueError(f"{where} must hold five tab-separated fields")
    key, shard, offset_text, length_text, block_text = parts
    key_parts = key.split(" ")
    if len(key_parts) != 2:
        raise ValueError(f"{where} must start with '<urlkey> <timestamp>'")
    urlkey, timestamp = key_parts
    try:
        _check_urlkey(urlkey)
        _check_ts14(timestamp)
    except ValueError as exc:
        raise ValueError(f"{where}: {exc}") from None
    if shard != name:
        raise ValueError(f"{where} names another shard than {name!r}")
    numbers = []
    for text in (offset_text, length_text, block_text):
        if not text.isascii() or not text.isdigit():
            raise ValueError(f"{where} must hold whole numbers for offset, length and block")
        numbers.append(int(text))
    offset, length, block_index = numbers
    if block_index != number:
        raise ValueError(f"{where} has block number {block_index}, expected {number}")
    if length < 1:
        raise ValueError(f"{where} has an empty block")
    return _Block(urlkey=urlkey, timestamp=timestamp, offset=offset, length=length)


def _bound(value: DateLike, *, end: bool) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    parsed = util.parse_date(value, end=end)
    ts = util.to_ts14(parsed) if parsed is not None else None
    if ts is None:
        raise ValueError("a lookup bound is not a readable date")
    return ts


class CdxjIndex:
    """A CDXJ file written by ``write_cdxj``, read through its block index.

    ``path`` is a ``<name>.idx`` file, or a folder that holds exactly one
    ``.idx`` file. The data file is ``<name>.cdxj.gz`` beside it. The index is
    read and checked when the object is made: a missing index or data file
    raises FileNotFoundError; a folder with no or several ``.idx`` files, a
    malformed index line, keys out of order or blocks that are not laid end to
    end raise ValueError. A remote path raises ValueError.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        given = _local_path(path, "path")
        if given.is_dir():
            found = sorted(child for child in given.iterdir() if child.name.endswith(_IDX_EXT))
            if len(found) != 1:
                raise ValueError(f"the folder must hold exactly one {_IDX_EXT} file")
            idx_path = found[0]
        else:
            idx_path = given
        if not idx_path.name.endswith(_IDX_EXT):
            raise ValueError(f"an index file name must end in {_IDX_EXT}")
        if not idx_path.is_file():
            raise FileNotFoundError(f"no CDXJ index at {idx_path.name}")
        name = idx_path.name[: -len(_IDX_EXT)]
        data_path = idx_path.with_name(f"{name}{_GZIP_EXT}")
        if not data_path.is_file():
            raise FileNotFoundError(f"no CDXJ data file {data_path.name} beside the index")
        self._name = name
        self._data_path = data_path
        self._blocks = self._read_index(idx_path, name)

    @staticmethod
    def _read_index(idx_path: Path, name: str) -> list[_Block]:
        blocks: list[_Block] = []
        with open(idx_path, encoding="utf-8", newline="\n") as handle:
            for number, raw in enumerate(handle):
                if not raw.endswith("\n"):
                    raise ValueError(f"index line {number + 1} does not end in a newline")
                block = _parse_idx_line(raw[:-1], number, name)
                if blocks:
                    before = blocks[-1]
                    if block.offset != before.offset + before.length:
                        raise ValueError(f"index line {number + 1}: blocks are not end to end")
                    if (block.urlkey, block.timestamp) < (before.urlkey, before.timestamp):
                        raise ValueError(f"index line {number + 1}: keys are out of order")
                elif block.offset != 0:
                    raise ValueError("index line 1: the first block must start at offset 0")
                blocks.append(block)
        return blocks

    @property
    def blocks(self) -> int:
        """The number of gzip blocks (index lines)."""
        return len(self._blocks)

    def _read_blocks(self, first: int, last: int) -> Iterator[str]:
        """The lines of blocks ``first`` to ``last``: each block's bytes are read and inflated alone."""
        if first > last:
            return
        with open(self._data_path, "rb") as handle:
            for block in self._blocks[first : last + 1]:
                handle.seek(block.offset)
                member = handle.read(block.length)
                if len(member) != block.length:
                    raise ValueError("the CDXJ data file is shorter than its index says")
                try:
                    text = gzip.decompress(member).decode("utf-8")
                except (OSError, EOFError, zlib.error, UnicodeDecodeError):
                    raise ValueError("a CDXJ block does not decompress") from None
                lines = text.split("\n")
                if lines[-1] == "":
                    lines.pop()
                yield from lines

    def lookup(
        self, urlkey: str, from_ts: DateLike = None, to_ts: DateLike = None
    ) -> list[CdxjRecord]:
        """The records whose urlkey equals ``urlkey`` and whose timestamp is in [from, to].

        A bound that is None or a blank string leaves that side open. Any
        other ``from_ts`` becomes ``util.to_ts14(util.parse_date(from_ts))``
        and any other ``to_ts`` ``util.to_ts14(util.parse_date(to_ts,
        end=True))``, so ``to_ts="2009"`` runs to the last second of 2009. The
        blocks read run from the last block whose first key sorts before
        ``urlkey + " "`` (or block 0) through the last block whose first
        urlkey is at most ``urlkey``; only their bytes are read, and each
        block is decompressed alone. Records come in file order. A bad urlkey,
        an unreadable bound or a from bound after the to bound raises
        ValueError.
        """
        _check_urlkey(urlkey)
        low = _bound(from_ts, end=False)
        high = _bound(to_ts, end=True)
        if low is not None and high is not None and low > high:
            raise ValueError("the from bound lies after the to bound")
        probe = urlkey + " "
        first = 0
        last = -1
        for number, block in enumerate(self._blocks):
            if f"{block.urlkey} {block.timestamp}" < probe:
                first = number
            if block.urlkey <= urlkey:
                last = number
        found: list[CdxjRecord] = []
        for line in self._read_blocks(first, last):
            if not line.startswith(probe):
                continue
            record = parse_cdxj_line(line)
            if low is not None and record.timestamp < low:
                continue
            if high is not None and record.timestamp > high:
                continue
            found.append(record)
        return found

    def __iter__(self) -> Iterator[CdxjRecord]:
        """Every record in file order, one block in memory at a time."""
        for line in self._read_blocks(0, len(self._blocks) - 1):
            yield parse_cdxj_line(line)
