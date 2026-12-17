"""Join keys to the Wayback CDX: the urlkey a CDX row carries, and a clean-room guess of it.

A CDX index (the Wayback Machine's, Common Crawl's, pywb's) sorts its lines on
a ``urlkey``: the URL in SURT form after a canonicaliser has run over it, such
as ``com,example)/path?a=1&b=2``. Anything pastsearch hands to the Archive must
carry that key so it joins to the CDX (DESIGN.md section 3.1):

- ``urlkey_from_cdx(row)`` copies the key a CDX row already holds, byte for
  byte. It never recomputes it. A row held for another reason is the only way
  to a key that is certainly right, and such a row is called "resolved".
- ``urlkey_guess(url)`` is a clean-room canonicaliser for every other row
  (level 1 of the join contract). It was written from the publicly documented
  behaviour of SURT urlkeys, not from any implementation: no code was copied
  from an AGPL project, and the PyPI ``surt`` package (AGPL-3.0) is never
  imported. The Archive recomputes the key from the original URL with its own
  canonicaliser, so the URL always travels with the guess, and the guess names
  its version (``CANONICALISER_VERSION``) in every manifest.
- ``surt_prefix_matches(prefix, urlkey)`` matches a SURT prefix (an exclusion
  tombstone, a scope) at defined boundaries only.
- ``join_keys(url, cdx_row=None)`` gives the key columns of one exported row.

The rules of ``urlkey_guess``
    The scheme is not part of the key. Tabs, CR and LF are removed and the URL
    is trimmed; ``http:/example.com`` and ``http:///example.com`` are read as
    ``http://example.com``, as browsers and the Wayback Machine read them; the
    fragment and any user name and password are dropped. The
    host is lower-cased, its labels reversed and joined with commas, and a
    leading ``www.``, ``www2.``, ... is dropped. A default port is dropped and
    any other port is kept (``com,example:8080)/``). An empty path is ``/``.
    The query parameters are sorted as the Archive's published canonicaliser
    sorts them: each is split at its first ``=`` and the (name, value) pairs
    are ordered in byte order, a parameter with no ``=`` before the same name
    with a value, so ``a=1&a2=2`` and ``page=2&page.size=10`` keep that order
    (a whole-string sort would put ``a2=2`` first, since ``2`` sorts below
    ``=``). Only ``http`` and ``https`` URLs (or URLs with no scheme, read as
    http) are keyed; anything else raises ``ValueError``.

Rules the Archive's canonicaliser may not share (each is one named constant)
    These follow the documented option names and examples of the Archive's
    canonicaliser and the Google Safe Browsing canonicalisation steps it is
    described as building on, but none was checked against the live service.
    The test fixture marks each one "(uncertain)".

    - ``LOWERCASE_PATH_AND_QUERY``: the path and query are lower-cased, not
      kept with their case. The Archive's canonicaliser is documented (by its
      option names) to lower-case both, so two URLs that differ only in case
      are believed to share one key there; set it to False to keep the case.
    - ``PERCENT_ESCAPE_HEX_CASE``: escapes come out as ``%c3%a9`` (lower case),
      which follows from the rule above; ``"upper"`` gives ``%C3%A9``.
    - ``DECODE_PERCENT_ESCAPES``: every escape is decoded, repeatedly (``%2541``
      is ``A``), and then only controls, space, non-ASCII bytes, ``#`` and
      ``%`` are escaped again. So ``%7E`` is ``~``, ``%2F`` becomes a real
      ``/``, and a ``%26`` in the query splits a parameter like ``&``.
    - ``STRIP_TRAILING_SLASH``: ``/foo/`` is ``/foo``; the root stays ``/``.
    - ``RESOLVE_DOT_SEGMENTS`` (``/a/./b/../c`` is ``/a/c``) and
      ``COLLAPSE_SLASHES`` (``//a///b`` is ``/a/b``), in that order.
    - ``STRIP_SESSION_IDS``: ``;jsessionid=...`` and ASP.NET ``/(S(...))/`` in
      the path, and ``jsessionid``, ``phpsessid``, ``aspsessionidXXXXXXXX``,
      ``cfid``, ``cftoken`` and a 32-hex-digit ``sid`` in the query, are
      removed (``SESSION_ID_PATH_RES``, ``SESSION_ID_PARAM_RE``).
    - ``DROP_EMPTY_QUERY_PARAMS``: ``?&a=1&&b=2&`` is ``?a=1&b=2``. A bare
      ``?`` never reaches the key.
    - ``WWW_PREFIX_RE``: the ``www`` pattern, dropped even when it leaves a
      single label (``www.com`` is ``com``).
    - ``DEFAULT_PORTS``: ``:80`` is dropped for http and ``:443`` for https
      only, so ``https://example.com:80/`` keeps its port. Ports are written
      without leading zeros.
    - ``NORMALISE_NUMERIC_IPV4``: a host that reads as an IPv4 address in any
      legal spelling (``3221225985``, ``0xC0.0.2.1``, octal ``0300.0.2.1``) is
      written as a dotted quad, and ``REVERSE_IP_HOSTS`` (off) leaves an
      address unreversed (``192.0.2.1)/``). The ``www`` label is dropped
      before the address test, so ``www.192.0.2.1`` keys as ``192.0.2.1``
      does. IPv6 hosts keep their brackets.
    - ``IDNA_HOSTS``: a non-ASCII host is written in punycode (IDNA 2008 with
      UTS #46 mapping), not percent-escaped.
    - ``CLEAN_HOST_DOTS``: leading and trailing dots of the host are removed and
      runs of dots collapsed.

How this differs from ``pastsearch.util.url_key``, and when to use which
    ``util.url_key`` is the local store's identity for a page: it decides
    whether two spellings are the same page inside pastsearch, never raises
    (bad input gives ``''``), and calls itself "SURT-ish". It differs from
    ``urlkey_guess`` in ways that matter for a join: it drops only ``www.``
    (not ``www2.``), drops ``:80`` and ``:443`` whatever the scheme, decodes
    only escapes of unreserved characters (``%2F`` stays), never collapses
    ``//`` or strips session ids, and does not normalise numeric hosts. Use
    ``url_key`` for the store, de-duplication and links; use ``urlkey_from_cdx``
    or ``urlkey_guess`` for anything exported, published or joined to a CDX.
    Never put both kinds of key in one column.

What this module must never do: make a network request (it is pure string
work, and nothing here ever asks the Archive for a key), import the AGPL
``surt`` package, recompute or "fix" a urlkey a CDX row already carries, or
present a guessed key as a resolved one.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import idna

__all__ = [
    "CANONICALISER_VERSION",
    "CLEAN_HOST_DOTS",
    "COLLAPSE_SLASHES",
    "DECODE_PERCENT_ESCAPES",
    "DEFAULT_PORTS",
    "DROP_EMPTY_QUERY_PARAMS",
    "IDNA_HOSTS",
    "LOWERCASE_PATH_AND_QUERY",
    "NORMALISE_NUMERIC_IPV4",
    "PERCENT_ESCAPE_HEX_CASE",
    "RESOLVE_DOT_SEGMENTS",
    "REVERSE_IP_HOSTS",
    "SESSION_ID_PARAM_RE",
    "SESSION_ID_PATH_RES",
    "STRIP_SESSION_IDS",
    "STRIP_TRAILING_SLASH",
    "WWW_PREFIX_RE",
    "join_keys",
    "load_fixture_pairs",
    "surt_prefix_matches",
    "urlkey_from_cdx",
    "urlkey_guess",
]

# Bump whenever any rule below changes: every manifest names the canonicaliser
# that made its urlkey_guess column, and the test fixture names it too.
# 2: "http:/host" read as "http://host"; "www." dropped before the IPv4 test;
#    query parameters sorted as (name, value) pairs.
CANONICALISER_VERSION = "pastsearch-surt/2"

# --------------------------------------------- rules the Archive may not share
# Each is read when a key is made, so a test (or a later fix) changes it here,
# in one place. See the module docstring for what each one does.

LOWERCASE_PATH_AND_QUERY = True
PERCENT_ESCAPE_HEX_CASE = "lower"  # "lower" or "upper"
DECODE_PERCENT_ESCAPES = True
STRIP_TRAILING_SLASH = True
RESOLVE_DOT_SEGMENTS = True
COLLAPSE_SLASHES = True
STRIP_SESSION_IDS = True
DROP_EMPTY_QUERY_PARAMS = True
WWW_PREFIX_RE = re.compile(r"^www[0-9]*\.")
DEFAULT_PORTS: Mapping[str, int] = {"http": 80, "https": 443}
NORMALISE_NUMERIC_IPV4 = True
REVERSE_IP_HOSTS = False
IDNA_HOSTS = True
CLEAN_HOST_DOTS = True

# Session ids, matched case-insensitively. A path pattern is removed where it
# stands (the ASP.NET form leaves its "/"); a query parameter that matches as a
# whole ("name=value") is dropped.
SESSION_ID_PATH_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r";jsessionid=[^/;]*", re.IGNORECASE),
    re.compile(r"(?<=/)\((?:[a-z]\([0-9a-z]{24}\))+\)/", re.IGNORECASE),
)
SESSION_ID_PARAM_RE = re.compile(
    r"(?:jsessionid|phpsessid|aspsessionid[a-z]{8}|cfid|cftoken)=.*|sid=[0-9a-f]{32}",
    re.IGNORECASE | re.DOTALL,
)

# ------------------------------------------------------------------- parsing

_WEB_SCHEMES = frozenset({"http", "https"})
_SCHEME_RE = re.compile(r"^([a-z][a-z0-9+.\-]*)://", re.IGNORECASE)
_WEB_SCHEME_SLASHES_RE = re.compile(r"^(https?):/+", re.IGNORECASE)
# "host:port" with no scheme: the colon is followed by digits and then the end
# of the authority. Anything else after "name:" is a scheme without "//".
_HOST_PORT_RE = re.compile(r"^[a-z0-9.\-_\[\]]+:[0-9]*(?:[/?#]|$)", re.IGNORECASE)
_BARE_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.\-]*:", re.IGNORECASE)
_LABEL_RE = re.compile(r"^[a-z0-9_\-]+$")
_IPV6_RE = re.compile(r"^[0-9a-f:.]+$")
_DOTTED_QUAD_RE = re.compile(r"^[0-9]{1,3}(?:\.[0-9]{1,3}){3}$")
_HEX_DIGITS = frozenset(b"0123456789abcdefABCDEF")
_ESCAPE_RE = re.compile(r"%[0-9A-Fa-f]{2}")
_SLASH_RUN_RE = re.compile(r"/{2,}")


def _text_arg(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{what} must be a string, got {type(value).__name__}")
    if not value.strip():
        raise ValueError(f"{what} is empty")
    return value


def _unescape_fully(data: bytes) -> bytes:
    """Decode %XX escapes until none is left (``%2541`` is ``A``), in one linear pass.

    Each byte is pushed once; whenever the last three bytes read ``%XX`` they
    become the byte they stand for, which may complete another escape with
    what came before. That gives the same result as decoding the whole string
    again and again, without the quadratic cost on ``%252525...``.
    """
    if b"%" not in data:
        return data
    out = bytearray()
    for byte in data:
        out.append(byte)
        while (
            len(out) >= 3 and out[-3] == 0x25 and out[-2] in _HEX_DIGITS and out[-1] in _HEX_DIGITS
        ):
            value = int(out[-2:].decode("ascii"), 16)
            del out[-3:]
            out.append(value)
    return bytes(out)


def _escape_minimal(data: bytes, *, escape_percent: bool) -> str:
    """ASCII text: controls, space, bytes >= 0x7F and ``#`` (and ``%`` if asked) as %XX."""
    out: list[str] = []
    for byte in data:
        if byte <= 0x20 or byte >= 0x7F or byte == 0x23 or (escape_percent and byte == 0x25):
            out.append(f"%{byte:02X}")
        else:
            out.append(chr(byte))
    return "".join(out)


