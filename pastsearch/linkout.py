"""Link-outs: links for a person to open in a browser, built as plain strings.

A link-out sends a person to a page that pastsearch does not read itself: the
Wayback Machine's replay and calendar views, its "Save Page Now" form, and a
few search pages elsewhere. pastsearch never fetches a link-out, never submits
a form, and makes no network request in this module: every function only
builds text.

Addresses given to the URL functions must be http(s) URLs (anything else
raises ``ValueError``). They are passed through ``urllib.parse.quote`` with a
safe set that keeps an already valid URL as it is and escapes the rest, such
as spaces and double quotes. Search terms must be non-empty after stripping
and are quoted with ``urllib.parse.quote_plus``.

The "Save Page Now" link-out is the form page only. The address to save is
carried in ``copy_text`` for the person to paste; it never appears in the
link, so opening the link can never trigger a capture.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any
from urllib.parse import quote, quote_plus, urlsplit

from pastsearch import util
from pastsearch.util import DateLike

__all__ = [
    "KINDS",
    "NOTES",
    "LinkOut",
    "archive_search",
    "calendar",
    "gifcities",
    "knowyourmeme",
    "replay",
    "save_page_form",
    "timetravel",
    "wayback_replay_url",
    "youtube_watch",
]

KINDS: tuple[str, ...] = (
    "calendar",
    "save_page_form",
    "gifcities",
    "knowyourmeme",
    "archive_search",
    "timetravel",
    "youtube_watch",
    "replay",
)

NOTES: Mapping[str, str] = MappingProxyType(
    {
        "calendar": "Every capture of this address the Wayback Machine holds, by date.",
        "save_page_form": (
            "Opens the Wayback Machine's Save Page Now form. Paste the address into it "
            "yourself; pastsearch never submits the form."
        ),
        "gifcities": "Searches GifCities, the Internet Archive's collection of GeoCities GIFs.",
        "knowyourmeme": "Searches Know Your Meme for the history of a meme.",
        "archive_search": "Searches the items of the Internet Archive.",
        "timetravel": "Asks the Memento Time Travel service for captures near this date.",
        "youtube_watch": "Opens the video on YouTube, if it is still there.",
        "replay": "Opens this capture in the Wayback Machine.",
    }
)

_URL_SAFE = ":/?#[]@!$&'()*+,;=%~"
_TS_RE = re.compile(r"[0-9]{4,14}")
_VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
_SAVE_FORM_URL = "https://web.archive.org/save"


@dataclass(frozen=True)
class LinkOut:
    """One link for a person to open; pastsearch never follows it.

    ``kind`` is one of ``KINDS``, ``url`` the link, ``note`` the fixed one-line
    note of the kind (``NOTES``). ``for_person`` is always True for the
    link-outs this module builds: the link is for a person, not for a program.
    ``copy_text`` is text the person is meant to paste somewhere, or None.
    A ``kind`` outside ``KINDS``, or a ``url`` or ``note`` that is not a
    non-empty string, raises ``ValueError``.
    """

    kind: str
    url: str
    note: str
    for_person: bool = True
    copy_text: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}, got {self.kind!r}")
        for name in ("url", "note"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"LinkOut.{name} must be a non-empty string")
        if not isinstance(self.for_person, bool):
            raise ValueError("LinkOut.for_person must be a bool")
        if self.copy_text is not None and not isinstance(self.copy_text, str):
            raise ValueError("LinkOut.copy_text must be a string or None")

    def to_dict(self) -> dict[str, Any]:
        """A JSON-ready dict with the keys kind, url, note, for_person and copy_text."""
        return {
            "kind": self.kind,
            "url": self.url,
            "note": self.note,
            "for_person": self.for_person,
            "copy_text": self.copy_text,
        }


def _http_url(url: object) -> str:
    """The URL, stripped and checked to be http(s) with a host and no control characters."""
    if not isinstance(url, str):
        raise ValueError(f"url must be a string, got {type(url).__name__}")
    text = url.strip()
    if any(unicodedata.category(ch) == "Cc" for ch in text):
        raise ValueError("url must not contain control characters")
    try:
        parts = urlsplit(text)
    except ValueError:
        raise ValueError("url is not a valid URL") from None
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise ValueError("url must be an http or https URL with a host")
    return text


def _quoted_url(url: object) -> str:
    return quote(_http_url(url), safe=_URL_SAFE)


def _query(q: object) -> str:
    if not isinstance(q, str):
        raise ValueError(f"query must be a string, got {type(q).__name__}")
    text = q.strip()
    if not text:
        raise ValueError("query must not be empty")
    return quote_plus(text)


def _ts(ts: object) -> str:
    if not isinstance(ts, str) or not _TS_RE.fullmatch(ts):
        raise ValueError(f"ts must be 4 to 14 digits, got {ts!r}")
    return ts


def wayback_replay_url(url: str, ts: str) -> str:
    """The Wayback Machine replay link ``https://web.archive.org/web/<ts>/<url>``.

    ``url`` is an http(s) URL (quoted as the module docstring says) and ``ts``
    a timestamp of 4 to 14 digits; the Wayback Machine shows the capture
    nearest to it. No replay modifier is added: this link is for a person.
    Bad input raises ``ValueError``.
    """
    stamp = _ts(ts)
    return f"https://web.archive.org/web/{stamp}/{_quoted_url(url)}"


def replay(url: str, ts: str) -> LinkOut:
    """A "replay" link-out for the capture of ``url`` nearest to ``ts`` (4 to 14 digits)."""
    return LinkOut("replay", wayback_replay_url(url, ts), NOTES["replay"])


def calendar(url: str) -> LinkOut:
    """A "calendar" link-out: ``https://web.archive.org/web/*/<url>``, every capture by date."""
    return LinkOut(
        "calendar", f"https://web.archive.org/web/*/{_quoted_url(url)}", NOTES["calendar"]
    )


