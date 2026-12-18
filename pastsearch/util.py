"""Small pure helpers shared by every pastsearch module: dates, URLs, hosts, digests.

Nothing in this module touches the network or the disk, and the date, URL and
host helpers are total: bad input gives ``None``, ``''`` or ``False`` instead
of an exception, because most of what they read comes from old web pages and
from models.

Dates
    Every datetime that leaves this module is timezone-aware and in UTC. The
    three text forms used across the project are ISO-8601 with a ``Z``
    (``to_iso``), the 14-digit Wayback timestamp (``to_ts14``) and the 8-digit
    day (``to_ymd``).

URLs
    ``host_of`` gives the host a page "speaks as" (lower-case, no port, no
    leading ``www.``); ``url_key`` gives a SURT-ish key under which
    ``http://www.Example.com/Path/`` and ``https://example.com/path`` are the
    same page. ``unwrap_archive_url`` turns an archive's replay link back into
    the address it replays.
"""

from __future__ import annotations

import base64
import calendar
import fnmatch
import hashlib
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta, timezone
from urllib.parse import urlsplit

import idna

__all__ = [
    "ARCHIVE_HOSTS",
    "DateLike",
    "end_of_day",
    "host_matches",
    "host_of",
    "in_window",
    "now_utc",
    "parse_date",
    "same_site",
    "sha1_b32",
    "to_iso",
    "to_ts14",
    "to_ymd",
    "unwrap_archive_url",
    "url_key",
]

DateLike = str | datetime | date | int | None


# --------------------------------------------------------------------------- dates

# ISO-8601, extended form. A reduced date (year, or year and month) is accepted;
# a time zone is only meaningful, and only accepted, after a time of day.
_ISO_RE = re.compile(
    r"""^
    (?P<year>[0-9]{4})
    (?:-(?P<month>[0-9]{2})
      (?:-(?P<day>[0-9]{2})
        (?:[T ](?P<hour>[0-9]{2}):(?P<minute>[0-9]{2})
          (?::(?P<second>[0-9]{2})(?:[.,](?P<frac>[0-9]+))?)?
          (?:[ ]?(?P<tz>Z|[+-][0-9]{2}(?::?[0-9]{2})?))?
        )?
      )?
    )?
    $""",
    re.VERBOSE | re.IGNORECASE,
)

# ISO-8601, basic form with a time: 20090501T123000Z.
_ISO_BASIC_RE = re.compile(
    r"^(?P<date>[0-9]{8})T(?P<time>[0-9]{6})(?P<tz>Z|[+-][0-9]{2}(?::?[0-9]{2})?)?$",
    re.IGNORECASE,
)

# A Wayback timestamp is YYYY[MM[DD[hh[mm[ss]]]]]: 4 to 14 digits, an even count.
_DIGITS_RE = re.compile(r"^[0-9]{4,14}$")
_TS_PRECISION = {4: "year", 6: "month", 8: "day", 10: "hour", 12: "minute", 14: "second"}
_TS_PAD = "00000101000000"


def now_utc() -> datetime:
    """The current time as an aware UTC datetime."""
    return datetime.now(UTC)


def _build(
    year: int,
    month: int = 1,
    day: int = 1,
    hour: int = 0,
    minute: int = 0,
    second: int = 0,
    microsecond: int = 0,
    tz: timezone = UTC,
) -> datetime | None:
    if second == 60:  # a leap second: the clock we keep has no such second
        second = 59
    try:
        local = datetime(year, month, day, hour, minute, second, microsecond, tzinfo=tz)
        return local.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _parse_tz(text: str | None) -> timezone | None:
    """A UTC offset as a timezone; no offset means UTC. None when it is not a real offset."""
    if not text or text.upper() == "Z":
        return UTC
    sign = -1 if text[0] == "-" else 1
    digits = text[1:].replace(":", "")
    hours, minutes = int(digits[:2]), int(digits[2:] or 0)
    if hours > 23 or minutes > 59:
        return None
    return timezone(sign * timedelta(hours=hours, minutes=minutes))