def _canonical_text(text: str) -> str:
    """Decode (if that rule is on) and escape again what cannot stand bare in a key."""
    data = text.encode("utf-8", "surrogatepass")
    if DECODE_PERCENT_ESCAPES:
        data = _unescape_fully(data)
    return _escape_minimal(data, escape_percent=DECODE_PERCENT_ESCAPES)


def _numeric_ipv4(host: str) -> str | None:
    """The dotted quad a host spells in any legal IPv4 form, or None when it is a name."""
    parts = host.split(".")
    if not 1 <= len(parts) <= 4:
        return None
    values: list[int] = []
    for part in parts:
        if part[:2] == "0x":
            digits, base, alphabet = part[2:], 16, "0123456789abcdef"
        elif len(part) > 1 and part[0] == "0":
            digits, base, alphabet = part[1:], 8, "01234567"
        else:
            digits, base, alphabet = part, 10, "0123456789"
        if not digits or any(char not in alphabet for char in digits):
            return None
        values.append(int(digits, base))
    *head, last = values
    if any(value > 255 for value in head) or last >= 1 << (8 * (5 - len(values))):
        return None
    number = 0
    for value in head:
        number = number * 256 + value
    number = (number << (8 * (4 - len(head)))) + last
    return ".".join(str((number >> shift) & 255) for shift in (24, 16, 8, 0))


