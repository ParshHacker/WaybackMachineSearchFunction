"""Opt-out and opt-in signals for the open-licence export, failing closed.

A page may enter the export only when nothing its site said, then or now,
refuses it. This module turns what a site said into plain values and makes two
decisions from them:

- ``opted_out`` says whether a path is refused, and why, from the signals held
  at capture time and from a recent recheck of the host ("now");
- ``opted_in`` reports a written permission (rights/optin.yaml) or a machine
  opt-in signal present both at capture time and now.

Signals read:

- robots.txt under RFC 9309 (``parse_robots``, ``is_allowed``): groups naming
  an agent's product token are combined, else the "*" group applies; the
  longest matching rule wins and allow wins a tie; ``*`` and ``$`` wildcards;
  the path and query are matched. Status handling (``robots_outcome``) is
  stricter than the RFC where the export needs it: other 4xx, time-outs and
  more than five redirects exclude the host.
- Content Signals ("Content-Signal" lines in robots.txt, and the same field as
  an HTTP header), TDMRep (/.well-known/tdmrep.json, and the "tdm-reservation"
  and "tdm-policy" headers and meta elements), aipref ("Content-Usage" header
  and robots.txt field, value train-ai=n or y) and noindex (``<meta
  name="robots">`` and the X-Robots-Tag header).

Failing closed means: a value this module cannot read counts as the refusing
value, a missing answer now is an opt-out, and nothing here can clear a page
without a recheck. One thing is deliberately not an opt-out: a robots.txt or
tdmrep.json the store does not hold from capture time ("not_held") is no
capture-time evidence, neither a refusal nor a clearance.

Everything here is pure: no network, no store, no clock. The network recheck
that writes recheck.jsonl, and the store adapter that finds held captures, are
built later and call ``build_signals`` and ``at_capture``. The gate decides how
a written opt-in and an opt-out on the same page combine; this module reports
each.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from pastsearch import util
from pastsearch.voice import VOICE_KINDS

__all__ = [
    "AGENT_PATTERN",
    "MAX_REDIRECTS",
    "ROBOTS_OUTCOMES",
    "AgentEntry",
    "AiAgents",
    "HostCheck",
    "OptIn",
    "OptInEntry",
    "PageSignals",
    "RobotsGroup",
    "Signals",
    "at_capture",
    "build_signals",
    "content_signals",
    "host_cleared",
    "is_allowed",
    "load_ai_agents",
    "load_optin",
    "load_recheck",
    "opted_in",
    "opted_out",
    "page_signals",
    "parse_robots",
    "parse_tdmrep",
    "robots_outcome",
]

ROBOTS_OUTCOMES: tuple[str, ...] = ("rules", "no_rules", "disallow_all", "excluded", "not_held")
AGENT_PATTERN: re.Pattern[str] = re.compile(r"bot|crawl|spider|ai|gpt|llm|train", re.IGNORECASE)
MAX_REDIRECTS: int = 5

_TDMREP_OUTCOMES = ("rules", "no_rules", "excluded", "not_held")
_WHENS = ("capture", "now")
_RULE_KINDS = ("allow", "disallow")
_RECHECK_KINDS = ("robots", "tdmrep", "page")
_RECHECK_ERRORS = (None, "timeout", "network", "too_many_redirects")
_RECHECK_KEYS = frozenset(
    {
        "host",
        "kind",
        "url",
        "time",
        "status",
        "final_url",
        "redirects",
        "error",
        "body_sha256",
        "body",
    }
)
_OPTIN_KEYS = frozenset({"host", "path_prefix", "scope", "date", "evidence_sha256"})
_NAME_KEY_RE = re.compile(
    r"name|person|people|contact|e-?mail|phone|owner|author|sign|grant|request|by$|who",
    re.IGNORECASE,
)
_AGENT_KEYS = frozenset({"name", "purpose", "source_url", "read_on"})
_PURPOSES = ("ai", "search")
_TS14_RE = re.compile(r"[0-9]{14}")
_DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*")
_TOKEN_RE = re.compile(r"[a-z_-]+")
_PCT_RE = re.compile(r"%([0-9A-Fa-f]{2})")
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
# Directives of X-Robots-Tag and <meta name="robots"> that carry a value after a
# colon; any other "x: y" part names a user agent before its directive.
_VALUED_DIRECTIVES = frozenset(
    {"max-snippet", "max-image-preview", "max-video-preview", "unavailable_after"}
)
_NOINDEX_DIRECTIVES = frozenset({"noindex", "none"})
_CLOCK_SKEW_S = 60.0


# --------------------------------------------------------------------------
# Small checks shared by the parsers.


def _refuse_remote(path: str | os.PathLike[str]) -> Path:
    text = os.fspath(path)
    if not isinstance(text, str):
        raise ValueError("path must be a text path")
    if "://" in text:
        raise ValueError(f"remote inputs are refused: {text[:80]}")
    return Path(text)


def _require_ts14(value: object, what: str) -> str:
    if not isinstance(value, str) or not _TS14_RE.fullmatch(value) or util.to_ts14(value) != value:
        raise ValueError(f"{what} must be a 14-digit timestamp")
    return value


def _require_day(value: object, what: str) -> str:
    """A day as "YYYY-MM-DD"; a YAML date object is accepted and converted."""
    if isinstance(value, datetime):
        raise ValueError(f"{what} must be a day, not a time")
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str) or not _DAY_RE.fullmatch(value):
        raise ValueError(f"{what} must be a day written YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{what} is not a real day") from None
    return value


def _require_instant(value: object, what: str) -> str:
    """An ISO instant, returned in the form "YYYY-MM-DDTHH:MM:SSZ"."""
    if not isinstance(value, str) or "T" not in value:
        raise ValueError(f"{what} must be an ISO instant such as 2026-01-02T03:04:05Z")
    iso = util.to_iso(value)
    if iso is None:
        raise ValueError(f"{what} is not a readable instant")
    return iso


def _require_host(value: object, what: str = "host") -> str:
    if not isinstance(value, str):
        raise ValueError(f"{what} must be a string")
    host = value.strip().lower().rstrip(".")
    if not host or not _HOST_RE.fullmatch(host):
        raise ValueError(f"{what} must be a bare host name such as www.example.com")
    return host


def _require_path(value: object, what: str = "path") -> str:
    if not isinstance(value, str) or not value.startswith("/"):
        raise ValueError(f"{what} must be a string starting with '/'")
    return value


def _require_status(value: object, what: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 100 <= value <= 599:
        raise ValueError(f"{what} must be an HTTP status from 100 to 599, or None")
    return value


def _require_flag(value: object, what: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{what} must be a bool")
    return value


def _require_text_or_none(value: object, what: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{what} must be a string or None")
    return value


def _header_pairs(headers: object) -> list[tuple[str, str]]:
    """Headers as (lower-case name, value) pairs, from a mapping or a sequence of pairs."""
    if isinstance(headers, Mapping):
        items = list(headers.items())
    elif isinstance(headers, Sequence) and not isinstance(headers, (str, bytes)):
        items = list(headers)
    else:
        raise ValueError("headers must be a mapping or a sequence of (name, value) pairs")
    pairs: list[tuple[str, str]] = []
    for item in items:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise ValueError("each header must be a (name, value) pair")
        name, value = item
        if not isinstance(name, str) or not isinstance(value, str):
            raise ValueError("header names and values must be strings")
        pairs.append((name.strip().lower(), value))
    return pairs


def _path_covered(path: str, prefix: str) -> bool:
    """True when ``path`` starts with ``prefix`` at a "/" boundary."""
    if prefix == "/" or path == prefix:
        return True
    if prefix.endswith("/"):
        return path.startswith(prefix)
    return path.startswith(prefix + "/") or path.startswith(prefix + "?")


def _product_token(value: str) -> str | None:
    """The RFC 9309 product token of a user-agent value, lower case; "*" for the star."""
    text = value.strip()
    if text.startswith("*"):
        return "*"
    found = _TOKEN_RE.match(text.lower())
    return found.group(0) if found else None


# --------------------------------------------------------------------------
# robots.txt


@dataclass(frozen=True)
class RobotsGroup:
    """One group of a robots.txt file.

    ``agents`` holds the product tokens the group names, lower case ("*" for
    the star). ``rules`` holds ("allow" | "disallow", path pattern) pairs in
    file order. Bad values raise ValueError.
    """

    agents: tuple[str, ...]
    rules: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        agents = tuple(self.agents)
        if not agents or not all(
            isinstance(agent, str) and (agent == "*" or _TOKEN_RE.fullmatch(agent))
            for agent in agents
        ):
            raise ValueError("agents must be lower-case product tokens or '*'")
        rules = tuple(tuple(rule) for rule in self.rules)
        for rule in rules:
            if len(rule) != 2 or rule[0] not in _RULE_KINDS or not isinstance(rule[1], str):
                raise ValueError("rules must be ('allow' | 'disallow', pattern) pairs")
        object.__setattr__(self, "agents", agents)
        object.__setattr__(self, "rules", rules)


def _robots_lines(text: str) -> list[tuple[str, str]]:
    """(lower-case key, value) for each line of a robots.txt file that has a colon."""
    text = text.removeprefix("﻿")
    lines: list[tuple[str, str]] = []
    for raw in re.split(r"\r\n|\r|\n", text):
        line = raw.split("#", 1)[0]
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        lines.append((key.strip().lower(), value.strip()))
    return lines


def parse_robots(text: str) -> tuple[RobotsGroup, ...]:
    """Parse a robots.txt file into its groups (RFC 9309, section 2.1 and 2.2).

    A group starts at a "User-agent" line that follows a rule line (or the
    start of the file) and takes the "User-agent" lines that follow it
    directly; "Allow" and "Disallow" lines add rules to it. Rules before any
    user agent, rules with an empty path, comments after "#", and any other
    record (Sitemap, Crawl-delay, Content-Signal, ...) are ignored; other
    records do not end a group. A user-agent value is reduced to its product
    token (the leading letters, "_" and "-"), lower case; a value without one
    is skipped, and a group left without agents is dropped. The whole text is
    parsed, with no size limit, so no rule is lost. A non-string raises
    ValueError.
    """
    if not isinstance(text, str):
        raise ValueError("robots.txt text must be a string")
    groups: list[RobotsGroup] = []
    agents: list[str] = []
    rules: list[tuple[str, str]] = []
    in_group = False

    def close() -> None:
        if agents:
            groups.append(RobotsGroup(agents=tuple(dict.fromkeys(agents)), rules=tuple(rules)))

    for key, value in _robots_lines(text):
        if key == "user-agent":
            if rules:
                close()
                agents, rules = [], []
            in_group = True
            token = _product_token(value)
            if token is not None:
                agents.append(token)
        elif key in _RULE_KINDS:
            if in_group and value:
                rules.append((key, value))
    close()
    return tuple(groups)


def _normalise_octets(text: str) -> str:
    """RFC 9309 2.2.2: decode escapes of unreserved characters, upper-case the
    others, and percent-encode non-ASCII characters as UTF-8."""

    def unescape(found: re.Match[str]) -> str:
        char = chr(int(found.group(1), 16))
        return char if char in _UNRESERVED else "%" + found.group(1).upper()

    text = _PCT_RE.sub(unescape, text)
    out: list[str] = []
    for char in text:
        if ord(char) < 128:
            out.append(char)
        else:
            out.extend(f"%{byte:02X}" for byte in char.encode("utf-8"))
    return "".join(out)


@lru_cache(maxsize=4096)
def _pattern_regex(pattern: str) -> re.Pattern[str]:
    """A robots.txt path pattern as an anchored regex: ``*`` is any run, a final ``$`` the end."""
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    regex = ".*".join(re.escape(part) for part in _normalise_octets(body).split("*"))
    return re.compile(regex + (r"\Z" if anchored else ""), re.DOTALL)


def _matches(pattern: str, path: str) -> bool:
    return _pattern_regex(pattern).match(_normalise_octets(path)) is not None


def is_allowed(groups: Sequence[RobotsGroup], product_token: str, path: str) -> bool:
    """Whether robots.txt lets ``product_token`` fetch ``path`` (RFC 9309).

    The groups naming the token are combined into one; when none names it, the
    groups naming "*" are combined instead; when there is neither, everything
    is allowed. Among the rules that match the path (and query), the longest
    pattern wins, and allow wins a tie. "/robots.txt" itself is always
    allowed. ``product_token`` is reduced to its product token
    ("GPTBot/1.0" gives "gptbot") and ``path`` must start with "/"; anything
    else raises ValueError.
    """
    if isinstance(groups, (str, bytes)) or not isinstance(groups, Sequence):
        raise ValueError("groups must be a sequence of RobotsGroup")
    if not all(isinstance(group, RobotsGroup) for group in groups):
        raise ValueError("groups must be a sequence of RobotsGroup")
    if not isinstance(product_token, str):
        raise ValueError("product_token must be a string")
    token = _product_token(product_token)
    if token is None:
        raise ValueError("product_token holds no product token")
    path = _require_path(path)
    if path == "/robots.txt":
        return True
    chosen = [group for group in groups if token in group.agents]
    if not chosen:
        chosen = [group for group in groups if "*" in group.agents]
    best_length = -1
    allowed = True
    for group in chosen:
        for kind, pattern in group.rules:
            if not _matches(pattern, path):
                continue
            length = len(_normalise_octets(pattern))
            if length > best_length or (length == best_length and kind == "allow"):
                best_length = length
                allowed = kind == "allow"
    return allowed


def robots_outcome(
    status: int | None,
    *,
    redirects: int = 0,
    timed_out: bool = False,
    network_error: bool = False,
) -> str:
    """What a robots.txt request means for the export, in this order.

    - a time-out, or more than MAX_REDIRECTS redirects: "excluded";
    - a network error, or no status: "disallow_all" (RFC 9309 2.3.1.4);
    - 2xx: "rules" (the body is parsed);
    - 404 and 410: "no_rules";
    - other 4xx: "excluded" (stricter than the RFC);
    - 5xx: "disallow_all";
    - anything else (1xx, an unresolved 3xx): "excluded".

    It never returns "not_held"; only build_signals sets that. Bad argument
    types raise ValueError.
    """
    status = _require_status(status, "status")
    if isinstance(redirects, bool) or not isinstance(redirects, int) or redirects < 0:
        raise ValueError("redirects must be an int of 0 or more")
    timed_out = _require_flag(timed_out, "timed_out")
    network_error = _require_flag(network_error, "network_error")
    if timed_out or redirects > MAX_REDIRECTS:
        return "excluded"
    if network_error or status is None:
        return "disallow_all"
    if 200 <= status <= 299:
        return "rules"
    if status in (404, 410):
        return "no_rules"
    if 400 <= status <= 499:
        return "excluded"
    if 500 <= status <= 599:
        return "disallow_all"
    return "excluded"


def _preference_pairs(value: str) -> list[tuple[str, str]]:
    """``key=value`` members of a comma- or semicolon-separated list, lower case."""
    pairs: list[tuple[str, str]] = []
    for member in re.split(r"[,;]", value):
        if "=" not in member:
            continue
        key, _, item = member.partition("=")
        key = key.strip().lower()
        item = item.strip().strip('"').strip().lower()
        if key:
            pairs.append((key, item))
    return pairs


def _merge_signal(found: dict[str, str], key: str, value: str, refusing: str) -> None:
    """Keep one value per key; when two values differ, the refusing one stands."""
    if key in found and found[key] != value:
        found[key] = refusing
    else:
        found[key] = value


def content_signals(robots_text: str) -> dict[str, str]:
    """The Content Signals a robots.txt file states, as {signal: value}, lower case.

    Every "Content-Signal" line counts, in any group, for example
    ``Content-Signal: search=yes, ai-train=no`` gives {"search": "yes",
    "ai-train": "no"}. When one signal is given twice with different values,
    "no" wins. Values are kept as written; opted_out treats any ai-train value
    other than "yes" as a refusal. A non-string raises ValueError.
    """
    # [M] the robots.txt field name "Content-Signal" and its key=value list form
    if not isinstance(robots_text, str):
        raise ValueError("robots.txt text must be a string")
    found: dict[str, str] = {}
    for key, value in _robots_lines(robots_text):
        if key == "content-signal":
            for name, item in _preference_pairs(value):
                _merge_signal(found, name, item, "no")
    return found


def _robots_train_ai(robots_text: str) -> str | None:
    """The aipref train-ai preference of the "Content-Usage" lines of a robots.txt file.

    A preference scoped to a path ("Content-Usage: /a train-ai=y") counts host
    wide when it refuses and not at all when it allows, the fail-closed side.
    """
    # [M] the robots.txt field name "Content-Usage" and its optional leading path
    result: str | None = None
    for key, value in _robots_lines(robots_text):
        if key != "content-usage":
            continue
        scoped = value.startswith("/")
        prefs = value.split(None, 1)[1] if scoped and " " in value else ("" if scoped else value)
        for name, item in _preference_pairs(prefs):
            if name != "train-ai":
                continue
            if item != "y":
                result = "n"
            elif not scoped and result is None:
                result = "y"
    return result


# --------------------------------------------------------------------------
# Page-level signals.


@dataclass(frozen=True)
class PageSignals:
    """Signals a page carried in its headers and markup.

    ``ai_train`` is the Content Signals value ("yes" | "no"), ``tdm_reservation``
    the TDMRep reservation (0 | 1) and ``tdm_policy`` its policy URL,
    ``aipref_train_ai`` the aipref train-ai preference ("y" | "n"), each None
    when absent. ``noindex`` is True when the page asked not to be indexed.
    Bad values raise ValueError.
    """

    ai_train: str | None
    tdm_reservation: int | None
    tdm_policy: str | None
    aipref_train_ai: str | None
    noindex: bool

    def __post_init__(self) -> None:
        if self.ai_train not in (None, "yes", "no"):
            raise ValueError("ai_train must be 'yes', 'no' or None")
        reservation = self.tdm_reservation
        if reservation is not None and (isinstance(reservation, bool) or reservation not in (0, 1)):
            raise ValueError("tdm_reservation must be 0, 1 or None")
        _require_text_or_none(self.tdm_policy, "tdm_policy")
        if self.aipref_train_ai not in (None, "y", "n"):
            raise ValueError("aipref_train_ai must be 'y', 'n' or None")
        _require_flag(self.noindex, "noindex")


_NO_PAGE_SIGNALS = PageSignals(
    ai_train=None, tdm_reservation=None, tdm_policy=None, aipref_train_ai=None, noindex=False
)


def _has_noindex(value: str) -> bool:
    for part in value.split(","):
        directive = part.strip().lower()
        if ":" in directive:
            left, _, right = directive.partition(":")
            if left.strip() in _VALUED_DIRECTIVES:
                continue
            directive = right.strip()
        if directive in _NOINDEX_DIRECTIVES:
            return True
    return False


def _meta_pairs(html: str | bytes | None, content_type: str | None) -> list[tuple[str, str]]:
    """(lower-case name, content) of every ``<meta name=... content=...>`` of a page."""
    if html is None:
        return []
    if isinstance(html, bytes):
        from pastsearch.extract import decode_html

        html = decode_html(html, content_type)
    elif not isinstance(html, str):
        raise ValueError("html must be str, bytes or None")
    html = re.sub(r"^\s*<\?xml[^>]*\?>", "", html)
    if not html.strip():
        return []
    from lxml import etree
    from lxml import html as lxml_html

    try:
        root = lxml_html.document_fromstring(html)
    except (etree.ParserError, ValueError):
        return []
    pairs: list[tuple[str, str]] = []
    for meta in root.iter("meta"):
        name = meta.get("name")
        content = meta.get("content")
        if name is not None and content is not None:
            pairs.append((name.strip().lower(), content))
    return pairs


def _reservation(value: str) -> int:
    """A TDMRep reservation value; anything but "0" reads as 1, the refusing value."""
    return 0 if value.strip() == "0" else 1


def page_signals(
    headers: Mapping[str, str] | Sequence[tuple[str, str]], html: str | bytes | None
) -> PageSignals:
    """Read a page's opt-out and opt-in signals from its HTTP headers and HTML.

    - ai_train: a "Content-Signal" header's ai-train value; any value other
      than "yes" reads as "no".
    - tdm_reservation and tdm_policy: the "tdm-reservation" and "tdm-policy"
      headers and ``<meta name=...>`` elements. Any reservation other than "0"
      reads as 1, and 1 wins over 0.
    - aipref_train_ai: the "Content-Usage" header's train-ai value; any value
      other than "y" reads as "n", and "n" wins.
    - noindex: "noindex" or "none" in ``<meta name="robots">`` or in an
      X-Robots-Tag header, with or without an agent prefix.

    ``headers`` is a mapping or a sequence of (name, value) pairs, names in any
    case. ``html`` may be None. Bad types raise ValueError.
    """
    # [M] header and meta names: "Content-Signal", "tdm-reservation", "tdm-policy",
    # "Content-Usage" (aipref train-ai=y|n)
    pairs = _header_pairs(headers)
    content_type = next((value for name, value in pairs if name == "content-type"), None)
    metas = _meta_pairs(html, content_type)
    ai_train: str | None = None
    reservation: int | None = None
    policy: str | None = None
    train_ai: str | None = None
    noindex = False
    for name, value in pairs:
        if name == "content-signal":
            for key, item in _preference_pairs(value):
                if key == "ai-train":
                    ai_train = "yes" if item == "yes" and ai_train != "no" else "no"
        elif name == "tdm-reservation":
            reservation = max(reservation or 0, _reservation(value))
        elif name == "tdm-policy" and policy is None and value.strip():
            policy = value.strip()
        elif name == "content-usage":
            for key, item in _preference_pairs(value):
                if key == "train-ai":
                    train_ai = "y" if item == "y" and train_ai != "n" else "n"
        elif name == "x-robots-tag" and _has_noindex(value):
            noindex = True
    for name, value in metas:
        if name == "tdm-reservation":
            reservation = max(reservation or 0, _reservation(value))
        elif name == "tdm-policy" and policy is None and value.strip():
            policy = value.strip()
        elif name == "robots" and _has_noindex(value):
            noindex = True
    return PageSignals(
        ai_train=ai_train,
        tdm_reservation=reservation,
        tdm_policy=policy,
        aipref_train_ai=train_ai,
        noindex=noindex,
    )


# --------------------------------------------------------------------------
# TDMRep


def _tdmrep_rule(entry: object) -> tuple[str, int, str | None] | None:
    if not isinstance(entry, dict):
        return None
    location = entry.get("location")
    reservation = entry.get("tdm-reservation")
    policy = entry.get("tdm-policy")
    if not isinstance(location, str) or not location.strip():
        return None
    if isinstance(reservation, str) and reservation.strip() in ("0", "1"):
        reservation = int(reservation.strip())
    if isinstance(reservation, bool) or reservation not in (0, 1):
        return None
    if policy is not None and not isinstance(policy, str):
        return None
    return (location.strip(), int(reservation), policy or None)


def parse_tdmrep(
    json_text: str | None, status: int | None
) -> tuple[tuple[tuple[str, int, str | None], ...], str]:
    """Parse a /.well-known/tdmrep.json answer into (rules, outcome).

    Each rule is (location pattern, reservation 0 or 1, policy URL or None).
    A 2xx answer whose body is a JSON array of objects with "location" and
    "tdm-reservation" gives the rules and "rules"; 404 gives no rules and
    "no_rules"; anything else (another status, no status, no body, JSON that
    does not parse, an entry of the wrong shape) gives no rules and
    "excluded". Bad argument types raise ValueError.
    """
    json_text = _require_text_or_none(json_text, "json_text")
    status = _require_status(status, "status")
    if status == 404:
        return ((), "no_rules")
    if status is None or not 200 <= status <= 299 or json_text is None:
        return ((), "excluded")
    try:
        data = json.loads(json_text.removeprefix("﻿"))
    except ValueError:
        return ((), "excluded")
    if not isinstance(data, list):
        return ((), "excluded")
    rules: list[tuple[str, int, str | None]] = []
    for entry in data:
        rule = _tdmrep_rule(entry)
        if rule is None:
            return ((), "excluded")
        rules.append(rule)
    return (tuple(rules), "rules")


def _tdmrep_location_matches(location: str, path: str) -> bool:
    if location.lower().startswith(("http://", "https://")):
        parts = urlsplit(location)
        location = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return _matches(location, path)


# --------------------------------------------------------------------------
# Signals at one time.


@dataclass(frozen=True)
class Signals:
    """Every opt-out and opt-in signal of one host and page at one time.

    ``when`` is "capture" (what the store holds from capture time) or "now"
    (a recheck). ``ts`` is that time as 14 digits. ``robots_outcome`` is one
    of ROBOTS_OUTCOMES, with the parsed ``groups`` when it is "rules".
    ``content_signals`` comes from robots.txt Content-Signal lines. ``tdmrep``
    holds (location pattern, reservation, policy) rules and ``tdmrep_outcome``
    is "rules", "no_rules", "excluded" or "not_held". "not_held" is only
    possible at capture time. Bad values raise ValueError.
    """

    when: str
    ts: str
    robots_outcome: str
    groups: tuple[RobotsGroup, ...]
    content_signals: dict[str, str]
    tdmrep: tuple[tuple[str, int, str | None], ...]
    tdmrep_outcome: str
    page: PageSignals

    def __post_init__(self) -> None:
        if self.when not in _WHENS:
            raise ValueError("when must be 'capture' or 'now'")
        _require_ts14(self.ts, "ts")
        if self.robots_outcome not in ROBOTS_OUTCOMES:
            raise ValueError(f"robots_outcome must be one of {ROBOTS_OUTCOMES}")
        if self.tdmrep_outcome not in _TDMREP_OUTCOMES:
            raise ValueError(f"tdmrep_outcome must be one of {_TDMREP_OUTCOMES}")
        if self.when == "now" and "not_held" in (self.robots_outcome, self.tdmrep_outcome):
            raise ValueError("'not_held' is only possible at capture time")
        groups = tuple(self.groups)
        if not all(isinstance(group, RobotsGroup) for group in groups):
            raise ValueError("groups must be RobotsGroup objects")
        if not isinstance(self.content_signals, Mapping) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in self.content_signals.items()
        ):
            raise ValueError("content_signals must map strings to strings")
        rules = tuple(tuple(rule) for rule in self.tdmrep)
        for rule in rules:
            if (
                len(rule) != 3
                or not isinstance(rule[0], str)
                or isinstance(rule[1], bool)
                or rule[1] not in (0, 1)
                or (rule[2] is not None and not isinstance(rule[2], str))
            ):
                raise ValueError("tdmrep rules must be (location, 0 | 1, policy | None)")
        if not isinstance(self.page, PageSignals):
            raise ValueError("page must be a PageSignals")
        object.__setattr__(self, "groups", groups)
        object.__setattr__(self, "content_signals", dict(self.content_signals))
        object.__setattr__(self, "tdmrep", rules)


def build_signals(
    *,
    when: str,
    ts: str,
    robots_status: int | None,
    robots_text: str | None,
    tdmrep_status: int | None,
    tdmrep_text: str | None,
    page_headers: Mapping[str, str] | Sequence[tuple[str, str]] = (),
    page_html: str | bytes | None = None,
    robots_redirects: int = 0,
    robots_timed_out: bool = False,
    robots_network_error: bool = False,
) -> Signals:
    """Build the Signals of one host and page at one time from plain inputs.

    robots.txt: at capture time, no status, no text, no redirect, no time-out
    and no network error mean the store holds no robots.txt from then, and the
    outcome is "not_held". Otherwise ``robots_outcome`` decides, except that a
    2xx answer whose text is None is "excluded" (rules that cannot be read
    refuse). A "rules" outcome parses the groups, the Content-Signal lines and
    the "Content-Usage" lines. With ``when`` "now" a missing answer is never
    "not_held": it is "disallow_all".

    tdmrep.json: at capture time, no status and no text give "not_held";
    otherwise ``parse_tdmrep`` decides, so a missing answer now is
    "excluded".

    The page signals come from ``page_signals(page_headers, page_html)``; a
    train-ai preference in robots.txt joins them, and "n" wins. ``when`` must
    be "capture" or "now" and ``ts`` 14 digits; bad values raise ValueError.
    """
    if when not in _WHENS:
        raise ValueError("when must be 'capture' or 'now'")
    ts = _require_ts14(ts, "ts")
    robots_status = _require_status(robots_status, "robots_status")
    robots_text = _require_text_or_none(robots_text, "robots_text")
    tdmrep_status = _require_status(tdmrep_status, "tdmrep_status")
    tdmrep_text = _require_text_or_none(tdmrep_text, "tdmrep_text")
    robots_timed_out = _require_flag(robots_timed_out, "robots_timed_out")
    robots_network_error = _require_flag(robots_network_error, "robots_network_error")
    if (
        isinstance(robots_redirects, bool)
        or not isinstance(robots_redirects, int)
        or robots_redirects < 0
    ):
        raise ValueError("robots_redirects must be an int of 0 or more")

    robots_not_held = (
        when == "capture"
        and robots_status is None
        and robots_text is None
        and robots_redirects == 0
        and not robots_timed_out
        and not robots_network_error
    )
    if robots_not_held:
        outcome = "not_held"
    else:
        outcome = robots_outcome(
            robots_status,
            redirects=robots_redirects,
            timed_out=robots_timed_out,
            network_error=robots_network_error,
        )
        if outcome == "rules" and robots_text is None:
            outcome = "excluded"
    groups: tuple[RobotsGroup, ...] = ()
    signals: dict[str, str] = {}
    robots_train_ai: str | None = None
    if outcome == "rules" and robots_text is not None:
        groups = parse_robots(robots_text)
        signals = content_signals(robots_text)
        robots_train_ai = _robots_train_ai(robots_text)

    if when == "capture" and tdmrep_status is None and tdmrep_text is None:
        tdmrep: tuple[tuple[str, int, str | None], ...] = ()
        tdmrep_outcome = "not_held"
    else:
        tdmrep, tdmrep_outcome = parse_tdmrep(tdmrep_text, tdmrep_status)

    page = page_signals(page_headers, page_html)
    if robots_train_ai is not None:
        merged = "n" if "n" in (robots_train_ai, page.aipref_train_ai) else "y"
        page = PageSignals(
            ai_train=page.ai_train,
            tdm_reservation=page.tdm_reservation,
            tdm_policy=page.tdm_policy,
            aipref_train_ai=merged,
            noindex=page.noindex,
        )
    return Signals(
        when=when,
        ts=ts,
        robots_outcome=outcome,
        groups=groups,
        content_signals=signals,
        tdmrep=tdmrep,
        tdmrep_outcome=tdmrep_outcome,
        page=page,
    )


def at_capture(**kwargs: Any) -> Signals:
    """``build_signals(when="capture", **kwargs)``: the signals held from capture time.

    A caller with no capture-time data passes None for the four status and
    text arguments, which gives "not_held" outcomes and empty page signals.
    Passing ``when`` raises ValueError.
    """
    if "when" in kwargs:
        raise ValueError("at_capture sets when='capture' itself")
    return build_signals(when="capture", **kwargs)


# --------------------------------------------------------------------------
# AI agents list.


@dataclass(frozen=True)
class AgentEntry:
    """One crawler of rights/ai_agents.json.

    ``name`` is its product token as published, ``purpose`` is "ai" (an AI or
    training crawler) or "search" (a general search crawler), ``source_url``
    is where the token was read and ``read_on`` the day it was read. Bad
    values raise ValueError.
    """

    name: str
    purpose: str
    source_url: str
    read_on: str

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or _product_token(self.name) in (None, "*"):
            raise ValueError("an agent name must hold a product token")
        if self.purpose not in _PURPOSES:
            raise ValueError(f"purpose must be one of {_PURPOSES}")
        if not isinstance(self.source_url, str) or not self.source_url.lower().startswith(
            ("http://", "https://")
        ):
            raise ValueError("source_url must be an http(s) URL")
        _require_day(self.read_on, "read_on")


@dataclass(frozen=True)
class AiAgents:
    """The AI agents list: the day it was last updated and its entries."""

    updated_on: str
    entries: tuple[AgentEntry, ...]

    def __post_init__(self) -> None:
        _require_day(self.updated_on, "updated_on")
        entries = tuple(self.entries)
        if not all(isinstance(entry, AgentEntry) for entry in entries):
            raise ValueError("entries must be AgentEntry objects")
        object.__setattr__(self, "entries", entries)


def _tokens_of(agents: AiAgents, purpose: str) -> frozenset[str]:
    return frozenset(
        token
        for entry in agents.entries
        if entry.purpose == purpose and (token := _product_token(entry.name)) is not None
    )


def load_ai_agents(
    path: str | os.PathLike[str], *, today: str, max_age_days: int = 180
) -> AiAgents:
    """Read rights/ai_agents.json and refuse it when it is too old.

    The file is ``{"updated_on": day, "agents": [{"name", "purpose",
    "source_url", "read_on"}]}`` with days written YYYY-MM-DD and purpose "ai"
    or "search". Unknown keys, a missing key, a bad value, one token listed
    with two purposes, an ``updated_on`` after ``today``, or an
    ``updated_on`` more than ``max_age_days`` before ``today`` raise
    ValueError. A remote path raises ValueError before anything is opened.
    """
    file = _refuse_remote(path)
    today = _require_day(today, "today")
    if isinstance(max_age_days, bool) or not isinstance(max_age_days, int) or max_age_days < 0:
        raise ValueError("max_age_days must be an int of 0 or more")
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"ai_agents file is not JSON: {exc.msg}") from None
    if not isinstance(data, dict) or set(data) != {"updated_on", "agents"}:
        raise ValueError("ai_agents file must hold exactly 'updated_on' and 'agents'")
    updated_on = _require_day(data["updated_on"], "updated_on")
    if not isinstance(data["agents"], list):
        raise ValueError("agents must be a list")
    entries: list[AgentEntry] = []
    purposes: dict[str, str] = {}
    for number, item in enumerate(data["agents"], start=1):
        if not isinstance(item, dict) or set(item) != _AGENT_KEYS:
            raise ValueError(f"agent {number} must hold exactly {sorted(_AGENT_KEYS)}")
        entry = AgentEntry(
            name=item["name"],
            purpose=item["purpose"],
            source_url=item["source_url"],
            read_on=item["read_on"],
        )
        token = _product_token(entry.name) or ""
        if purposes.setdefault(token, entry.purpose) != entry.purpose:
            raise ValueError(f"agent {entry.name!r} is listed with two purposes")
        entries.append(entry)
    age = (date.fromisoformat(today) - date.fromisoformat(updated_on)).days
    if age < 0:
        raise ValueError("ai_agents updated_on lies after today")
    if age > max_age_days:
        raise ValueError(
            f"ai_agents file is {age} days old, more than {max_age_days}: review it first"
        )
    return AiAgents(updated_on=updated_on, entries=tuple(entries))


# --------------------------------------------------------------------------
# Recheck file.


@dataclass(frozen=True)
class HostCheck:
    """The newest recheck of one host.

    ``checked_at`` is the ISO instant of the newest line used, and ``signals``
    the Signals built from the lines (``when`` "now"). Bad values raise
    ValueError.
    """

    host: str
    checked_at: str
    signals: Signals

    def __post_init__(self) -> None:
        object.__setattr__(self, "host", _require_host(self.host))
        object.__setattr__(self, "checked_at", _require_instant(self.checked_at, "checked_at"))
        if not isinstance(self.signals, Signals) or self.signals.when != "now":
            raise ValueError("signals must be a Signals with when='now'")


def _recheck_line(number: int, data: object) -> dict[str, Any]:
    where = f"recheck line {number}"
    if not isinstance(data, dict):
        raise ValueError(f"{where} is not a JSON object")
    if set(data) != _RECHECK_KEYS:
        raise ValueError(f"{where} must hold exactly {sorted(_RECHECK_KEYS)}")
    host = _require_host(data["host"], f"{where} host")
    if data["kind"] not in _RECHECK_KINDS:
        raise ValueError(f"{where} kind must be one of {_RECHECK_KINDS}")
    url = data["url"]
    if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
        raise ValueError(f"{where} url must be an http(s) URL")
    if (urlsplit(url).hostname or "").rstrip(".") != host:
        raise ValueError(f"{where} url does not belong to its host")
    when = _require_instant(data["time"], f"{where} time")
    status = _require_status(data["status"], f"{where} status")
    _require_text_or_none(data["final_url"], f"{where} final_url")
    redirects = data["redirects"]
    if isinstance(redirects, bool) or not isinstance(redirects, int) or redirects < 0:
        raise ValueError(f"{where} redirects must be an int of 0 or more")
    if data["error"] not in _RECHECK_ERRORS:
        raise ValueError(f"{where} error must be one of {_RECHECK_ERRORS}")
    digest = data["body_sha256"]
    if digest is not None and (not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest)):
        raise ValueError(f"{where} body_sha256 must be 64 lower-case hex digits or null")
    _require_text_or_none(data["body"], f"{where} body")
    return {
        "host": host,
        "kind": data["kind"],
        "time": when,
        "status": status,
        "redirects": redirects,
        "error": data["error"],
        "body": data["body"],
    }


def _request_args(line: dict[str, Any] | None) -> tuple[int | None, str | None, int, bool, bool]:
    """(status, body, redirects, timed_out, network_error) of one recheck line."""
    if line is None:
        return (None, None, 0, False, False)
    error = line["error"]
    redirects = line["redirects"]
    if error == "too_many_redirects":
        redirects = max(redirects, MAX_REDIRECTS + 1)
    status = None if error is not None else line["status"]
    body = line["body"] if error is None else None
    return (status, body, redirects, error == "timeout", error == "network")


def load_recheck(path: str | os.PathLike[str]) -> dict[str, HostCheck]:
    """Read recheck.jsonl into one HostCheck per host.

    Each line is a JSON object with exactly the keys host, kind ("robots" |
    "tdmrep" | "page"), url, time (ISO instant), status, final_url, redirects,
    error (null | "timeout" | "network" | "too_many_redirects"), body_sha256
    and body. Blank lines are skipped. For each host and kind the newest line
    is used (the later line on a tie); signals are built with ``when`` "now",
    so a host with no robots line is "disallow_all" and one with no tdmrep
    line is "excluded". The page line carries no headers or body, so the page
    signals now are empty. Any malformed line raises ValueError naming its
    number; a remote path raises ValueError before anything is opened.
    """
    file = _refuse_remote(path)
    newest: dict[tuple[str, str], tuple[datetime, dict[str, Any]]] = {}
    with file.open(encoding="utf-8") as handle:
        for number, raw in enumerate(handle, start=1):
            if not raw.strip():
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                raise ValueError(f"recheck line {number} is not JSON") from None
            line = _recheck_line(number, data)
            moment = util.parse_date(line["time"])
            if moment is None:  # pragma: no cover - _require_instant already read it
                raise ValueError(f"recheck line {number} time is not readable")
            key = (line["host"], line["kind"])
            if key not in newest or moment >= newest[key][0]:
                newest[key] = (moment, line)
    checks: dict[str, HostCheck] = {}
    for host in sorted({host for host, _ in newest}):
        used = {kind: newest[(host, kind)] for kind in _RECHECK_KINDS if (host, kind) in newest}
        checked_at = max(moment for moment, _ in used.values())
        robots = used.get("robots", (None, None))[1]
        tdmrep = used.get("tdmrep", (None, None))[1]
        status, body, redirects, timed_out, network_error = _request_args(robots)
        tdm_status, tdm_body, _, _, _ = _request_args(tdmrep)
        checked_iso = util.to_iso(checked_at)
        ts = util.to_ts14(checked_at)
        if checked_iso is None or ts is None:  # pragma: no cover - read above
            raise ValueError(f"recheck time for {host} is not readable")
        signals = build_signals(
            when="now",
            ts=ts,
            robots_status=status,
            robots_text=body,
            tdmrep_status=tdm_status,
            tdmrep_text=tdm_body,
            robots_redirects=redirects,
            robots_timed_out=timed_out,
            robots_network_error=network_error,
        )
        checks[host] = HostCheck(host=host, checked_at=checked_iso, signals=signals)
    return checks


# --------------------------------------------------------------------------
# Decisions.


def _require_signals(value: object, when: str, what: str) -> Signals:
    if not isinstance(value, Signals) or value.when != when:
        raise ValueError(f"{what} must be a Signals with when={when!r}")
    return value


def _require_check(value: object) -> HostCheck | None:
    if value is not None and not isinstance(value, HostCheck):
        raise ValueError("check must be a HostCheck or None")
    return value


def _robots_refuses(
    signals: Signals, path: str, ai: frozenset[str], search: frozenset[str]
) -> bool:
    outcome = signals.robots_outcome
    if outcome in ("excluded", "disallow_all"):
        return True
    if outcome != "rules":
        return False
    tokens = {"*"} | set(ai)
    for group in signals.groups:
        for token in group.agents:
            if token != "*" and AGENT_PATTERN.search(token) and token not in search:
                tokens.add(token)
    return any(not is_allowed(signals.groups, token, path) for token in sorted(tokens))


def _tdmrep_rules_for(signals: Signals, path: str) -> list[tuple[str, int, str | None]]:
    return [rule for rule in signals.tdmrep if _tdmrep_location_matches(rule[0], path)]


def _opt_out_reason(
    signals: Signals, path: str, ai: frozenset[str], search: frozenset[str]
) -> str | None:
    if _robots_refuses(signals, path, ai, search):
        return "robots"
    refusing_signal = "ai-train" in signals.content_signals and (
        signals.content_signals["ai-train"] != "yes"
    )
    if refusing_signal or signals.page.ai_train == "no":
        return "content_signals"
    if signals.tdmrep_outcome == "excluded" or signals.page.tdm_reservation == 1:
        return "tdmrep"
    if any(rule[1] == 1 for rule in _tdmrep_rules_for(signals, path)):
        return "tdmrep"
    if signals.page.aipref_train_ai == "n":
        return "aipref"
    if signals.page.noindex:
        return "noindex"
    return None


def opted_out(
    path: str, sig_capture: Signals, check: HostCheck | None, agents: AiAgents
) -> tuple[bool, str]:
    """Whether ``path`` (path and query) is opted out, as (True, reason) or (False, "").

    In this fixed order: no recheck (``check`` None) gives "no_recheck"; then
    the signals now, then those of capture time, each checked for robots
    (a disallow for "*", for any "ai" agent of ``agents``, or for any group
    token matching AGENT_PATTERN that is not a "search" agent; or an outcome of
    "excluded" or "disallow_all"), content_signals (ai-train other than
    "yes"), tdmrep (an "excluded" outcome, or reservation 1 for the path or in
    the page's headers), aipref (train-ai "n") and noindex. A capture-time
    "not_held" is no opt-out by itself, and a later change of mind never clears
    an earlier refusal. ``sig_capture`` is required (build it with at_capture
    from None values when nothing is held); a wrong type, a ``check`` whose
    signals are not "now", or a path not starting with "/" raises ValueError.
    """
    path = _require_path(path)
    sig_capture = _require_signals(sig_capture, "capture", "sig_capture")
    check = _require_check(check)
    if not isinstance(agents, AiAgents):
        raise ValueError("agents must be an AiAgents (load_ai_agents)")
    ai = _tokens_of(agents, "ai")
    search = _tokens_of(agents, "search")
    if check is None:
        return (True, "no_recheck")
    for signals in (check.signals, sig_capture):
        reason = _opt_out_reason(signals, path, ai, search)
        if reason is not None:
            return (True, reason)
    return (False, "")


def host_cleared(check: HostCheck | None, now: str, max_age_hours: int = 24) -> bool:
    """Whether a host's recheck clears it: present, robots readable, and fresh.

    True when ``check`` is not None, its robots outcome is neither "excluded"
    nor "disallow_all", and ``checked_at`` lies at most ``max_age_hours``
    before ``now`` (an ISO instant). A check stamped more than a minute after
    ``now`` is not trusted and does not clear. ``max_age_hours`` must be a
    positive int; bad values raise ValueError.
    """
    check = _require_check(check)
    now_iso = _require_instant(now, "now")
    if isinstance(max_age_hours, bool) or not isinstance(max_age_hours, int) or max_age_hours <= 0:
        raise ValueError("max_age_hours must be a positive int")
    if check is None:
        return False
    if check.signals.robots_outcome in ("excluded", "disallow_all"):
        return False
    now_at = util.parse_date(now_iso)
    checked = util.parse_date(check.checked_at)
    if now_at is None or checked is None:  # pragma: no cover - both validated
        return False
    age = (now_at - checked).total_seconds()
    return -_CLOCK_SKEW_S <= age <= max_age_hours * 3600


# --------------------------------------------------------------------------
# Opt-in.


@dataclass(frozen=True)
class OptInEntry:
    """A written opt-in of rights/optin.yaml: no names, only scope, day and evidence hash.

    ``host`` is a bare host name, ``path_prefix`` starts with "/", ``scope``
    describes what was granted, ``date`` is the day it was given and
    ``evidence_sha256`` the SHA-256 of the kept evidence (64 hex digits). Bad
    values raise ValueError.
    """

    host: str
    path_prefix: str
    scope: str
    date: str
    evidence_sha256: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "host", _require_host(self.host))
        _require_path(self.path_prefix, "path_prefix")
        if not isinstance(self.scope, str) or not self.scope.strip():
            raise ValueError("scope must be a non-empty string")
        object.__setattr__(self, "date", _require_day(self.date, "date"))
        digest = self.evidence_sha256
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest.lower()):
            raise ValueError("evidence_sha256 must be 64 hex digits")
        object.__setattr__(self, "evidence_sha256", digest.lower())


@dataclass(frozen=True)
class OptIn:
    """An opt-in found for a page: ``source`` "written" (with its entry) or "machine"."""

    host: str
    source: str
    entry: OptInEntry | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "host", _require_host(self.host))
        if self.source == "written":
            if not isinstance(self.entry, OptInEntry):
                raise ValueError("a written opt-in carries its OptInEntry")
        elif self.source == "machine":
            if self.entry is not None:
                raise ValueError("a machine opt-in has no entry")
        else:
            raise ValueError("source must be 'written' or 'machine'")


def load_optin(path: str | os.PathLike[str]) -> tuple[OptInEntry, ...]:
    """Read rights/optin.yaml: ``{"schema_version": 1, "entries": [...]}``.

    Each entry holds exactly host, path_prefix, scope, date and
    evidence_sha256. A key that could hold a name (name, contact, email,
    owner, author, signed_by, ...) is refused with its own message, any other
    unknown key too, and so is a missing or malformed evidence_sha256: all
    raise ValueError. A remote path raises ValueError before anything is
    opened.
    """
    file = _refuse_remote(path)
    try:
        data = yaml.safe_load(file.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        raise ValueError("optin file is not YAML") from None
    if not isinstance(data, dict) or set(data) != {"schema_version", "entries"}:
        raise ValueError("optin file must hold exactly 'schema_version' and 'entries'")
    if data["schema_version"] != 1 or isinstance(data["schema_version"], bool):
        raise ValueError("optin schema_version must be 1")
    if not isinstance(data["entries"], list):
        raise ValueError("optin entries must be a list")
    entries: list[OptInEntry] = []
    for number, item in enumerate(data["entries"], start=1):
        if not isinstance(item, dict):
            raise ValueError(f"optin entry {number} must be a mapping")
        for key in item:
            if not isinstance(key, str) or key in _OPTIN_KEYS:
                continue
            if _NAME_KEY_RE.search(key):
                raise ValueError(f"optin entry {number}: {key!r} could hold a name; none allowed")
            raise ValueError(f"optin entry {number}: unknown key {key!r}")
        if set(item) != _OPTIN_KEYS:
            missing = sorted(_OPTIN_KEYS - set(item))
            raise ValueError(f"optin entry {number} lacks {missing}")
        entries.append(
            OptInEntry(
                host=item["host"],
                path_prefix=item["path_prefix"],
                scope=item["scope"],
                date=item["date"],
                evidence_sha256=item["evidence_sha256"],
            )
        )
    return tuple(entries)


def _machine_kinds(signals: Signals, path: str) -> set[str]:
    """The machine opt-in signals present, by kind: ai_train, tdm and aipref."""
    kinds: set[str] = set()
    ai_train = {signals.content_signals.get("ai-train"), signals.page.ai_train} - {None}
    if ai_train == {"yes"}:
        kinds.add("ai_train")
    rules = _tdmrep_rules_for(signals, path)
    reservations = {rule[1] for rule in rules}
    if signals.page.tdm_reservation is not None:
        reservations.add(signals.page.tdm_reservation)
    open_with_policy = (signals.page.tdm_reservation == 0 and bool(signals.page.tdm_policy)) or any(
        rule[1] == 0 and rule[2] for rule in rules
    )
    if open_with_policy and 1 not in reservations and signals.tdmrep_outcome != "excluded":
        kinds.add("tdm")
    if signals.page.aipref_train_ai == "y":
        kinds.add("aipref")
    return kinds


def opted_in(
    host: str,
    path: str,
    sig_capture: Signals,
    check: HostCheck | None,
    registry: Sequence[OptInEntry],
    *,
    platform_hosts: frozenset[str] = frozenset(),
    voice_kind: str = "unknown",
) -> OptIn | None:
    """Report an opt-in for a page, or None.

    A written entry of ``registry`` for the same host whose path_prefix covers
    ``path`` (at a "/" boundary) gives OptIn(source="written"). Otherwise a
    machine signal (ai-train=yes, tdm-reservation 0 with a policy, aipref
    train-ai=y) counts only when the same kind is present both in
    ``sig_capture`` and in the recheck ``check``, never for a host in
    ``platform_hosts`` and never for a ``voice_kind`` of "personal"; it gives
    OptIn(source="machine"), which feeds the separate opt-in dataset only.
    This reports; whether an opt-out on the same page wins is the gate's
    decision. Bad argument types raise ValueError.
    """
    host = _require_host(host)
    path = _require_path(path)
    sig_capture = _require_signals(sig_capture, "capture", "sig_capture")
    check = _require_check(check)
    if isinstance(registry, (str, bytes)) or not isinstance(registry, Sequence):
        raise ValueError("registry must be a sequence of OptInEntry")
    if not all(isinstance(entry, OptInEntry) for entry in registry):
        raise ValueError("registry must be a sequence of OptInEntry")
    if not isinstance(platform_hosts, (frozenset, set)) or not all(
        isinstance(item, str) for item in platform_hosts
    ):
        raise ValueError("platform_hosts must be a frozenset of host names")
    if voice_kind not in VOICE_KINDS:
        raise ValueError(f"voice_kind must be one of {VOICE_KINDS}")
    for entry in registry:
        if entry.host == host and _path_covered(path, entry.path_prefix):
            return OptIn(host=host, source="written", entry=entry)
    if check is None or voice_kind == "personal":
        return None
    platforms = {item.strip().lower().rstrip(".") for item in platform_hosts}
    if util.host_matches(host, platforms) or host in platforms:
        return None
    if _machine_kinds(sig_capture, path) & _machine_kinds(check.signals, path):
        return OptIn(host=host, source="machine", entry=None)
    return None