def _parse_wayback(digits: str) -> tuple[datetime, str] | None:
    precision = _TS_PRECISION.get(len(digits))
    if precision is None:
        return None
    if len(digits) == 14:
        # Some crawls from the year 2000 have a stray "00" before the month or
        # the day, which pushed the rest along and cut off the seconds, so
        # 2000-08-24 17:31:51 sits in the CDX index as 20000008241731. The same
        # repair is made by the EDGI "wayback" package, after the Wayback team
        # looked into it. A real timestamp never has month or day "00", so the
        # repair cannot touch a good one.
        if digits[4:6] == "00":
            digits = digits[:4] + digits[6:] + "00"
        elif digits[6:8] == "00":
            digits = digits[:6] + digits[8:] + "00"
    full = digits + _TS_PAD[len(digits) :]
    parsed = _build(
        int(full[0:4]),
        int(full[4:6]),
        int(full[6:8]),
        int(full[8:10]),
        int(full[10:12]),
        int(full[12:14]),
    )
    return None if parsed is None else (parsed, precision)


def _parse_text(text: str) -> tuple[datetime, str] | None:
    if _DIGITS_RE.match(text):
        return _parse_wayback(text)

    basic = _ISO_BASIC_RE.match(text)
    if basic:
        tz = _parse_tz(basic["tz"])
        d, t = basic["date"], basic["time"]
        if tz is None:
            return None
        parsed = _build(
            int(d[0:4]), int(d[4:6]), int(d[6:8]), int(t[0:2]), int(t[2:4]), int(t[4:6]), tz=tz
        )
        return None if parsed is None else (parsed, "second")

    iso = _ISO_RE.match(text)
    if not iso:
        return None
    year = int(iso["year"])
    if iso["month"] is None:
        parsed, precision = _build(year), "year"
    elif iso["day"] is None:
        parsed, precision = _build(year, int(iso["month"])), "month"
    elif iso["hour"] is None:
        parsed, precision = _build(year, int(iso["month"]), int(iso["day"])), "day"
    else:
        tz = _parse_tz(iso["tz"])
        if tz is None:
            return None
        micro = int((iso["frac"] or "0")[:6].ljust(6, "0"))
        parsed, precision = (
            _build(
                year,
                int(iso["month"]),
                int(iso["day"]),
                int(iso["hour"]),
                int(iso["minute"]),
                int(iso["second"] or 0),
                micro,
                tz,
            ),
            "second",
        )
    return None if parsed is None else (parsed, precision)


def _parse(value: object) -> tuple[datetime, str] | None:
    """(start of the period the value names, its precision), or None."""
    if isinstance(value, datetime):
        try:
            if value.tzinfo is None or value.utcoffset() is None:
                return value.replace(tzinfo=UTC), "second"
            return value.astimezone(UTC), "second"
        except (ValueError, OverflowError):
            return None
    if isinstance(value, date):
        start = _build(value.year, value.month, value.day)
        return None if start is None else (start, "day")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        value = str(value)  # a bare year or a timestamp that YAML or JSON read as a number
    if not isinstance(value, str):
        return None
    return _parse_text(value.strip())


def _period_end(start: datetime, precision: str) -> datetime:
    """The last whole second of the period that begins at ``start``."""
    if precision == "year":
        return start.replace(month=12, day=31, hour=23, minute=59, second=59, microsecond=0)
    if precision == "month":
        last = calendar.monthrange(start.year, start.month)[1]
        return start.replace(day=last, hour=23, minute=59, second=59, microsecond=0)
    if precision == "day":
        return start.replace(hour=23, minute=59, second=59, microsecond=0)
    if precision == "hour":
        return start.replace(minute=59, second=59, microsecond=0)
    if precision == "minute":
        return start.replace(second=59, microsecond=0)
    return start