def save_page_form(url: str) -> LinkOut:
    """A "save_page_form" link-out: the Save Page Now form, with ``url`` as ``copy_text``.

    The link is always ``https://web.archive.org/save``. The target address is
    not in it; the person pastes ``copy_text`` into the form and submits it
    themselves. ``url`` must be an http(s) URL.
    """
    target = _quoted_url(url)
    return LinkOut("save_page_form", _SAVE_FORM_URL, NOTES["save_page_form"], copy_text=target)


def gifcities(q: str) -> LinkOut:
    """A "gifcities" link-out: a GifCities search for ``q`` (non-empty after strip)."""
    # [M] verify the GifCities search URL form against the live site.
    return LinkOut("gifcities", f"https://gifcities.org/search?q={_query(q)}", NOTES["gifcities"])


def knowyourmeme(q: str) -> LinkOut:
    """A "knowyourmeme" link-out: a Know Your Meme search for ``q`` (non-empty after strip)."""
    # [M] verify the Know Your Meme search URL form against the live site.
    return LinkOut(
        "knowyourmeme", f"https://knowyourmeme.com/search?q={_query(q)}", NOTES["knowyourmeme"]
    )


def archive_search(q: str) -> LinkOut:
    """An "archive_search" link-out: an archive.org item search for ``q`` (non-empty after strip)."""
    # [M] verify the archive.org search URL form against the live site.
    return LinkOut(
        "archive_search", f"https://archive.org/search?query={_query(q)}", NOTES["archive_search"]
    )


def timetravel(url: str, when: DateLike) -> LinkOut:
    """A "timetravel" link-out: Memento Time Travel's list for ``url`` near ``when``.

    ``when`` is anything ``util.parse_date`` reads; it is written as 14 digits
    (``util.to_ts14``). An unreadable ``when`` or a non-http(s) ``url`` raises
    ``ValueError``.
    """
    ts14 = util.to_ts14(when)
    if ts14 is None:
        raise ValueError(f"when is not a readable date: {when!r}")
    # [M] verify the Time Travel list URL form against the live service.
    return LinkOut(
        "timetravel",
        f"https://timetravel.mementoweb.org/list/{ts14}/{_quoted_url(url)}",
        NOTES["timetravel"],
    )


def youtube_watch(video_id: str) -> LinkOut:
    """A "youtube_watch" link-out for an 11-character YouTube video id.

    ``video_id`` must match ``^[A-Za-z0-9_-]{11}$``; anything else raises
    ``ValueError``.
    """
    if not isinstance(video_id, str) or not _VIDEO_ID_RE.fullmatch(video_id):
        raise ValueError(f"video_id must be 11 characters of A-Z, a-z, 0-9, _ or -: {video_id!r}")
    return LinkOut(
        "youtube_watch", f"https://www.youtube.com/watch?v={video_id}", NOTES["youtube_watch"]
    )
