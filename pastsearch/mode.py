"""Which capabilities a request gets: the deployment mode and what each mode allows.

pastsearch runs in one of two modes (DESIGN section 2, invariant 6), named by
``Config.mode``:

``"shared"`` (the default)
    Other people may reach the server. No full text, no ``host_as_of``, no
    stored-copy or pywb playback, nothing queued for the worker from a
    question, no private lanes (Delicious, HN), no remote model, and the
    librarian's entailment check is mandatory.

``"local"``
    Only the operator. Everything above is allowed, and the entailment check
    may be switched off.

A server configured as "local" still serves a request in "local" mode only
when that request carries no proxy header and either presents the operator's
own token, or (only while no access token is configured at all) comes from a
loopback address and was addressed to this machine by name: a ``Host`` of
``localhost`` or a loopback address, no ``Origin`` or a loopback one, no
``Referer`` or a loopback one, and no ``Sec-Fetch-Site`` other than
``same-origin`` or ``none`` (``request_mode``). A request that names a proxy
in a header is "shared", and a web page the operator visits cannot reach local
mode through the operator's browser: DNS rebinding sends its own name as
``Host``, a cross-site POST carries its own ``Origin``, and a cross-site GET
(an image, a script, a link, a redirect) is marked by ``Sec-Fetch-Site`` or a
foreign ``Referer``.

Known limit: a proxy that adds no header cannot be told from the operator.
That covers plain TCP tunnels (``ssh -R``, socat, a stream proxy) and HTTP
reverse proxies too: nginx with ``proxy_pass http://127.0.0.1:8000`` sends no
forwarding header by default and rewrites ``Host`` to the upstream, so its
callers arrive from 127.0.0.1 with ``Host: 127.0.0.1:8000``. Such a
deployment must run in "shared" mode, or configure a token: once any token
exists (``tokens_configured``, or ``cfg.require_token``), "local" needs the
operator's own token and a loopback address alone gives "shared". The M1a
decision that a loopback bind needs no token rests on this.

This module works on plain values (a ``Config``, a header mapping or list of
pairs, a client address and a boolean) so it can be used by the HTTP routes,
the MCP tool list, the reading pane, the worker and the librarian alike.

It must never import a web framework, read the environment, touch the file
system or the network, or let a header grant anything: headers can only take
"local" away, never give it.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from pastsearch.config import MODES

__all__ = [
    "FORWARDING_HEADERS",
    "LOCAL",
    "MODES",
    "SHARED",
    "Caps",
    "capabilities",
    "check_startup",
    "has_forwarding_headers",
    "is_loopback_client",
    "request_mode",
]

# The two modes. MODES itself comes from config.py, so Config, voice.py and
# this module share one definition (a test checks it is (SHARED, LOCAL)).
SHARED = "shared"
LOCAL = "local"

# Header names (lower case) that mark a request as having passed through a
# proxy, a load balancer or a tunnel. The first four are the ones invariant 6
# names; the rest are other common proxy markers, refused for the same reason.
# Any name starting with "x-forwarded-" counts as well.
FORWARDING_HEADERS: tuple[str, ...] = (
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-real-ip",
    "via",
    "x-original-forwarded-for",
    "x-client-ip",
    "x-cluster-client-ip",
    "true-client-ip",
    "cf-connecting-ip",
    "fastly-client-ip",
    "x-forwarded",
    "forwarded-for",
    "x-envoy-external-address",
    "x-original-host",
    "cdn-loop",
    "x-azure-clientip",
)
_FORWARDING_PREFIX = "x-forwarded-"
_FORWARDING_SET = frozenset(FORWARDING_HEADERS)

_IPV4_LOOPBACK = ipaddress.IPv4Network("127.0.0.0/8")
_IPV6_LOOPBACK = ipaddress.IPv6Address("::1")
_PORT_RE = re.compile(r":[0-9]{1,5}")
# An Origin header: scheme and authority only (RFC 6454), no user info or path.
_ORIGIN_RE = re.compile(r"https?://([^/?#@\s]+)", re.IGNORECASE)
# A Referer header: an absolute URL; its authority (no user info) is what counts.
_REFERER_RE = re.compile(r"https?://([^/?#@\s]+)(?:[/?#]\S*)?", re.IGNORECASE)
# Sec-Fetch-Site values that mean the request did not come from another site.
_SAME_SITE_FETCH = frozenset({"same-origin", "none"})

PUBLIC_BIND_PROBLEM = "a public bind requires a token"
LOCAL_BIND_PROBLEM = "local mode on a non-loopback bind requires a token"
REQUIRE_TOKEN_PROBLEM = "require_token is on but no token is configured"


@dataclass(frozen=True)
class Caps:
    """What one request may do. Every flag is a plain boolean.

    ``full_text``: ``fetch`` may return the full stored text (else metadata and
    capped quotes). ``host_as_of``: the host enumeration route and tool exist.
    ``stored_playback``: the reading pane may show the stored copy or local
    pywb (else only the web.archive.org link). ``queue_from_questions``: gap
    actions from a question may be queued for the worker. ``private_lanes``:
    lanes whose licence keeps them on this machine (Delicious, HN) may be
    searched and their rows returned. ``remote_models``: this mode permits a
    remote model endpoint at all; the operator's per-profile opt-in (DESIGN
    section 6.1) is still required on top. ``verify_required``: the
    librarian's entailment check may not be switched off.
    """

    full_text: bool
    host_as_of: bool
    stored_playback: bool
    queue_from_questions: bool
    private_lanes: bool
    remote_models: bool
    verify_required: bool


_CAPS: Mapping[str, Caps] = {
    LOCAL: Caps(
        full_text=True,
        host_as_of=True,
        stored_playback=True,
        queue_from_questions=True,
        private_lanes=True,
        remote_models=True,
        verify_required=False,
    ),
    SHARED: Caps(
        full_text=False,
        host_as_of=False,
        stored_playback=False,
        queue_from_questions=False,
        private_lanes=False,
        remote_models=False,
        verify_required=True,
    ),
}


def capabilities(mode: str) -> Caps:
    """The capability flags of ``mode``, which must be exactly "shared" or "local".

    Anything else (another word, another case, a non-string) raises ValueError:
    an unknown mode must never fall through to either table.
    """
    if not isinstance(mode, str) or mode not in _CAPS:
        raise ValueError(f"mode must be one of {', '.join(MODES)}, got {mode!r}")
    return _CAPS[mode]


def is_loopback_client(client_host: str | None) -> bool:
    """True when ``client_host``, a peer address as the socket reports it, is this machine.

    Loopback is any IPv4 address in 127.0.0.0/8, the IPv6 address ``::1``
    (brackets allowed) and an IPv4-mapped IPv6 form of a 127/8 address
    (``::ffff:127.0.0.1``, which a dual-stack socket reports for an IPv4
    loopback peer). None, the empty string, names (``localhost``,
    ``testclient``) and every other address are not: a peer address comes from
    the kernel as a literal, so a doubtful value never counts. Anything but a
    string or None raises ValueError.
    """
    if client_host is None:
        return False
    if not isinstance(client_host, str):
        # The type only: the value may be an address (Starlette's (host, port) pair).
        raise ValueError(f"client_host must be text or None, got a {type(client_host).__name__}")
    host = client_host.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        mapped = address.ipv4_mapped
        if mapped is None:
            return address == _IPV6_LOOPBACK
        address = mapped
    return address in _IPV4_LOOPBACK


def _header_items(headers: Mapping[Any, Any] | Iterable[Any]) -> list[tuple[str, str | None]]:
    """Every ``(name, value)`` in ``headers``, names lower case; ValueError on a shape that is not headers.

    ``headers`` is a mapping of name to value (a dict, Starlette's ``Headers``)
    or an iterable of ``(name, value)`` pairs (an ASGI scope's raw headers).
    Names and values may be text or bytes (bytes are read as latin-1, as HTTP
    does); a value that is neither comes back as None. Error messages name
    the fault and the type only, never a value: headers carry tokens.
    """
    if headers is None or isinstance(headers, str | bytes):
        raise ValueError(
            "headers must be a mapping or a list of (name, value) pairs, "
            f"got a {type(headers).__name__}"
        )
    if isinstance(headers, Mapping):
        raw: list[tuple[Any, Any]] = list(headers.items())
    else:
        try:
            items = list(headers)
        except TypeError:
            raise ValueError(
                f"headers must be a mapping or a list of pairs, got a {type(headers).__name__}"
            ) from None
        raw = []
        for item in items:
            if not isinstance(item, tuple | list):
                raise ValueError(
                    f"a header must be a (name, value) pair, got a {type(item).__name__}"
                )
            if len(item) != 2:
                raise ValueError(
                    f"a header must be a (name, value) pair, got a {type(item).__name__} "
                    f"of {len(item)}"
                )
            raw.append((item[0], item[1]))
    pairs: list[tuple[str, str | None]] = []
    for name, value in raw:
        if isinstance(name, bytes):
            name = name.decode("latin-1")
        if not isinstance(name, str):
            raise ValueError(f"a header name must be text or bytes, got a {type(name).__name__}")
        if isinstance(value, bytes):
            value = value.decode("latin-1")
        pairs.append((name.strip().lower(), value if isinstance(value, str) else None))
    return pairs


def _loopback_authority(authority: str) -> bool:
    """True for ``localhost`` or a loopback address, with an optional port (``[::1]:8000``)."""
    text = authority.strip().lower()
    if text.startswith("["):
        close = text.find("]")
        if close == -1:
            return False
        host, rest = text[: close + 1], text[close + 1 :]
    else:
        host, colon, port = text.partition(":")
        rest = colon + port
    if rest and _PORT_RE.fullmatch(rest) is None:
        return False
    return host == "localhost" or is_loopback_client(host)


def _addressed_to_loopback(pairs: list[tuple[str, str | None]]) -> bool:
    """True when the request names this machine and nothing marks it as sent from another site.

    Every ``Host`` must name this machine, every ``Origin`` and ``Referer``
    must be absent or this machine, and every ``Sec-Fetch-Site`` must be
    absent, ``same-origin`` or ``none`` (typed by the operator). No ``Host``
    at all counts as this machine (HTTP/1.0 sends none, and DNS rebinding
    always sends one). ``Origin: null`` and any value that cannot be read
    count as foreign. A browser sends no ``Origin`` on a cross-site GET (an
    image, a script, a link, a redirect), so ``Sec-Fetch-Site`` and
    ``Referer`` are what mark one.
    """
    for name, value in pairs:
        if name == "host" and (value is None or not _loopback_authority(value)):
            return False
        if name in ("origin", "referer"):
            pattern = _ORIGIN_RE if name == "origin" else _REFERER_RE
            found = pattern.fullmatch(value.strip()) if value is not None else None
            if found is None or not _loopback_authority(found.group(1)):
                return False
        if name == "sec-fetch-site" and (
            value is None or value.strip().lower() not in _SAME_SITE_FETCH
        ):
            return False
    return True


def has_forwarding_headers(headers: Mapping[Any, Any] | Iterable[Any]) -> bool:
    """True when any header marks the request as proxied, whatever its value (even empty).

    The names are ``FORWARDING_HEADERS`` and any name starting with
    ``x-forwarded-``, compared without regard to case. ``headers`` is a mapping
    or an iterable of ``(name, value)`` pairs; any other shape raises ValueError.
    """
    return any(
        name in _FORWARDING_SET or name.startswith(_FORWARDING_PREFIX)
        for name, _ in _header_items(headers)
    )


def request_mode(
    cfg: Any,
    headers: Mapping[Any, Any] | Iterable[Any],
    client_host: str | None,
    is_operator: bool,
    *,
    tokens_configured: bool = False,
) -> str:
    """The mode this one request is served in: "local" or "shared".

    It is "local" only when all of these hold:

    - ``cfg.mode`` is "local";
    - the request carries no proxy header (``has_forwarding_headers``), not
      even an empty one;
    - either ``is_operator`` is True, meaning the request presented the
      operator's own token (checked by the caller, for example with
      ``KeyStore.authenticate``), or no access token is configured at all
      (``tokens_configured`` False and ``cfg.require_token`` not True),
      ``client_host`` is a loopback address (``is_loopback_client``) and the
      request was addressed to this machine: every ``Host`` header is
      ``localhost`` or a loopback address (any port), every ``Origin`` and
      ``Referer`` header, if there is one, is too, and every
      ``Sec-Fetch-Site`` header is ``same-origin`` or ``none``.

    In every other case it is "shared". A missing ``client_host`` counts as not
    loopback; a missing ``Host`` counts as this machine. The operator may
    therefore use local mode from another machine on their own network with
    their token, anything that names a proxy in a header is shared, a page in
    the operator's browser (DNS rebinding, a cross-site form, image or link)
    is shared without the token, and once any token exists (an issued one
    included) only the operator's token gives local mode, because a proxy
    that adds no header cannot be told from a loopback caller.
    ``tokens_configured`` is ``KeyStore.tokens_configured()``; it defaults to
    False for callers that predate it, and ``cfg.require_token`` True counts
    as a token configured (``check_startup`` refuses it otherwise). ``cfg`` is
    a ``Config`` or anything with a ``mode`` attribute. An unknown
    ``cfg.mode``, headers of the wrong shape, a ``client_host`` that is
    neither text nor None, or an ``is_operator`` or ``tokens_configured``
    that is not a bool raise ValueError.
    """
    configured = getattr(cfg, "mode", None)
    capabilities(configured)  # refuses an unknown mode
    if not isinstance(is_operator, bool):
        raise ValueError(f"is_operator must be True or False, got {is_operator!r}")
    if not isinstance(tokens_configured, bool):
        raise ValueError(f"tokens_configured must be True or False, got {tokens_configured!r}")
    pairs = _header_items(headers)  # read first: bad headers raise in any mode
    proxied = has_forwarding_headers(pairs)
    loopback = is_loopback_client(client_host)
    if configured != LOCAL or proxied:
        return SHARED
    if is_operator:
        return LOCAL
    if tokens_configured or getattr(cfg, "require_token", False) is True:
        return SHARED
    return LOCAL if loopback and _addressed_to_loopback(pairs) else SHARED


def check_startup(cfg: Any, tokens_configured: bool) -> list[str]:
    """Problems that must stop the server from starting; an empty list when it may start.

    ``tokens_configured`` is True when at least one access token exists (the
    operator's own ``PASTSEARCH_TOKEN`` or an unrevoked issued token, see
    ``KeyStore.tokens_configured``). The checks:

    - a bind address that is not loopback (``cfg.bind_is_loopback`` False)
      without a token: "a public bind requires a token";
    - mode "local" on such a bind without a token: refused as well, with its
      own message, because local mode would then rest on nothing;
    - ``cfg.require_token`` on with no token configured: nobody could call;
    - a mode other than "shared" or "local".

    ``cfg`` is a ``Config`` (or anything with ``mode``, ``bind_is_loopback``
    and ``require_token``). A ``tokens_configured`` that is not a bool raises
    ValueError.
    """
    if not isinstance(tokens_configured, bool):
        raise ValueError(f"tokens_configured must be True or False, got {tokens_configured!r}")
    problems: list[str] = []
    mode = getattr(cfg, "mode", None)
    if not isinstance(mode, str) or mode not in MODES:
        problems.append(f"mode must be one of {', '.join(MODES)}, got {mode!r}")
    loopback = bool(getattr(cfg, "bind_is_loopback", False))
    if not loopback and not tokens_configured:
        problems.append(PUBLIC_BIND_PROBLEM)
        if mode == LOCAL:
            problems.append(LOCAL_BIND_PROBLEM)
    if getattr(cfg, "require_token", False) is True and not tokens_configured:
        problems.append(REQUIRE_TOKEN_PROBLEM)
    return problems