def parse_date(value: DateLike, *, end: bool = False) -> datetime | None:
    """Read a date in any of the forms the project meets; always an aware UTC datetime.

    Accepted: an ISO-8601 date or datetime (``2009``, ``2009-05``, ``2009-05-01``,
    ``2009-05-01T12:30:00Z``, with a space for the ``T``, with fractional seconds,
    with a ``+02:00`` style offset), a Wayback timestamp of 4, 6, 8, 10, 12 or 14
    digits, a ``datetime`` or a ``date``. A value with no time zone is UTC.
    Anything else, including an impossible date, gives ``None``.

    A whole number is read by its digits, exactly like the same text: ``2009``
    is the year and ``20090501`` the day. It is never read as Unix seconds;
    convert those with ``datetime.fromtimestamp(seconds, UTC)`` first.

    A partial value (a year, a month, a day, a short timestamp) names a period.
    By default the result is the first instant of that period. With ``end=True``
    it is the last whole second, which is what an upper bound means: the window
    "to 2009" runs to 2009-12-31T23:59:59Z, not to the first of January.
    A value that carries a time of day is an instant and is returned as it is.
    """
    parsed = _parse(value)
    if parsed is None:
        return None
    start, precision = parsed
    return _period_end(start, precision) if end else start


def to_iso(value: DateLike) -> str | None:
    """``YYYY-MM-DDTHH:MM:SSZ`` in UTC, or None when the value is not a date."""
    dt = parse_date(value)
    if dt is None:
        return None
    return (
        f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}T{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}Z"
    )


def to_ts14(value: DateLike) -> str | None:
    """The 14-digit Wayback timestamp ``YYYYMMDDHHMMSS`` in UTC, or None."""
    dt = parse_date(value)
    if dt is None:
        return None
    return f"{dt.year:04d}{dt.month:02d}{dt.day:02d}{dt.hour:02d}{dt.minute:02d}{dt.second:02d}"


def to_ymd(value: DateLike) -> str | None:
    """The 8-digit day ``YYYYMMDD`` in UTC, or None."""
    dt = parse_date(value)
    if dt is None:
        return None
    return f"{dt.year:04d}{dt.month:02d}{dt.day:02d}"


def end_of_day(value: DateLike) -> datetime | None:
    """The last whole second (23:59:59 UTC) of the UTC day the value falls on.

    A date-only upper bound means the whole of that day. The result has no
    microseconds, so it survives a round trip through ``to_iso`` and ``to_ts14``.
    """
    dt = parse_date(value)
    if dt is None:
        return None
    return dt.replace(hour=23, minute=59, second=59, microsecond=0)


def _is_blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _upper_bound(value: DateLike) -> datetime | None:
    high = parse_date(value, end=True)
    if high is None:
        return None
    if (high.hour, high.minute, high.second, high.microsecond) == (0, 0, 0, 0):
        # Midnight is what a date-only bound looks like once somebody has parsed it.
        return end_of_day(high)
    return high


def in_window(value: DateLike, date_from: DateLike, date_to: DateLike) -> bool:
    """True when ``value`` is a date inside the window; both ends are inclusive.

    ``None`` (or blank) for a bound leaves that side open. The lower bound is the
    start of the period it names and the upper bound is the end of it, so
    ``in_window(x, "2009", "2009")`` covers the whole of 2009 and a date-only
    ``date_to`` covers the whole of that day. An upper bound at exactly midnight
    UTC is read as date-only.

    A value with no readable date is never inside a window, not even an open
    one, and a bound that is present but unreadable matches nothing: a page is
    never claimed for a period on a date that could not be understood.
    """
    when = parse_date(value)
    if when is None:
        return False
    if not _is_blank(date_from):
        low = parse_date(date_from)
        if low is None or when < low:
            return False
    if not _is_blank(date_to):
        high = _upper_bound(date_to)
        if high is None or when.replace(microsecond=0) > high:
            return False
    return True


# ---------------------------------------------------------------------- URLs, hosts