def _canonical_host(raw: str) -> tuple[str, bool]:
    """(host in SURT form without the port, whether it is an IP address). ValueError if unusable."""
    if raw.startswith("["):
        if not raw.endswith("]") or not _IPV6_RE.match(raw[1:-1].lower()) or ":" not in raw:
            raise ValueError(f"not an IPv6 address: {raw!r}")
        return raw.lower(), True
    try:
        host = _unescape_fully(raw.encode("utf-8")).decode("utf-8")
    except UnicodeError as exc:
        raise ValueError(f"the host is not text: {raw!r}") from exc
    host = host.strip().lower()
    if CLEAN_HOST_DOTS:
        host = re.sub(r"\.{2,}", ".", host.strip("."))
    if not host:
        raise ValueError("the URL has no host")
    if not host.isascii() and IDNA_HOSTS:
        try:
            host = idna.encode(host, uts46=True, transitional=False).decode("ascii")
        except (idna.IDNAError, UnicodeError, ValueError) as exc:
            raise ValueError(f"the host cannot be written in IDNA: {raw!r}") from exc
    labels = host.split(".")
    if not all(_LABEL_RE.match(label) for label in labels):
        raise ValueError(f"not a host name: {raw!r}")
    # The www label goes first, so "www.192.0.2.1" and "192.0.2.1" get one key.
    match = WWW_PREFIX_RE.match(host)
    if match and match.end() < len(host):
        host = host[match.end() :]
        labels = host.split(".")
    if NORMALISE_NUMERIC_IPV4:
        # Only a legal IPv4 spelling is an address; "08.0.2.1" (8 is no octal digit) is a name.
        address = _numeric_ipv4(host)
    elif _DOTTED_QUAD_RE.match(host) and all(int(label) <= 255 for label in labels):
        address = host
    else:
        address = None
    if address is not None:
        return (",".join(reversed(address.split("."))) if REVERSE_IP_HOSTS else address), True
    return ",".join(reversed(host.split("."))), False


