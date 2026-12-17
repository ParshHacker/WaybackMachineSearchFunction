"""Citations for pointers to archived pages: CSL-JSON, BibTeX and one line of text.

A pointer is a mapping, such as a ``models.Hit.to_dict()`` or a trail pointer.
The fields read are ``url`` (required, http or https), ``capture_ts``,
``replay_url``, ``resolved``, ``source`` (else ``source_id``), ``title`` and
``dateline``. Nothing else is read, and nothing is fetched.

Confirmed captures
    A capture is confirmed when ``resolved`` is not False, ``capture_ts`` is
    an exact capture (14 digits, or ISO text with a time, that
    ``util.to_ts14`` reads) and a replay URL is known: either ``replay_url``
    is an http(s) link, or the source is "wayback", whose replay link is
    built by ``linkout.wayback_replay_url``. Only a confirmed capture is cited
    as archived. A year, a day or a missing timestamp never confirms one, and
    the citation then says ``UNCONFIRMED``.

Dates
    "issued" (and BibTeX year and month) come only from the page's own
    dateline, never from the capture: a capture says when a crawler saw the
    page, not when it was written. The capture date appears only for a
    confirmed capture. The same pointer with ``capture_ts`` as 14 digits or as
    ISO text cites the same, byte for byte.

Keys
    The key is the host without "www." and without any character that is not
    a lower-case letter or a digit, plus a year (the dateline's, else the
    capture's, else "nd"). When a key occurs more than once, every occurrence
    gets a suffix in input order: a, b, ..., z, aa, ab, ...
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

from pastsearch import linkout, util
from pastsearch.util import DateLike

__all__ = [
    "ARCHIVE_NAMES",
    "FORMATS",
    "UNCONFIRMED",
    "bibtex_escape",
    "bibtex_url",
    "cite",
    "cite_keys",
    "csl_items",
]

FORMATS: tuple[str, ...] = ("csl", "bibtex", "text")

ARCHIVE_NAMES: Mapping[str, str] = MappingProxyType(
    {
        "wayback": "Internet Archive Wayback Machine",
        "arquivo": "Arquivo.pt",
        "commoncrawl": "Common Crawl",
    }
)

UNCONFIRMED: str = "capture not confirmed"

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

_BIBTEX_TEXT = {
    "\\": r"\textbackslash{}",
    "{": r"\{",
    "}": r"\}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
}
_BIBTEX_TEXT_RE = re.compile(r"[\\{}&%$#_~^]")

_BIBTEX_URL = {"\\": r"\%5C", "{": r"\%7B", "}": r"\%7D", "%": r"\%", "#": r"\#"}
_BIBTEX_URL_RE = re.compile(r"[\\{}%#]")

_TS14_RE = re.compile(r"[0-9]{14}")
_YEAR_RE = re.compile(r"[0-9]{4}")
_MONTH_RE = re.compile(r"[0-9]{4}-[0-9]{2}")
_DIGITS_RE = re.compile(r"[0-9]+")


# ------------------------------------------------------------------ escaping


def bibtex_escape(s: str) -> str:
    """``s`` with every BibTeX special character escaped, in one pass.

    Backslash becomes ``\\textbackslash{}``, braces ``\\{`` and ``\\}``,
    ``& % $ # _`` get a backslash in front, ``~`` becomes
    ``\\textasciitilde{}`` and ``^`` ``\\textasciicircum{}``. A replacement is
    never escaped again. A non-string raises ``ValueError``.
    """
    if not isinstance(s, str):
        raise ValueError(f"expected a string, got {type(s).__name__}")
    return _BIBTEX_TEXT_RE.sub(lambda m: _BIBTEX_TEXT[m.group()], s)


def bibtex_url(u: str) -> str:
    """``u`` made safe inside BibTeX ``\\url{}``, in one pass.

    Backslash becomes ``\\%5C``, ``{`` ``\\%7B``, ``}`` ``\\%7D``, ``%`` ``\\%``
    and ``#`` ``\\#``. A non-string raises ``ValueError``.
    """
    if not isinstance(u, str):
        raise ValueError(f"expected a string, got {type(u).__name__}")
    return _BIBTEX_URL_RE.sub(lambda m: _BIBTEX_URL[m.group()], u)


# ------------------------------------------------------------------ pointers


def _http_url(value: object) -> str | None:
    """The value when it is an http(s) URL with a host and no space or control character."""
    if not isinstance(value, str) or not value:
        return None
    if any(ch.isspace() or unicodedata.category(ch) == "Cc" for ch in value):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    return value


def _exact_ts14(value: object) -> str | None:
    """The 14-digit form of an exact capture timestamp (contract 3.2), else None."""
    if not isinstance(value, str):
        return None
    if not (_TS14_RE.fullmatch(value) or "T" in value):
        return None
    return util.to_ts14(value)


def _dateline_parts(value: object) -> list[int] | None:
    """[Y], [Y, M] or [Y, M, D] from a dateline, as many parts as it names; None when unreadable."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        value = str(value)
    if isinstance(value, str) and not value.strip():
        return None
    when = util.parse_date(value)  # type: ignore[arg-type]
    if when is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if _YEAR_RE.fullmatch(text):
            return [when.year]
        if _MONTH_RE.fullmatch(text) or (_DIGITS_RE.fullmatch(text) and len(text) == 6):
            return [when.year, when.month]
    return [when.year, when.month, when.day]