_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.IGNORECASE)
# "name:" with no "//" after it: either a scheme without an authority
# ("mailto:someone", "javascript:void(0)") or a bare host with a port ("example.com:8080/x").
_BARE_SCHEME_RE = re.compile(r"^([a-z][a-z0-9+.\-]*):", re.IGNORECASE)
_PORT_TAIL_RE = re.compile(r"[0-9]*(?:[/?#]|$)")
_NON_WEB_SCHEMES = frozenset(
    {
        "about",
        "aim",
        "blob",
        "callto",
        "cid",
        "data",
        "fax",
        "javascript",
        "magnet",
        "mailto",
        "news",
        "skype",
        "sms",
        "tel",
        "xmpp",
    }
)
_HOST_OK_RE = re.compile(r"^[a-z0-9._\-]+$")
_IPV6_OK_RE = re.compile(r"^[0-9a-f:.]+$")
_IPV4_RE = re.compile(r"^[0-9]{1,3}(?:\.[0-9]{1,3}){3}$")
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_PCT_RE = re.compile(r"%([0-9a-fA-F]{2})")
_DEFAULT_PORTS = frozenset({"80", "443"})

# Names that many unrelated sites hang under. A blog on one of them is a voice
# of its own, and the platform's front page is not "the same site" as the blog:
# a dead blog that now redirects to its platform has gone somewhere else.
# This is a short list for the era the project cares about, not a public-suffix
# database.
_SHARED_PARENTS = frozenset(
    {
        "angelfire.com",
        "blogs.com",
        "blogs.sapo.pt",
        "blogspot.com",
        "canalblog.com",
        "deviantart.com",
        "diaryland.com",
        "free.fr",
        "geocities.com",
        "github.io",
        "livejournal.com",
        "narod.ru",
        "over-blog.com",
        "posterous.com",
        "substack.com",
        "tripod.com",
        "tumblr.com",
        "typepad.com",
        "wordpress.com",
        "xanga.com",
    }
)
# "co.uk", "com.au", "ne.jp": a generic second level under a country code.
_GENERIC_SECOND_LEVELS = frozenset({"ac", "co", "com", "edu", "gov", "ne", "net", "or", "org"})


def _clean_host(host: str) -> str:
    """Lower-case, no trailing dot, punycode for non-ASCII labels; '' when it is not a host."""
    host = host.strip().lower().rstrip(".")
    if not host:
        return ""
    if not host.isascii():
        # IDNA 2008 with UTS #46 mapping, as browsers and the Wayback do: "faß.de"
        # is xn--fa-hia.de, not "fass.de" (the stdlib codec is IDNA 2003, which
        # maps the sharp s to "ss" and so merges two different domains).
        try:
            host = idna.encode(host, uts46=True, transitional=False).decode("ascii")
        except (idna.IDNAError, UnicodeError, ValueError):
            try:
                host = host.encode("idna").decode("ascii")
            except UnicodeError:
                return ""
    return host if _HOST_OK_RE.match(host) else ""


def _split_url(url: object) -> tuple[str, str, str]:
    """(host, port, path with query) of a URL; the scheme may be missing. Host '' when unusable."""
    if not isinstance(url, str):
        return "", "", ""
    text = re.sub(r"[\t\r\n]", "", url).strip()
    # "http:/host" and "http:///host" are read as "http://host", as browsers read them
    # (and as surt.py and unwrap_archive_url do).
    text = _SCHEME_SLASHES_RE.sub(lambda m: m.group(1).lower() + "://", text, count=1)
    scheme = _SCHEME_RE.match(text)
    if scheme:
        text = text[scheme.end() :]
    elif text.startswith("//"):
        text = text[2:]
    else:
        bare = _BARE_SCHEME_RE.match(text)
        if bare and (
            bare.group(1).lower() in _NON_WEB_SCHEMES or not _PORT_TAIL_RE.match(text, bare.end())
        ):
            return "", "", ""

    cut = len(text)
    for mark in "/?#":
        at = text.find(mark)
        if at != -1:
            cut = min(cut, at)
    authority, tail = text[:cut], text[cut:].split("#", 1)[0]
    authority = authority.rsplit("@", 1)[-1]

    if authority.startswith("["):  # an IPv6 literal
        close = authority.find("]")
        if close == -1:
            return "", "", ""
        host = authority[1:close].lower()
        port = authority[close + 1 :].lstrip(":")
        if not _IPV6_OK_RE.match(host):
            return "", "", ""
    else:
        host, _, port = authority.partition(":")
        host = _clean_host(host)
    if not port.isascii() or not port.isdigit():
        port = ""
    return host, port, tail