def _canonical_port(port: str, scheme: str) -> str:
    if not port:
        return ""
    if not (port.isascii() and port.isdigit()):
        raise ValueError(f"not a port: {port!r}")
    number = int(port)
    if number > 65535:
        raise ValueError(f"port out of range: {port!r}")
    if DEFAULT_PORTS.get(scheme) == number:
        return ""
    return f":{number}"


def _resolve_dot_segments(path: str) -> str:
    """RFC 3986 section 5.2.4 for a path that starts with ``/``: ``/a/./b/../c`` is ``/a/c``."""
    segments = path.split("/")[1:]
    if "." not in segments and ".." not in segments:
        return path
    out: list[str] = []
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        if segment in (".", ".."):
            if segment == ".." and out:
                out.pop()
            if last:
                out.append("")  # "/a/b/.." names the folder "/a/"
            continue
        out.append(segment)
    return "/" + "/".join(out)


def _fix_escape_case(text: str) -> str:
    if PERCENT_ESCAPE_HEX_CASE == "lower":
        return _ESCAPE_RE.sub(lambda m: m.group(0).lower(), text)
    if PERCENT_ESCAPE_HEX_CASE == "upper":
        return _ESCAPE_RE.sub(lambda m: m.group(0).upper(), text)
    raise ValueError(
        f"PERCENT_ESCAPE_HEX_CASE must be 'lower' or 'upper', got {PERCENT_ESCAPE_HEX_CASE!r}"
    )