def _dateline_text(parts: list[int] | None) -> str:
    if parts is None:
        return "undated"
    return "-".join([f"{parts[0]:04d}", *(f"{p:02d}" for p in parts[1:])])


def _one_line(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return text or None


class _Pointer:
    """What one pointer says, read once: url, title, dates, archive and confirmation."""

    def __init__(self, raw: Mapping[str, Any], index: int) -> None:
        url = _http_url(raw.get("url"))
        if url is None:
            raise ValueError(f"pointer {index}: url is missing or not an http(s) URL")
        self.url = url
        self.host = util.host_of(url)
        self.title = _one_line(raw.get("title")) or url
        self.dateline = _dateline_parts(raw.get("dateline"))
        source = raw.get("source") or raw.get("source_id")
        self.source = _one_line(source) if isinstance(source, str) else None
        self.archive = ARCHIVE_NAMES.get(self.source or "", self.source or "unknown archive")
        self.ts14 = _exact_ts14(raw.get("capture_ts"))
        replay = _http_url(raw.get("replay_url"))
        if replay is not None and not replay.startswith(("http://", "https://")):
            replay = None
        if replay is None and self.source == "wayback" and self.ts14 is not None:
            replay = linkout.wayback_replay_url(url, self.ts14)
        self.replay = replay
        self.confirmed = (
            raw.get("resolved") is not False and self.ts14 is not None and replay is not None
        )

    @property
    def year(self) -> str:
        if self.dateline is not None:
            return f"{self.dateline[0]:04d}"
        if self.ts14 is not None:
            return self.ts14[:4]
        return "nd"

    @property
    def captured_day(self) -> str:
        assert self.ts14 is not None
        return f"{self.ts14[:4]}-{self.ts14[4:6]}-{self.ts14[6:8]}"


def _pointers(pointers: object) -> list[_Pointer]:
    if isinstance(pointers, (str, bytes, bytearray, Mapping)) or not isinstance(pointers, Sequence):
        raise ValueError("pointers must be a sequence of mappings")
    out: list[_Pointer] = []
    for index, raw in enumerate(pointers):
        if not isinstance(raw, Mapping):
            raise ValueError(f"pointer {index} is not a mapping")
        out.append(_Pointer(raw, index))
    return out


def _suffix(n: int) -> str:
    """The n-th suffix, counting from 1, in bijective base 26: a ... z, aa, ab, ..."""
    letters = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters = chr(ord("a") + rem) + letters
    return letters


def _keys(items: list[_Pointer]) -> list[str]:
    bases = [re.sub(r"[^a-z0-9]", "", p.host.lower()) + p.year for p in items]
    totals = Counter(bases)
    seen: Counter[str] = Counter()
    keys: list[str] = []
    for base in bases:
        if totals[base] > 1:
            seen[base] += 1
            keys.append(base + _suffix(seen[base]))
        else:
            keys.append(base)
    return keys


def _accessed_day(accessed: DateLike) -> str | None:
    if accessed is None:
        return None
    day = util.to_iso(accessed)
    if day is None:
        raise ValueError(f"accessed is not a readable date: {accessed!r}")
    return day[:10]


# ------------------------------------------------------------------ public


def cite_keys(pointers: Sequence[Mapping[str, Any]]) -> list[str]:
    """The citation key of each pointer, in input order (see the module docstring).

    Raises ``ValueError`` when ``pointers`` is not a sequence of mappings or a
    pointer has a missing or non-http(s) url.
    """
    return _keys(_pointers(pointers))


def csl_items(
    pointers: Sequence[Mapping[str, Any]], accessed: DateLike = None
) -> list[dict[str, Any]]:
    """One CSL-JSON "webpage" item per pointer, in input order.

    Each item has id, type, title (the url when there is no title), URL and
    container-title (the host). "issued" holds the dateline's date-parts,
    with as many parts as it names, and only when there is a dateline.
    "accessed" is present only when ``accessed`` is given. "archive" and
    "archive_location" (the replay link) appear only for a confirmed capture,
    and "note" is "Captured YYYY-MM-DDTHH:MM:SSZ" then, else ``UNCONFIRMED``.
    An unreadable ``accessed`` and the errors of ``cite_keys`` raise
    ``ValueError``.
    """
    items = _pointers(pointers)
    day = _accessed_day(accessed)
    out: list[dict[str, Any]] = []
    for key, p in zip(_keys(items), items, strict=True):
        item: dict[str, Any] = {
            "id": key,
            "type": "webpage",
            "title": p.title,
            "URL": p.url,
            "container-title": p.host,
        }
        if p.dateline is not None:
            item["issued"] = {"date-parts": [list(p.dateline)]}
        if day is not None:
            item["accessed"] = {"date-parts": [[int(day[:4]), int(day[5:7]), int(day[8:10])]]}
        if p.confirmed:
            item["archive"] = p.archive
            item["archive_location"] = p.replay
            item["note"] = f"Captured {util.to_iso(p.ts14)}"
        else:
            item["note"] = UNCONFIRMED
        out.append(item)
    return out


def _bibtex(items: list[_Pointer], day: str | None) -> str:
    entries: list[str] = []
    for key, p in zip(_keys(items), items, strict=True):
        fields: list[tuple[str, str]] = [("title", bibtex_escape(p.title))]
        if p.confirmed:
            assert p.replay is not None
            fields.append(("howpublished", f"\\url{{{bibtex_url(p.replay)}}}"))
            fields.append(
                (
                    "note",
                    f"Archived by {bibtex_escape(p.archive)} on {p.captured_day} "
                    f"from \\url{{{bibtex_url(p.url)}}}",
                )
            )
        else:
            fields.append(("howpublished", f"\\url{{{bibtex_url(p.url)}}}"))
            fields.append(("note", UNCONFIRMED))
        fields.append(("url", bibtex_url(p.url)))
        if day is not None:
            fields.append(("urldate", day))
        if p.dateline is not None:
            fields.append(("year", f"{p.dateline[0]:04d}"))
            if len(p.dateline) > 1:
                fields.append(("month", _MONTHS[p.dateline[1] - 1]))
        lines = [f"@misc{{{key},"]
        lines.extend(f"  {name} = {{{value}}}," for name, value in fields)
        lines.append("}")
        entries.append("\n".join(lines))
    return "\n\n".join(entries)


def _text(items: list[_Pointer], day: str | None) -> str:
    lines: list[str] = []
    accessed_part = f" Accessed {day}." if day is not None else ""
    for p in items:
        dated = _dateline_text(p.dateline)
        if p.confirmed:
            lines.append(
                f"{p.title}. {p.url}. Archived {p.captured_day} by {p.archive}: {p.replay}. "
                f"Dated {dated}.{accessed_part}"
            )
        else:
            lines.append(f"{p.title}. {p.url}. {UNCONFIRMED}. Dated {dated}.{accessed_part}")
    return "\n".join(lines)


def cite(pointers: Sequence[Mapping[str, Any]], fmt: str = "csl", accessed: DateLike = None) -> str:
    """The citations of ``pointers`` in format ``fmt``, one of ``FORMATS``.

    "csl" is the JSON text of ``csl_items`` (sorted keys, indent 2). "bibtex"
    is one ``@misc`` entry per pointer, separated by a blank line, with the
    fields title, howpublished, note, url, urldate (with ``accessed``), year
    and month (from the dateline) in that order. "text" is one line per
    pointer. No trailing newline is added. An unknown ``fmt``, pointers that
    are not a sequence of mappings, a missing or non-http(s) url and an
    unreadable ``accessed`` raise ``ValueError``.
    """
    if fmt not in FORMATS:
        raise ValueError(f"fmt must be one of {', '.join(FORMATS)}, got {fmt!r}")
    if fmt == "csl":
        return json.dumps(
            csl_items(pointers, accessed), ensure_ascii=False, sort_keys=True, indent=2
        )
    items = _pointers(pointers)
    day = _accessed_day(accessed)
    if fmt == "bibtex":
        return _bibtex(items, day)
    return _text(items, day)