def _strip_www(host: str) -> str:
    # "www.example.com" speaks as "example.com", but "www.com" is a site of its own.
    if host.startswith("www.") and "." in host[4:]:
        return host[4:]
    return host


def host_of(url: str) -> str:
    """The host of a URL: lower-case, no port, no leading ``www.``; '' when there is none.

    The scheme may be missing (``example.com/page``) and a bare host is fine.
    """
    host, _, _ = _split_url(url)
    return _strip_www(host)


def _unescape_unreserved(text: str) -> str:
    """Decode %XX only where it stands for a character that never needs escaping."""

    def repl(match: re.Match[str]) -> str:
        char = chr(int(match.group(1), 16))
        return char if char in _UNRESERVED else match.group(0)

    return _PCT_RE.sub(repl, text)


def _escape_unsafe(text: str) -> str:
    """Percent-encode, as UTF-8, what cannot stand bare in a URL: spaces, controls, non-ASCII."""
    if text.isascii() and text.isprintable() and " " not in text:
        return text
    out: list[str] = []
    for char in text:
        if "!" <= char <= "~":
            out.append(char)
        else:
            out.extend(f"%{byte:02X}" for byte in char.encode("utf-8", "replace"))
    return "".join(out)


def _key_part(text: str) -> str:
    # Escape first and lower-case last, so that a raw "Ü" and its escape "%C3%9C" end the same.
    return _escape_unsafe(_unescape_unreserved(text)).lower()


def _remove_dot_segments(path: str) -> str:
    """RFC 3986 section 5.2.4 for an absolute path: ``/a/./b/../c`` is ``/a/c``."""
    if "." not in path:
        return path
    segments = path.split("/")
    out: list[str] = []
    last = len(segments) - 1
    for i, segment in enumerate(segments):
        if segment in (".", ".."):
            if segment == ".." and len(out) > 1:
                out.pop()  # never the empty segment before the leading "/"
            if i == last:
                out.append("")  # "/a/b/.." names the folder "/a/"
            continue
        out.append(segment)
    return "/".join(out)


def url_key(url: str) -> str:
    """A SURT-ish key for a URL, e.g. ``com,example)/path?query``; '' when there is no host.

    Two addresses of the same page get the same key: the scheme, a leading
    ``www.``, the default ports, letter case, a trailing slash, the fragment,
    the order of the query parameters, needless percent-escapes (``%7E`` for
    ``~``) and missing ones (a bare space or non-ASCII letter) are all ignored,
    and dot segments are removed (``/a/../b`` is ``/b``, RFC 3986 5.2.4).
    The host labels are reversed, as in the Wayback Machine's own ``urlkey``,
    so keys of one site sort together.
    """
    host, port, tail = _split_url(url)
    host = _strip_www(host)
    if not host:
        return ""
    if ":" in host:
        surt = f"[{host}]"
    elif _IPV4_RE.match(host):
        surt = host
    else:
        surt = ",".join(reversed(host.split(".")))
    if port and port not in _DEFAULT_PORTS:
        surt += f":{port}"

    path, _, query = tail.partition("?")
    path = _remove_dot_segments(_key_part(path)) or "/"
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    params = sorted(_key_part(part) for part in query.split("&") if part)
    key = f"{surt}){path}"
    if params:
        key += "?" + "&".join(params)
    return key


def _is_shared_parent(host: str) -> bool:
    """True for a name that is not one site: a bare label, a public suffix, a hosting platform."""
    labels = host.split(".")
    if len(labels) < 2 or host in _SHARED_PARENTS:
        return True
    return len(labels) == 2 and len(labels[1]) == 2 and labels[0] in _GENERIC_SECOND_LEVELS


def _is_subdomain(child: str, parent: str) -> bool:
    return child.endswith("." + parent) and not _is_shared_parent(parent)


def same_site(a: str, b: str) -> bool:
    """True when two URLs (or hosts) are on the same host, or one host is a subdomain of the other.

    Two sibling subdomains are not the same site: ``alice.blogspot.com`` and
    ``bob.blogspot.com`` are two different voices. Nor is a site the same as
    the shared name it hangs under: ``bbc.co.uk`` is not ``co.uk``, and
    ``alice.blogspot.com`` is not ``blogspot.com`` (see ``_SHARED_PARENTS``).
    """
    host_a, host_b = host_of(a), host_of(b)
    if not host_a or not host_b:
        return False
    return host_a == host_b or _is_subdomain(host_a, host_b) or _is_subdomain(host_b, host_a)