def _canonical_path(raw: str) -> str:
    path = _canonical_text(raw) or "/"
    if RESOLVE_DOT_SEGMENTS:
        path = _resolve_dot_segments(path)
    if COLLAPSE_SLASHES:
        path = _SLASH_RUN_RE.sub("/", path)
    if LOWERCASE_PATH_AND_QUERY:
        path = path.lower()
    if STRIP_SESSION_IDS:
        for pattern in SESSION_ID_PATH_RES:
            path = pattern.sub("", path)
    if STRIP_TRAILING_SLASH and len(path) > 1:
        path = path.rstrip("/") or "/"
    return _fix_escape_case(path)


def _canonical_query(raw: str) -> str:
    if not raw:
        return ""
    params = _canonical_text(raw).split("&")
    if DROP_EMPTY_QUERY_PARAMS:
        params = [param for param in params if param]
    if LOWERCASE_PATH_AND_QUERY:
        params = [param.lower() for param in params]
    if STRIP_SESSION_IDS:
        params = [param for param in params if not SESSION_ID_PARAM_RE.fullmatch(param)]
    # [M] (name, value) pairs split at the first "=", as the published canonicaliser
    # sorts them; check against a held CDX row whose query has names "a" and "a2".
    return _fix_escape_case("&".join(sorted(params, key=lambda param: tuple(param.split("=", 1)))))


def _split(url: str) -> tuple[str, str, str, str, str]:
    """(scheme, host, port, path, query) of a URL, with the fragment and user info gone."""
    text = re.sub(r"[\t\r\n]", "", url).strip()
    # "http:/example.com" (or three slashes) is http://example.com to a browser, not host "http".
    text = _WEB_SCHEME_SLASHES_RE.sub(lambda m: m.group(1).lower() + "://", text, count=1)
    scheme_match = _SCHEME_RE.match(text)
    if scheme_match:
        scheme = scheme_match.group(1).lower()
        text = text[scheme_match.end() :]
    elif text.startswith("//"):
        scheme, text = "http", text[2:]
    elif _BARE_SCHEME_RE.match(text) and not _HOST_PORT_RE.match(text):
        raise ValueError(f"not a web URL: {url!r}")
    else:
        scheme = "http"
    if scheme not in _WEB_SCHEMES:
        raise ValueError(f"only http and https URLs have a key here, got {scheme!r}")

    text = text.split("#", 1)[0]
    cut = min((at for at in (text.find("/"), text.find("?")) if at != -1), default=len(text))
    authority, rest = text[:cut], text[cut:]
    authority = authority.rsplit("@", 1)[-1]
    if authority.startswith("["):
        close = authority.find("]")
        if close == -1:
            raise ValueError(f"unclosed IPv6 address in {url!r}")
        host, port = authority[: close + 1], authority[close + 1 :]
        if port and not port.startswith(":"):
            raise ValueError(f"junk after the IPv6 address in {url!r}")
        port = port[1:]
    else:
        host, _, port = authority.partition(":")
    if not host:
        raise ValueError(f"the URL has no host: {url!r}")
    path, _, query = rest.partition("?")
    return scheme, host, port, path, query


# ------------------------------------------------------------------- the API


def urlkey_guess(url: str) -> str:
    """The CDX urlkey this canonicaliser expects the Archive to give ``url``.

    For example ``https://www.Example.com:443/Foo/?b=2&a=1#top`` gives
    ``com,example)/foo?a=1&b=2``. The result is ASCII with no whitespace, and
    any two spellings of one URL under the rules in the module docstring give
    the same key. It is a guess: the Archive's own canonicaliser decides, so an
    exported row always keeps the original URL beside it, and a key copied
    from a CDX row (``urlkey_from_cdx``) wins over this one.

    Give the URL as published; unwrap a replay link first
    (``util.unwrap_archive_url``). Raises ``ValueError`` for anything that is
    not an http(s) URL with a usable host: a non-string, an empty string,
    another scheme (``mailto:``, ``ftp://``), a bad host or port.
    """
    url = _text_arg(url, "url")
    scheme, raw_host, raw_port, raw_path, raw_query = _split(url)
    host, _ = _canonical_host(raw_host)
    port = _canonical_port(raw_port, scheme)
    path = _canonical_path(raw_path)
    query = _canonical_query(raw_query)
    key = f"{host}{port}){path}"
    return f"{key}?{query}" if query else key


def urlkey_from_cdx(row: Mapping[str, Any] | Sequence[Any]) -> str:
    """The urlkey a CDX row carries, returned verbatim and never recomputed.

    ``row`` is a mapping with a ``"urlkey"`` item (a parsed ``output=json``
    object, an Arquivo.pt or Common Crawl NDJSON line, a ``sqlite3.Row``), or a
    sequence whose first field is the urlkey (a CDX line split on spaces, a row
    of ``output=json``, the ``wayback`` package's ``CdxRecord``). The value is
    returned exactly as given, even when ``urlkey_guess`` would spell it
    differently: the Archive's key is the join key.

    A sequence must have been fetched with the urlkey as its first field (the
    default field list); a row asked for with another field list has none.

    Raises ``ValueError`` when there is no urlkey: an unsplit line of text
    (split it first), a missing or empty field, a value that is not a string
    or that holds whitespace (a mis-split line), the header row of
    ``output=json`` (whose first field is the word ``urlkey``), or a value
    that is not shaped like a urlkey (a SURT host, then ``)``, then nothing or
    a path starting with ``/``): a timestamp, a URL or another header word.
    The shape is checked, never the spelling.
    """
    if isinstance(row, (str, bytes, bytearray)):
        raise ValueError("a CDX row is a mapping or a split line, not text: split the line first")
    if isinstance(row, Mapping) or (hasattr(row, "keys") and not isinstance(row, Sequence)):
        try:
            value = row["urlkey"]  # type: ignore[index]
        except (KeyError, IndexError, TypeError) as exc:
            raise ValueError("the CDX row has no 'urlkey' field") from exc
    elif isinstance(row, Sequence):
        if len(row) == 0:
            raise ValueError("the CDX row is empty")
        value = row[0]
    else:
        raise ValueError(f"not a CDX row: {type(row).__name__}")
    if not isinstance(value, str) or not value:
        raise ValueError(f"the CDX urlkey must be a non-empty string, got {value!r}")
    if any(char.isspace() for char in value):
        raise ValueError(f"a urlkey never holds whitespace; was the line split right? {value!r}")
    if value == "urlkey":
        raise ValueError("this is the header row of output=json, not a capture")
    host_part, paren, rest = value.partition(")")
    if not paren or not host_part or "/" in host_part or (rest and not rest.startswith("/")):
        raise ValueError(
            "the first field is not a urlkey (a SURT host, ')' and a path); "
            "fetch the row with urlkey as its first field"
        )
    return value


def _host_name(host_part: str) -> str:
    """The SURT host without its port."""
    if host_part.startswith("["):
        return host_part.split("]", 1)[0] + "]"
    return host_part.split(":", 1)[0]