def host_matches(host: str, patterns: Iterable[str]) -> bool:
    """True when the host is covered by one of the patterns of an allow or deny list.

    A plain pattern such as ``reddit.com`` covers that host and all of its
    subdomains (but not ``notreddit.com``). A pattern with a wildcard such as
    ``pinterest.*`` is a glob, tried against the host and each of its parent
    domains, so it covers ``pinterest.com``, ``pinterest.co.uk`` and
    ``de.pinterest.com``. Letter case and a leading ``www.`` never matter, and
    the host may be given as a URL.
    """
    name = host_of(host)
    if not name:
        return False
    if isinstance(patterns, str):
        patterns = [patterns]
    labels = name.split(".")
    candidates = [".".join(labels[i:]) for i in range(len(labels))]
    for raw in patterns:
        if not isinstance(raw, str):
            continue
        pattern = raw.strip().lower()
        if not pattern:
            continue
        if any(char in pattern for char in "*?["):
            pattern = pattern.rstrip(".").removeprefix("www.")
            if any(fnmatch.fnmatchcase(candidate, pattern) for candidate in candidates):
                return True
        else:
            plain = host_of(pattern.lstrip("."))
            if plain and (name == plain or name.endswith("." + plain)):
                return True
    return False


# Hosts of the web archives whose replay links pages may carry. A link that still
# points at one of them after unwrapping is the archive's own page, not a site.
ARCHIVE_HOSTS: tuple[str, ...] = ("archive.org", "arquivo.pt")

# A replay path: /web/<ts><flags>/<url> (Wayback), /wayback/<ts>/<url> (Arquivo.pt),
# /noFrame/replay/<ts><flags>/<url> (Arquivo.pt), /<collection>/<ts><flags>/<url>
# (pywb and other OpenWayback-style archives). The replayed URL must carry its scheme.
_REPLAY_PATH_RE = re.compile(
    r"^/(?:noFrame/replay|[^/?#]+)/[0-9]{4,14}[a-z_]*/+(?P<url>https?:/+.*)$", re.IGNORECASE
)
_SCHEME_SLASHES_RE = re.compile(r"^(https?):/+", re.IGNORECASE)
_TAB_CR_LF_RE = re.compile(r"[\t\r\n]")


def unwrap_archive_url(url: str) -> str:
    """The original address inside an archive replay link; any other URL comes back unchanged.

    ``https://web.archive.org/web/20090101000000id_/http://example.com/a?b=1``
    and ``http://blog.example.com/web/20090101000000/http://example.com/a?b=1``
    (a rewritten relative link resolved against the page) both give
    ``http://example.com/a?b=1``. Arquivo.pt, pywb and OpenWayback replay paths
    are understood too, and a replay of a replay is unwrapped all the way.

    A tab, CR or LF inside the address is ignored when the link is read, as
    browsers ignore it: a replay link that holds one is unwrapped to an
    address without it, and any other URL comes back exactly as given. This
    function does not raise.
    """
    if not isinstance(url, str):
        return url
    current = url
    for _ in range(4):
        cleaned = _TAB_CR_LF_RE.sub("", current)
        try:
            parts = urlsplit(cleaned)
        except ValueError:
            return current
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
            return current
        rest = cleaned.partition(parts.netloc)[2]
        match = _REPLAY_PATH_RE.match(rest)
        if match is None:
            return current
        current = _SCHEME_SLASHES_RE.sub(lambda m: m.group(1).lower() + "://", match["url"], 1)
    return current


# -------------------------------------------------------------------------- digests


def sha1_b32(data: bytes) -> str:
    """Base32 of the SHA-1 of ``data``: 32 upper-case characters, as in the Wayback CDX."""
    digest = hashlib.sha1(data, usedforsecurity=False).digest()
    return base64.b32encode(digest).decode("ascii")