def surt_prefix_matches(prefix: str, urlkey: str) -> bool:
    """True when ``urlkey`` falls under the SURT ``prefix``, matched at defined boundaries only.

    Both arguments are keys of one canonicaliser (CDX urlkeys, or keys from
    ``urlkey_guess``); they are compared as they are, without canonicalising
    either. The prefix takes one of three forms:

    - ``com,example,`` (ends in a comma, no ``)``): the domain. It covers the
      host ``com,example`` itself and every subdomain (``com,example,blog``),
      on any port, but never ``com,examples``.
    - ``com,example)`` or ``com,example)/``: that host (and port) exactly. It
      covers every key on it, but no subdomain and no other port
      (``com,example:8080)`` is a different host).
    - ``com,example)/foo/`` or ``com,example)/foo``: a path. It covers the
      key itself and keys that go on at a ``/`` or ``?`` boundary, so it covers
      ``com,example)/foo/bar`` and ``com,example)/foo?x=1`` but never
      ``com,example)/foobar`` or ``com,example)/foo.html``. The two spellings
      mean the same, because the canonicaliser keys the folder ``/foo/`` as
      ``/foo``. A prefix holding ``?`` matches the same path exactly, with a
      query that holds every ``name=value`` pair of the prefix's query, in
      any order and with any others beside them: ``/view?id=7`` covers
      ``/view?id=7&page=2`` and ``/view?action=print&id=7`` (keys sort their
      parameters, so order says nothing), but never ``/view?id=77``.

    Raises ``ValueError`` for an empty or non-string argument, a prefix in none
    of those forms (a URL, a bare ``com,example``), or a urlkey with no ``)``.
    """
    prefix = _text_arg(prefix, "prefix")
    urlkey = _text_arg(urlkey, "urlkey")
    host_part, paren, rest = urlkey.partition(")")
    if not paren or not host_part:
        raise ValueError(f"not a urlkey (no host followed by ')'): {urlkey!r}")

    if ")" not in prefix:
        if not prefix.endswith(",") or not prefix.rstrip(","):
            raise ValueError(f"a prefix is 'host)', 'host)/path' or a domain 'host,': {prefix!r}")
        name = _host_name(host_part)
        return name == prefix[:-1] or name.startswith(prefix)

    prefix_host, _, prefix_rest = prefix.partition(")")
    if not prefix_host:
        raise ValueError(f"the prefix has no host: {prefix!r}")
    if prefix_rest and not prefix_rest.startswith("/"):
        raise ValueError(f"after ')' a prefix holds a path starting with '/': {prefix!r}")
    if prefix_host != host_part:
        return False
    if prefix_rest in ("", "/"):
        return True
    if "?" in prefix_rest:
        prefix_path, _, prefix_query = prefix_rest.partition("?")
        key_path, _, key_query = rest.partition("?")
        if key_path != prefix_path:
            return False
        held = Counter(param for param in key_query.split("&") if param)
        wanted = Counter(param for param in prefix_query.split("&") if param)
        return all(held[param] >= count for param, count in wanted.items())
    stem = prefix_rest.rstrip("/") or "/"
    return rest == stem or rest.startswith(stem + "/") or rest.startswith(stem + "?")


def join_keys(url: str, cdx_row: Mapping[str, Any] | Sequence[Any] | None = None) -> dict[str, Any]:
    """The key columns of one exported row: the URL, the guess, and the CDX key when held.

    Returns ``{"url", "urlkey_guess", "urlkey", "resolved", "canonicaliser"}``.
    ``url`` is always the URL as given, so the Archive can recompute the key
    with its own canonicaliser. ``urlkey`` is the row's key copied byte for
    byte when a CDX row is given (``resolved`` True), else None (``resolved``
    False); a guess is never put in the ``urlkey`` column.

    Raises ``ValueError`` for a URL ``urlkey_guess`` refuses or a row
    ``urlkey_from_cdx`` refuses.
    """
    guess = urlkey_guess(url)
    held = urlkey_from_cdx(cdx_row) if cdx_row is not None else None
    return {
        "url": url,
        "urlkey_guess": guess,
        "urlkey": held,
        "resolved": held is not None,
        "canonicaliser": CANONICALISER_VERSION,
    }


def load_fixture_pairs(path: str | os.PathLike[str]) -> list[tuple[str, str]]:
    """The ``(url, urlkey)`` pairs of a fixture file, in file order.

    The file is UTF-8 text with one ``url urlkey`` pair per line, the two
    separated by whitespace (neither may hold any). Blank lines and lines whose
    first non-blank character is ``#`` are skipped. Raises ``ValueError`` for a
    ``path`` that is not a string or path, or for a line that does not hold
    exactly two fields (the message names the file and line number), and
    ``FileNotFoundError`` when the file does not exist.
    """
    if not isinstance(path, (str, os.PathLike)):
        raise ValueError(f"path must be a string or a path, got {type(path).__name__}")
    file = Path(path)
    pairs: list[tuple[str, str]] = []
    for number, line in enumerate(file.read_text(encoding="utf-8").split("\n"), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        fields = stripped.split()
        if len(fields) != 2:
            raise ValueError(f"{file}:{number}: expected 'url urlkey', found {len(fields)} fields")
        pairs.append((fields[0], fields[1]))
    return pairs
