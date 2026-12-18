"""The demo: the whole serving layer over invented data (contract section 13).

``pastsearch demo`` serves the assembled app of ``serve.assemble`` with a
``tools.Retrieval`` built from the packaged files under
``pastsearch/data/demo/`` (``site.json``, ``pages.json`` and ``texts/``), so a
visitor can try the companion, every route, the MCP tools and the
OpenAI-compatible endpoint with no network and no data of their own.

Every page, date and result of the demo is invented, on example.com,
example.org and example.net. ``DemoRetrieval`` never touches ``app.net`` and
never stores a question: its answers are computed from the packaged data by
the rules of the real retrieval functions (period labels, voices, hit ids,
the licence gate, the exclusion ledger, the quote ceilings and the citation
check), and are deterministic, so the same call gives the same answer ids.

Failures can be shown on purpose. A request with the header
``X-Pastsearch-Demo-Fail`` (``DEMO_FAULT_HEADER``) set to one of
``DEMO_FAULTS`` makes ``search_past`` mark the remote lane ``arquivo`` as down
in its coverage, and makes ``fetch``, ``history`` and ``host_as_of`` fail the
way the Archive would (offline, rate limited, the daily limit used up, timed
out). ``FaultHeaderMiddleware`` reads the header into the request's scope
tags; ``DemoRetrieval`` reads them back through ``tools.current_tags()``.

This module names no retrieval module of Build 2 and imports ``serve`` only
inside ``build_demo`` and ``run_demo``.
"""

from __future__ import annotations

import argparse
import bisect
import contextlib
import dataclasses
import json
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unicodedata
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO
from urllib.parse import urlsplit

from starlette.types import ASGIApp, Receive, Scope, Send

from pastsearch import dating, envelope, httpsec, licences, net, tools, util, voice
from pastsearch.config import DAILY_LANE_NAMES, MODES, TOKEN_ENV, Config
from pastsearch.coverage import Coverage, render_coverage
from pastsearch.models import DATE_BASES, Hit, Page

if TYPE_CHECKING:
    import httpx

    from pastsearch.app import App
    from pastsearch.serve import Assembly

__all__ = [
    "DEMO_BANNER",
    "DEMO_FAULTS",
    "DEMO_FAULT_HEADER",
    "TOPICS",
    "UNKNOWN_FAULT_MESSAGE",
    "UNLIMITED_PLANS",
    "DemoAnswer",
    "DemoData",
    "DemoPage",
    "DemoQuote",
    "DemoRetrieval",
    "DemoServer",
    "DemoWindow",
    "FaultHeaderMiddleware",
    "build_demo",
    "load_demo_data",
    "main",
    "run_demo",
]

DEMO_FAULT_HEADER = "x-pastsearch-demo-fail"
DEMO_FAULTS: tuple[str, ...] = ("lane_down", "upstream_rate_limited", "budget_exhausted", "timeout")
DEMO_BANNER = "demo: every page and result here is invented; nothing is fetched from any archive"
UNKNOWN_FAULT_MESSAGE = (
    "unknown demo fault; use one of lane_down, upstream_rate_limited, budget_exhausted, timeout"
)
UNLIMITED_PLANS: Mapping[str, Mapping[str, int]] = {
    "anonymous": {"per_minute": 0, "per_day": 0},
    "free": {"per_minute": 0, "per_day": 0},
    "operator": {"per_minute": 0, "per_day": 0},
}
# The topics a demo page belongs to (pages.json "topic").
TOPICS: tuple[str, ...] = ("rainbarrels", "pinhole", "sourdough")

# --------------------------------------------------------------- fixed texts

# The lane that a demo fault marks in search_past, and what it says there.
_FAULT_LANE = "arquivo"
_FAULT_COVERAGE: Mapping[str, tuple[str, str]] = {
    "lane_down": ("skipped_offline", "offline"),
    "upstream_rate_limited": ("upstream_cooldown", "rate limited by the remote"),
    "budget_exhausted": ("skipped_budget", "daily request limit reached"),
    "timeout": ("timeout", "timed out"),
}
_RATE_LIMIT_PAUSE_S = 900.0
_LIVE_CHECK_REASON = "the demo has no live web"
_NOTE_SHARED_TEXT = "full text is shown in local mode only"
_NO_PERIOD_EVIDENCE = "No period evidence found in what was searched."
_PERIOD_HEADING = "Period evidence"
_LATER_HEADING = "Later copies of period pages (P3)"
_REPLAY_URL = "https://web.archive.org/web/{ts}/{url}"
_TRAIL_KINDS: tuple[str, ...] = ("outlink", "blogroll", "same_voice", "co_tagged")
_TRAIL_NOTES: Mapping[str, str] = {
    "outlink": "linked from the page",
    "blogroll": "listed in the page's blogroll",
    "same_voice": "same author voice",
    "co_tagged": "bookmarked with the same tags (Delicious)",
}
_FETCH_STEPS: tuple[str, ...] = ("live", "wayback", "commoncrawl", "local")
_PLAN_STATUSES: tuple[str, ...] = ("ready", "not_enabled", "not_ingested")
_PERIOD_LABELS: tuple[str, ...] = ("P1", "P2", "E")
_LATER_LABELS: tuple[str, ...] = ("P3",)
_TIER_ORDER: Mapping[str, tuple[str, ...]] = {
    "gated": tuple(dating.PERIOD_ORDER),
    "brief": ("P1", "P2", "P3", "E", "B", "L", "U"),
}
_RULES: tuple[str, ...] = (
    "unknown_page",
    "not_exact",
    "excluded",
    "licence",
    "label_mismatch",
    "wrong_section",
    "over_ceiling",
    "opening",
    "numbering",
)
_MESSAGES: Mapping[str, str] = {
    "unknown_page": "the cited page is not in the store, or the stored page has another address",
    "not_exact": "the quote is not the exact stored text at its position",
    "excluded": "the cited capture is excluded from this service",
    "licence": "the cited page's source is not served in this mode",
    "label_mismatch": "the period label does not follow from the page's dates and the window",
    "wrong_section": "the quote is in the wrong section for its period label",
    "over_ceiling": "the quote is over a quote limit of this mode",
    "opening": "the opening sentence does not match the period evidence quoted",
    "numbering": "the citation numbers are not 1 to k in order",
}

# Limits, as the real tools have them.
_MAX_QUERY_CHARS = 500
_MAX_LIMIT = 100
_MAX_TIMELINE_LIMIT = 500
_MAX_TRAILS = 100
_MAX_FETCH_CHARS = 200_000
_MAX_CDX_LIMIT = 10_000
_MAX_HOST_PAGES = 500
_MAX_BUCKETS = 600
_MAX_TERMS = 10
_MONTH_GRAIN_MONTHS = 24
_LOCAL_QUOTE_WORDS = 60
_LOCAL_QUOTES_PER_RESULT = 3
_CO_TAG_MIN_SHARED = 2
_CO_TAG_TOP = 5
_MAX_ANSWERS = 1000
_MAX_SNIPPET_CHARS = 300
_MAX_TAGS = 5

_WORD_RE = re.compile(r"\S+")
_TERM_RE = re.compile(r"\w{3,}")
_PAGE_ID_RE = re.compile(r"p[0-9]{2}")
_CAPTURE_TS_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TS14_RE = re.compile(r"[0-9]{14}")
_DIGEST_RE = re.compile(r"[A-Z2-7]{32}")
_TAG_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,23}")
_REPLAY_TS_RE = re.compile(
    r"^/(?:noFrame/replay|[^/?#]+)/(?P<ts>[0-9]{4,14})[a-z_]*/+https?:/+", re.IGNORECASE
)
_HOST_CHARS_RE = re.compile(r"[/:?#@\s\\]")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_EXAMPLE_DOMAINS: tuple[str, ...] = ("example.com", "example.org", "example.net")
_LABEL_RANK = {label: rank for rank, label in enumerate(dating.PERIOD_ORDER)}

_PAGE_KEYS: tuple[str, ...] = (
    "id",
    "url",
    "title",
    "topic",
    "lane",
    "source",
    "capture_ts",
    "dateline",
    "date_basis",
    "snippet",
    "text",
    "evidence",
    "n_users",
    "tags",
    "outlinks",
    "captures",
)
_CAPTURE_KEYS: tuple[str, ...] = ("timestamp", "digest", "statuscode", "length")
_ANSWER_KEYS: tuple[str, ...] = (
    "question",
    "window",
    "mode",
    "opening",
    "period",
    "later_copies",
    "notes",
    "coverage",
)


# ===================================================================== data


@dataclass(frozen=True)
class DemoPage:
    """One invented page: the keys of a ``pages.json`` record, with ``text`` the loaded text.

    ``text`` is the page's stored text (None when it has none), not the file
    name. ``evidence``, ``n_users`` and ``tags`` are set for Delicious pages
    only. ``captures`` are oldest first, each ``{"timestamp", "digest",
    "statuscode", "length"}``. ``load_demo_data`` checks every rule; the
    class itself does not.
    """

    id: str
    url: str
    title: str | None
    topic: str
    lane: str
    source: str
    capture_ts: str | None
    dateline: str | None
    date_basis: str
    snippet: str | None
    text: str | None
    evidence: Mapping[str, Any] | None
    n_users: int | None
    tags: tuple[str, ...] | None
    outlinks: tuple[str, ...]
    captures: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True)
class DemoData:
    """The packaged demo: the notice, the example asks, the lane plans per mode and the pages.

    ``examples`` are ``{"query", "date_from", "date_to"}`` mappings; ``lanes``
    are the ``site.json`` lane records in their order; ``pages`` are in the
    order of ``pages.json`` (a page's ``page_id`` is its 1-based position).
    """

    notice: str
    examples: tuple[Mapping[str, str | None], ...]
    lanes: tuple[Mapping[str, Any], ...]
    pages: tuple[DemoPage, ...]


def _rule(file: str, rule: str) -> ValueError:
    """The ``ValueError`` of a broken data file: the file and the rule, never a page's content."""
    return ValueError(f"demo data {file}: {rule}")


def _read_json(folder: Traversable, name: str) -> Any:
    try:
        text = folder.joinpath(name).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise _rule(name, "the file cannot be read as UTF-8 text") from None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        raise _rule(name, "the file is not valid JSON") from None


def _is_example_host(url: str) -> bool:
    host = util.host_of(url).lower()
    return any(host == domain or host.endswith("." + domain) for domain in _EXAMPLE_DOMAINS)


def _is_text_or_none(value: object) -> bool:
    return value is None or isinstance(value, str)


def _whole_number(value: object, low: int = 0) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= low


def _check_site(site: object) -> tuple[str, tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]:
    """``(notice, examples, lanes)`` of a ``site.json`` value; ValueError naming the rule."""
    name = "site.json"
    if not isinstance(site, dict):
        raise _rule(name, "the file must hold one object")
    if set(site) != {"schema", "notice", "examples", "lanes"}:
        raise _rule(name, "the keys must be exactly schema, notice, examples and lanes")
    if site["schema"] != 1 or isinstance(site["schema"], bool):
        raise _rule(name, "schema must be 1")
    notice = site["notice"]
    if (
        not isinstance(notice, str)
        or not notice.strip()
        or notice.splitlines() != [notice]
        or len(notice) > 300
    ):
        raise _rule(name, "notice must be one line of 1 to 300 characters")
    examples = site["examples"]
    if not isinstance(examples, list) or not 1 <= len(examples) <= 6:
        raise _rule(name, "examples must be a list of 1 to 6 example asks")
    checked_examples: list[dict[str, Any]] = []
    for example in examples:
        if not isinstance(example, dict) or set(example) != {"query", "date_from", "date_to"}:
            raise _rule(name, "an example must hold exactly query, date_from and date_to")
        query = example["query"]
        if not isinstance(query, str) or not query.strip() or len(query) > 200:
            raise _rule(name, "an example query must be 1 to 200 characters of text")
        if not _is_text_or_none(example["date_from"]) or not _is_text_or_none(example["date_to"]):
            raise _rule(name, "an example's dates must be text or null")
        try:
            DemoWindow.of(example["date_from"], example["date_to"], require=True)
        except ValueError:
            raise _rule(name, "an example's dates must make a readable window") from None
        checked_examples.append(dict(example))
    lanes = site["lanes"]
    if not isinstance(lanes, list):
        raise _rule(name, "lanes must be a list")
    if [lane.get("name") if isinstance(lane, dict) else None for lane in lanes] != list(
        tools.LANE_NAMES
    ):
        raise _rule(name, "lanes must name every lane of tools.LANE_NAMES once, in that order")
    checked_lanes: list[dict[str, Any]] = []
    for lane in lanes:
        if set(lane) != {"name", "remote", "shared", "local"}:
            raise _rule(name, "a lane must hold exactly name, remote, shared and local")
        if not isinstance(lane["remote"], bool):
            raise _rule(name, "a lane's remote must be true or false")
        for mode in MODES:
            plan = lane[mode]
            if not isinstance(plan, dict) or set(plan) != {"status", "reason"}:
                raise _rule(name, "a lane plan must hold exactly status and reason")
            if plan["status"] not in _PLAN_STATUSES:
                raise _rule(name, "a lane plan's status must be ready, not_enabled or not_ingested")
            reason = plan["reason"]
            if not isinstance(reason, str) or reason.splitlines() not in ([reason], []):
                raise _rule(name, "a lane plan's reason must be one line of text")
            if (plan["status"] == "ready") != (reason == ""):
                raise _rule(name, "a ready lane has an empty reason and any other lane a reason")
        checked_lanes.append(json.loads(json.dumps(lane)))
    return notice, tuple(checked_examples), tuple(checked_lanes)


def _check_captures(value: object, capture_ts: str | None) -> tuple[dict[str, Any], ...]:
    name = "pages.json"
    if not isinstance(value, list) or not value:
        raise _rule(name, "captures must be a non-empty list")
    rows: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict) or set(item) != set(_CAPTURE_KEYS):
            raise _rule(name, "a capture must hold exactly timestamp, digest, statuscode, length")
        stamp = item["timestamp"]
        if (
            not isinstance(stamp, str)
            or not _TS14_RE.fullmatch(stamp)
            or util.parse_date(stamp) is None
        ):
            raise _rule(name, "a capture timestamp must be 14 digits naming a real time")
        if not isinstance(item["digest"], str) or not _DIGEST_RE.fullmatch(item["digest"]):
            raise _rule(name, "a capture digest must be 32 base32 characters")
        if item["statuscode"] != "200":
            raise _rule(name, 'a capture statuscode must be "200"')
        if not _whole_number(item["length"]):
            raise _rule(name, "a capture length must be a whole number of at least 0")
        rows.append(dict(item))
    stamps = [row["timestamp"] for row in rows]
    if stamps != sorted(set(stamps)):
        raise _rule(name, "captures must be oldest first, each time once")
    if capture_ts is not None and util.to_ts14(capture_ts) not in stamps:
        raise _rule(name, "one capture must have exactly the page's capture_ts")
    return tuple(rows)


def _check_page(
    item: object, folder: Traversable, sources: Mapping[str, Any]
) -> tuple[DemoPage, list[str]]:
    """One page record as a ``DemoPage`` and its outlinks (checked later); ValueError otherwise."""
    name = "pages.json"
    if not isinstance(item, dict) or set(item) != set(_PAGE_KEYS):
        raise _rule(name, f"a page must hold exactly the keys {', '.join(_PAGE_KEYS)}")
    page_id = item["id"]
    if not isinstance(page_id, str) or not _PAGE_ID_RE.fullmatch(page_id):
        raise _rule(name, "a page id must match p followed by two digits")
    url = item["url"]
    if (
        not isinstance(url, str)
        or urlsplit(url).scheme not in ("http", "https")
        or not util.host_of(url)
    ):
        raise _rule(name, "a page url must be an http(s) address with a host")
    if not _is_example_host(url):
        raise _rule(name, "a page url must be on example.com, example.org or example.net")
    if not _is_text_or_none(item["title"]):
        raise _rule(name, "a page title must be text or null")
    if item["topic"] not in TOPICS:
        raise _rule(name, f"a page topic must be one of {', '.join(TOPICS)}")
    if item["lane"] not in tools.LANE_NAMES:
        raise _rule(name, "a page lane must be one of tools.LANE_NAMES")
    if item["source"] not in sources:
        raise _rule(name, "a page source must be a source id of sources.json")
    capture_ts = item["capture_ts"]
    if capture_ts is not None and (
        not isinstance(capture_ts, str)
        or not _CAPTURE_TS_RE.fullmatch(capture_ts)
        or util.parse_date(capture_ts) is None
    ):
        raise _rule(name, "a page capture_ts must be YYYY-MM-DDTHH:MM:SSZ or null")
    dateline = item["dateline"]
    if dateline is not None and (
        not isinstance(dateline, str)
        or not _DAY_RE.fullmatch(dateline)
        or util.parse_date(dateline) is None
    ):
        raise _rule(name, "a page dateline must be YYYY-MM-DD or null")
    if item["date_basis"] not in DATE_BASES:
        raise _rule(name, "a page date_basis must be one of models.DATE_BASES")
    snippet = item["snippet"]
    if snippet is not None and (
        not isinstance(snippet, str) or not snippet.strip() or len(snippet) > _MAX_SNIPPET_CHARS
    ):
        raise _rule(name, f"a page snippet must be 1 to {_MAX_SNIPPET_CHARS} characters or null")
    text: str | None = None
    if item["text"] is not None:
        if item["text"] != f"texts/{page_id}.txt":
            raise _rule(name, "a page text must be texts/<id>.txt or null")
        try:
            text = folder.joinpath("texts", f"{page_id}.txt").read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            raise _rule(name, "a page text file must exist and be UTF-8 text") from None
        if not text.strip():
            raise _rule(name, "a page text file must hold some words")
        if snippet is not None and snippet not in text:
            raise _rule(name, "the snippet of a page with text must be an exact substring of it")
    delicious = item["lane"] == "delicious"
    evidence = item["evidence"]
    if evidence is not None:
        if not delicious:
            raise _rule(name, "evidence is for Delicious pages only")
        if (
            not isinstance(evidence, dict)
            or set(evidence) != {"date", "basis", "count"}
            or not isinstance(evidence["date"], str)
            or not _DAY_RE.fullmatch(evidence["date"])
            or util.parse_date(evidence["date"]) is None
            or evidence["basis"] != "bookmark"
            or not _whole_number(evidence["count"], 1)
        ):
            raise _rule(name, 'evidence must be {"date": YYYY-MM-DD, "basis": "bookmark", "count"}')
    n_users = item["n_users"]
    if n_users is not None:
        if not delicious:
            raise _rule(name, "n_users is for Delicious pages only")
        if not _whole_number(n_users):
            raise _rule(name, "n_users must be a whole number of at least 0 or null")
    tags = item["tags"]
    if tags is not None:
        if not delicious:
            raise _rule(name, "tags are for Delicious pages only")
        if (
            not isinstance(tags, list)
            or len(tags) > _MAX_TAGS
            or not all(isinstance(tag, str) and _TAG_RE.fullmatch(tag) for tag in tags)
        ):
            raise _rule(name, f"tags must be up to {_MAX_TAGS} short lower-case tags or null")
    outlinks = item["outlinks"]
    if not isinstance(outlinks, list) or not all(isinstance(link, str) for link in outlinks):
        raise _rule(name, "outlinks must be a list of URLs")
    captures = _check_captures(item["captures"], capture_ts)
    page = DemoPage(
        id=page_id,
        url=url,
        title=item["title"],
        topic=item["topic"],
        lane=item["lane"],
        source=item["source"],
        capture_ts=capture_ts,
        dateline=dateline,
        date_basis=item["date_basis"],
        snippet=snippet,
        text=text,
        evidence=None if evidence is None else dict(evidence),
        n_users=n_users,
        tags=None if tags is None else tuple(tags),
        outlinks=tuple(outlinks),
        captures=captures,
    )
    return page, list(outlinks)


def load_demo_data(*, root: Traversable | Path | None = None) -> DemoData:
    """Read ``site.json``, ``pages.json`` and the texts; every rule of contract 13.1 checked.

    ``root`` is the folder holding the three (default: the packaged
    ``pastsearch/data/demo``; tests pass a broken copy). Raises
    ``ValueError("demo data <file>: <rule>")`` naming the file and the rule
    when a file breaks one: a missing or unreadable file, a key that is
    missing or unknown, a page id, url (http(s) on an example domain), topic,
    lane, source, capture time, dateline, date basis, snippet (at most 300
    characters, an exact substring of the page's text), text file, Delicious
    field (evidence, n_users, tags on a Delicious page only), outlink (another
    demo page) or capture list (14-digit times, oldest first, base32 digests,
    status "200", one at ``capture_ts``) that breaks its rule, a repeated id
    or address, or fewer than one page. The message never quotes a page.
    """
    folder: Traversable = (
        resources.files("pastsearch.data").joinpath("demo") if root is None else root
    )
    notice, examples, lanes = _check_site(_read_json(folder, "site.json"))
    data = _read_json(folder, "pages.json")
    name = "pages.json"
    if not isinstance(data, dict) or set(data) != {"schema", "pages"}:
        raise _rule(name, "the file must hold one object with exactly schema and pages")
    if data["schema"] != 1 or isinstance(data["schema"], bool):
        raise _rule(name, "schema must be 1")
    if not isinstance(data["pages"], list) or not data["pages"]:
        raise _rule(name, "pages must be a non-empty list")
    sources = licences.load_sources()
    pages: list[DemoPage] = []
    links: list[list[str]] = []
    ids: set[str] = set()
    keys: set[str] = set()
    for item in data["pages"]:
        page, outlinks = _check_page(item, folder, sources)
        if page.id in ids:
            raise _rule(name, "page ids must be unique")
        key = util.url_key(page.url)
        if key in keys:
            raise _rule(name, "page urls must be unique")
        ids.add(page.id)
        keys.add(key)
        pages.append(page)
        links.append(outlinks)
    for page, outlinks in zip(pages, links, strict=True):
        own = util.url_key(page.url)
        for link in outlinks:
            key = util.url_key(link) if isinstance(link, str) else ""
            if key not in keys or key == own:
                raise _rule(name, "an outlink must be the url of another demo page")
    return DemoData(
        notice=notice,
        examples=tuple(dict(example) for example in examples),
        lanes=tuple(lanes),
        pages=tuple(pages),
    )


# ==================================================================== window


def _raw_bound(value: object, what: str) -> str | None:
    """A window bound as text (None: open); ValueError for a type that is not a date."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{what} must be a date, got {value!r}")
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, datetime):
        return util.to_iso(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, int):
        return str(value)
    raise ValueError(f"{what} must be a date, got {type(value).__name__}")


def _window_bounds(
    raw_from: str | None, raw_to: str | None
) -> tuple[datetime | None, datetime | None]:
    start = end = None
    if raw_from is not None:
        start = util.parse_date(raw_from)
        if start is None:
            raise ValueError(f"date_from is not a readable date: {raw_from!r}")
    if raw_to is not None:
        end = util.parse_date(raw_to, end=True)
        if end is None:
            raise ValueError(f"date_to is not a readable date: {raw_to!r}")
        if (end.hour, end.minute, end.second, end.microsecond) == (0, 0, 0, 0):
            end = util.end_of_day(end)
    if (
        start is not None
        and end is not None
        and start.replace(microsecond=0) > end.replace(microsecond=0)
    ):
        raise ValueError(f"the window ends before it starts: {raw_from!r} to {raw_to!r}")
    return start, end


def _ymd(value: datetime | None) -> str | None:
    return None if value is None else f"{value.year:04d}-{value.month:02d}-{value.day:02d}"


@dataclass(frozen=True)
class DemoWindow:
    """The period a question asks about, with the semantics of Build 2's ``lanes.Window``.

    ``raw_from`` and ``raw_to`` are the bounds as text (None: open); ``start``
    is the first instant of the period ``raw_from`` names and ``end`` the last
    second of the period ``raw_to`` names (an upper bound at midnight UTC
    means that whole day). Build it with ``DemoWindow.of``.
    """

    raw_from: str | None
    raw_to: str | None
    start: datetime | None
    end: datetime | None

    @classmethod
    def of(cls, date_from: object, date_to: object, *, require: bool = False) -> DemoWindow:
        """The window from ``date_from`` to ``date_to`` (each a date, text or None).

        Raises ``ValueError`` when a bound is not a date or is unreadable,
        when the window ends before it starts, or, with ``require=True``,
        when both sides are open.
        """
        raw_from = _raw_bound(date_from, "date_from")
        raw_to = _raw_bound(date_to, "date_to")
        if require and raw_from is None and raw_to is None:
            raise ValueError("a window needs at least one bound (date_from or date_to)")
        start, end = _window_bounds(raw_from, raw_to)
        return cls(raw_from, raw_to, start, end)

    def contains(self, value: object) -> bool:
        """``util.in_window(value, raw_from, raw_to)``: inclusive; False for an unreadable value."""
        return util.in_window(value, self.raw_from, self.raw_to)  # type: ignore[arg-type]

    def label(self, dateline: object, capture_ts: object) -> str:
        """The period label of a page against this window (``dating.period_label``)."""
        return dating.period_label(dateline, capture_ts, self.raw_from, self.raw_to)

    def to_dict(self) -> dict[str, str | None]:
        """``{"from": "YYYY-MM-DD" | None, "to": "YYYY-MM-DD" | None}``: the days of start and end."""
        return {"from": _ymd(self.start), "to": _ymd(self.end)}


# =================================================================== objects


@dataclass(frozen=True)
class DemoLane:
    """The lane object of a ready plan: its ``name`` and whether it is ``remote``."""

    name: str
    remote: bool


@dataclass(frozen=True)
class DemoLanePlan:
    """One lane's plan for a mode, as ``site.json`` gives it.

    ``status`` is ``ready``, ``not_enabled`` or ``not_ingested``; ``lane`` is a
    ``DemoLane`` exactly when the plan is ready, else None; ``reason`` is ""
    for a ready lane.
    """

    name: str
    lane: DemoLane | None
    status: str
    reason: str


@dataclass
class DemoFetchResult:
    """One page from the demo's ``fetch``: the fields of Build 2's ``FetchResult``."""

    page: Page
    text: str
    fetched_via: str
    truncated: bool
    label: str
    notes: list[str]
    page_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """``{"page", "text", "fetched_via", "truncated", "label", "notes", "page_id"}``."""
        return {
            "page": self.page.to_dict(),
            "text": self.text,
            "fetched_via": self.fetched_via,
            "truncated": self.truncated,
            "label": self.label,
            "notes": list(self.notes),
            "page_id": self.page_id,
        }


@dataclass(frozen=True)
class DemoVersion:
    """One distinct payload of an address: the fields of Build 2's ``wayback.Version``."""

    digest: str | None
    first_ts: str
    last_ts: str
    captures: int
    statuscode: str | None
    length: int | None
    replay_url: str

    def to_dict(self) -> dict[str, Any]:
        """Every field; JSON-ready."""
        return asdict(self)


@dataclass(frozen=True)
class DemoCdxRow:
    """One capture as a CDX line: the fields of Build 2's ``wayback.CdxRow``."""

    urlkey: str
    timestamp: str
    original: str
    mimetype: str | None
    statuscode: str | None
    digest: str | None
    length: int | None

    @property
    def capture_ts(self) -> str:
        """The capture time as ISO-8601 UTC, from ``timestamp``."""
        return util.to_iso(self.timestamp) or ""

    def to_dict(self) -> dict[str, Any]:
        """The seven CDX fields plus ``capture_ts``; JSON-ready."""
        data = asdict(self)
        data["capture_ts"] = self.capture_ts
        return data


@dataclass(frozen=True)
class DemoBucket:
    """One year or month of a timeline: ``counts`` per period label and their ``total``."""

    start: str
    counts: dict[str, int]
    total: int

    def to_dict(self) -> dict[str, Any]:
        """``{"start", "total", "counts"}``, ``counts`` in ``dating.PERIOD_ORDER``."""
        return {"start": self.start, "total": self.total, "counts": dict(self.counts)}


@dataclass(frozen=True)
class DemoTrail:
    """One next step from a result: its kind, the URL, the hit id logged with it and a note."""

    kind: str
    url: str
    hit_id: str | None
    note: str

    def to_dict(self) -> dict[str, Any]:
        """``{"kind", "url", "hit_id", "note"}``."""
        return {"kind": self.kind, "url": self.url, "hit_id": self.hit_id, "note": self.note}


def _whole(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{what} must be a whole number, got {value!r}")
    return int(value)


def _text(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{what} must be text, got {type(value).__name__}")
    return value


def _optional_text(value: object, what: str) -> str | None:
    return None if value is None else _text(value, what)


def _one_line(text: str) -> str:
    return " ".join(text.split())


@dataclass(frozen=True)
class DemoQuote:
    """One citation of a demo answer: the fields and checks of Build 2's ``Quote``.

    ``text`` is exactly the page's text ``[start:end]``, or all three are None
    for a pointer. Raises ``ValueError`` for a value of the wrong type,
    ``n`` below 1, an unknown label or basis, an empty url, a half-set span or
    a text with no word.
    """

    n: int
    hit_id: str
    page_id: int
    url: str
    text: str | None
    start: int | None
    end: int | None
    label: str
    voice: str
    voice_basis: str
    dateline: str | None
    capture_ts: str | None
    date_basis: str
    replay_url: str | None
    note: str = ""

    def __post_init__(self) -> None:
        if _whole(self.n, "Quote.n") < 1:
            raise ValueError(f"Quote.n must be at least 1, got {self.n}")
        _text(self.hit_id, "Quote.hit_id")
        _whole(self.page_id, "Quote.page_id")
        if not _text(self.url, "Quote.url").strip():
            raise ValueError("Quote.url must not be empty")
        parts = (self.text, self.start, self.end)
        if any(part is None for part in parts):
            if not all(part is None for part in parts):
                raise ValueError("Quote.text, start and end are all set, or all None (a pointer)")
        else:
            if not _text(self.text, "Quote.text").strip():
                raise ValueError("Quote.text must hold at least one word (a pointer has None)")
            start = _whole(self.start, "Quote.start")
            end = _whole(self.end, "Quote.end")
            if start < 0 or end < start:
                raise ValueError(f"Quote span must have 0 <= start <= end, got {start}..{end}")
        if self.label not in _LABEL_RANK:
            raise ValueError(
                f"Quote.label must be one of {dating.PERIOD_ORDER}, got {self.label!r}"
            )
        _text(self.voice, "Quote.voice")
        if self.voice_basis != "voice_key":
            raise ValueError(f"Quote.voice_basis must be voice_key, got {self.voice_basis!r}")
        _optional_text(self.dateline, "Quote.dateline")
        _optional_text(self.capture_ts, "Quote.capture_ts")
        if self.date_basis not in DATE_BASES:
            raise ValueError(
                f"Quote.date_basis must be one of {DATE_BASES}, got {self.date_basis!r}"
            )
        _optional_text(self.replay_url, "Quote.replay_url")
        _text(self.note, "Quote.note")

    def to_dict(self) -> dict[str, Any]:
        """Every field, in declaration order, as plain JSON values."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DemoQuote:
        """The inverse of ``to_dict`` (``note`` may be left out); ``ValueError`` on a bad shape."""
        if not isinstance(data, Mapping):
            raise ValueError(f"a quote must be a mapping, got {type(data).__name__}")
        names = [item.name for item in dataclasses.fields(cls)]
        unknown = sorted(str(key) for key in data if key not in names)
        missing = [name for name in names if name not in data and name != "note"]
        if unknown or missing:
            raise ValueError(f"a quote has unknown keys {unknown} or lacks {missing}")
        return cls(**{name: data[name] for name in names if name in data})


def _quote_list(value: object, what: str) -> list[DemoQuote]:
    if isinstance(value, str | bytes | Mapping) or not isinstance(value, Iterable):
        raise ValueError(f"Answer.{what} must be a list of quotes")
    return [item if isinstance(item, DemoQuote) else DemoQuote.from_dict(item) for item in value]


def _quote_line(quote: DemoQuote) -> str:
    voice_text = quote.voice or "unknown voice"
    dated = (
        f"dated {quote.dateline} ({quote.date_basis})"
        if quote.dateline
        else f"undated ({quote.date_basis})"
    )
    meta = f"({voice_text}, {dated}, captured {quote.capture_ts or 'unknown'}, {quote.label})"
    link = quote.replay_url or quote.url
    body = f"[{quote.n}] {meta} {link}"
    if quote.text is not None:
        body = f'[{quote.n}] "{_one_line(quote.text)}" {meta} {link}'
    if quote.note:
        body += f" [{_one_line(quote.note)}]"
    return body


@dataclass
class DemoAnswer:
    """An extractive answer over the demo pages: the fields of Build 2's ``Answer``.

    ``window`` is ``{"from", "to"}``; ``opening`` is None or the fixed
    sentence "No period evidence found in what was searched."; ``period``
    holds P1, P2 and E quotes and ``later_copies`` P3 quotes; ``coverage`` is
    a coverage record. Raises ``ValueError`` for a value of the wrong type or
    shape.
    """

    question: str
    window: dict[str, str | None]
    mode: str
    opening: str | None
    period: list[DemoQuote]
    later_copies: list[DemoQuote]
    notes: list[str]
    coverage: dict[str, Any]

    def __post_init__(self) -> None:
        _text(self.question, "Answer.question")
        window = self.window
        if not isinstance(window, Mapping) or set(window) != {"from", "to"}:
            raise ValueError("Answer.window must be a mapping with exactly 'from' and 'to'")
        low = _optional_text(window["from"], "Answer.window from")
        high = _optional_text(window["to"], "Answer.window to")
        DemoWindow.of(low, high)
        self.window = {"from": low, "to": high}
        if self.mode not in MODES:
            raise ValueError(f"Answer.mode must be one of {', '.join(MODES)}, got {self.mode!r}")
        if self.opening is not None and self.opening != _NO_PERIOD_EVIDENCE:
            raise ValueError("Answer.opening must be None or the fixed NO_PERIOD_EVIDENCE sentence")
        self.period = _quote_list(self.period, "period")
        self.later_copies = _quote_list(self.later_copies, "later_copies")
        if isinstance(self.notes, str | bytes | Mapping) or not isinstance(self.notes, Iterable):
            raise ValueError("Answer.notes must be a list of sentences")
        self.notes = [_text(note, "an Answer note") for note in self.notes]
        if not isinstance(self.coverage, Mapping):
            raise ValueError("Answer.coverage must be a coverage record (a mapping)")
        try:
            self.coverage = json.loads(json.dumps(dict(self.coverage), allow_nan=False))
        except (TypeError, ValueError):
            raise ValueError("Answer.coverage must hold plain JSON values") from None

    def to_dict(self) -> dict[str, Any]:
        """The answer as plain JSON, keys in field order; a fresh copy every time."""
        return {
            "question": self.question,
            "window": dict(self.window),
            "mode": self.mode,
            "opening": self.opening,
            "period": [quote.to_dict() for quote in self.period],
            "later_copies": [quote.to_dict() for quote in self.later_copies],
            "notes": list(self.notes),
            "coverage": json.loads(json.dumps(self.coverage)),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DemoAnswer:
        """The inverse of ``to_dict``; ``ValueError`` for a missing or unknown key or a bad value."""
        if not isinstance(data, Mapping):
            raise ValueError(f"an answer must be a mapping, got {type(data).__name__}")
        unknown = sorted(str(key) for key in data if key not in _ANSWER_KEYS)
        missing = [key for key in _ANSWER_KEYS if key not in data]
        if unknown or missing:
            raise ValueError(f"an answer has unknown keys {unknown} or lacks {missing}")
        return cls(**{key: data[key] for key in _ANSWER_KEYS})

    def render_text(self) -> str:
        """The answer as plain text in the Build 2 format (contract 12.1); coverage comes last.

        Blocks separated by a blank line: the opening, if any; "Period
        evidence" and its quote lines; "Later copies of period pages (P3)"
        and its lines; the notes; ``coverage.render_coverage(coverage)``.
        """
        blocks: list[str] = []
        if self.opening is not None:
            blocks.append(self.opening)
        for heading, quotes in (
            (_PERIOD_HEADING, self.period),
            (_LATER_HEADING, self.later_copies),
        ):
            if quotes:
                blocks.append("\n".join([heading, *(_quote_line(quote) for quote in quotes)]))
        if self.notes:
            blocks.append("\n".join(_one_line(note) for note in self.notes))
        blocks.append(render_coverage(self.coverage))
        return "\n\n".join(blocks)


@dataclass(frozen=True)
class DemoIssue:
    """One failed rule of the citation check: ``rule``, quote number ``n`` (or None), ``message``."""

    rule: str
    n: int | None
    message: str

    def to_dict(self) -> dict[str, Any]:
        """``{"rule", "n", "message"}``."""
        return {"rule": self.rule, "n": self.n, "message": self.message}


@dataclass(frozen=True)
class DemoReport:
    """The outcome of the demo's ``validate``: ``ok``, every issue and the dropped quote numbers."""

    ok: bool
    errors: list[DemoIssue]
    dropped: list[int]

    def to_dict(self) -> dict[str, Any]:
        """``{"ok", "errors": [issue.to_dict()], "dropped"}``."""
        return {
            "ok": self.ok,
            "errors": [issue.to_dict() for issue in self.errors],
            "dropped": list(self.dropped),
        }


# ================================================================== helpers


def _gate_context(mode: object) -> str:
    if mode == "shared":
        return "serve_shared"
    if mode == "local":
        return "serve_local"
    raise ValueError(f"mode must be one of {', '.join(MODES)}, got {mode!r}")


def _check_query(query: object, what: str = "query") -> str:
    if not isinstance(query, str):
        raise ValueError(f"the {what} must be text, got {type(query).__name__}")
    text = query.strip()
    if not text:
        raise ValueError(f"the {what} must not be empty")
    if len(text) > _MAX_QUERY_CHARS:
        raise ValueError(f"the {what} must be at most {_MAX_QUERY_CHARS} characters")
    return text


def _check_limit(limit: object, high: int, what: str = "limit") -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= high:
        raise ValueError(f"{what} must be a whole number from 1 to {high}, got {limit!r}")
    return int(limit)


def _echo(value: object) -> Any:
    """A caller's argument as plain JSON for the ``request`` of an error envelope."""
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value[:1000]
    if isinstance(value, list | tuple):
        return [_echo(item) for item in value[:50]]
    return f"<{type(value).__name__}>"


def _check_url(url: object) -> str:
    """``url`` stripped when it is an http(s) address with a host; the message never repeats it."""
    if not isinstance(url, str):
        raise ValueError(f"url must be text, got {type(url).__name__}")
    text = url.strip()
    try:
        scheme = urlsplit(text).scheme.lower()
    except ValueError:
        raise ValueError("url is not a readable address") from None
    if scheme not in ("http", "https") or not util.host_of(text) or _CONTROL_RE.search(text):
        raise ValueError("url must be an http(s) address with a host")
    return text


def _check_host(host: object) -> str:
    if not isinstance(host, str):
        raise ValueError(f"host must be text, got {type(host).__name__}")
    name = host.lower().rstrip(".")
    if (
        not name
        or _HOST_CHARS_RE.search(host)
        or _CONTROL_RE.search(host)
        or not util.host_of(f"http://{name}/")
    ):
        raise ValueError(
            "host must be a bare host name (no scheme, port, path or white space), "
            "such as www.example.com"
        )
    return name


def _replay_timestamp(link: str) -> str | None:
    """The digits of the outermost replay path of ``link`` (``/web/<ts>/...``), or None."""
    try:
        netloc = urlsplit(link).netloc
    except ValueError:
        return None
    if not netloc:
        return None
    match = _REPLAY_TS_RE.match(link.split(netloc, 1)[1])
    return match["ts"] if match else None


def _replay_url(url: str, timestamp: str | None) -> str | None:
    ts = util.to_ts14(timestamp) if timestamp else None  # type: ignore[arg-type]
    return None if ts is None else _REPLAY_URL.format(ts=ts, url=url)


def _hit_id(url: str, capture_ts: str | None) -> str:
    """Build 2's hit id: ``"h"`` and 16 base32 characters of ``url_key|capture_ts``."""
    text = util.url_key(url) + "|" + (capture_ts or "")
    return "h" + util.sha1_b32(text.encode("utf-8"))[:16].lower()


def _answer_id(
    tool: str, mode: str, query: str, date_from: object, date_to: object, limit: int
) -> str:
    text = f"{tool}|{mode}|{query}|{date_from}|{date_to}|{limit}"
    return "a" + util.sha1_b32(text.encode("utf-8")).lower()[:26]


def _voice_of(url: str) -> str:
    try:
        return voice.voice_key(url)
    except ValueError:
        return ""


def _voice_group(hit: Hit) -> str:
    """The voice a hit counts against: its voice, else the voice key, else its ``url_key``."""
    if hit.voice:
        return hit.voice
    return _voice_of(hit.page.url) or util.url_key(hit.page.url) or hit.page.url


def _quote_group(url: str) -> str:
    """The per-voice quote ceiling's key: the address's voice key, else ``"url:" + url_key``."""
    return _voice_of(url) or "url:" + (util.url_key(url) or url)


def _count_words(text: str) -> int:
    return sum(1 for _ in _WORD_RE.finditer(text))


def _cut_words(text: str, words: int) -> str:
    """The first ``words`` words of ``text``: an exact prefix, cut after a word."""
    if words <= 0:
        return ""
    for count, match in enumerate(_WORD_RE.finditer(text), start=1):
        if count == words:
            return text[: match.end()]
    return text


def _query_terms(question: str) -> list[str]:
    """NFKC, lower case, words of 3+ word characters, first kept, at most 10."""
    found = _TERM_RE.findall(unicodedata.normalize("NFKC", question).lower())
    terms: list[str] = []
    for term in found:
        if term not in terms:
            terms.append(term)
            if len(terms) == _MAX_TERMS:
                break
    return terms


def _matches(text: str, terms: Sequence[str]) -> list[tuple[int, int]]:
    found: set[tuple[int, int]] = set()
    lowered = text.lower()
    if len(lowered) == len(text):
        for term in terms:
            at = lowered.find(term)
            while at != -1:
                found.add((at, at + len(term)))
                at = lowered.find(term, at + len(term))
    else:
        for term in terms:
            for match in re.finditer(re.escape(term), text, re.IGNORECASE):
                found.add((match.start(), match.end()))
    return sorted(found)


def _quote_spans(
    text: str, terms: Sequence[str], max_words: int, max_quotes: int
) -> list[tuple[int, int]]:
    """Where to cut a page's quotes: whole words around each match, never overlapping."""
    if not text or not terms:
        return []
    words = [(match.start(), match.end()) for match in _WORD_RE.finditer(text)]
    starts = [start for start, _ in words]
    spans: list[tuple[int, int]] = []
    last = -1
    for match_start, match_end in _matches(text, terms):
        if len(spans) >= max_quotes:
            break
        index = bisect.bisect_right(starts, match_start) - 1
        if index < 0 or words[index][1] < match_end or index <= last:
            continue
        first = max(last + 1, index - (max_words - 1) // 2)
        final = min(len(words) - 1, first + max_words - 1)
        first = max(last + 1, final - max_words + 1)
        spans.append((words[first][0], words[final][1]))
        last = final
    return spans


def _word_ceiling(cfg: Config, mode: str, page_words: int) -> int:
    if mode == "local":
        return _LOCAL_QUOTE_WORDS
    return min(int(cfg.quote_max_words), max(1, math.floor(cfg.quote_max_fraction * page_words)))


def _opening_for(period: Iterable[DemoQuote]) -> str | None:
    pages = {quote.page_id for quote in period if quote.text is not None}
    return _NO_PERIOD_EVIDENCE if len(pages) < 2 else None


def _year_key(dateline: str | None, capture_ts: str | None) -> tuple[int, int]:
    for value in (dateline, capture_ts):
        if value:
            when = util.parse_date(value)
            if when is not None:
                return 0, when.year
    return 1, 0


def _seconds_to_midnight(app: App) -> float:
    """Whole seconds from now (``app.wall_clock``) to the next 00:00 UTC; at least 1."""
    now = datetime.fromtimestamp(getattr(app, "wall_clock", time.time)(), UTC)
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return float(max(1, math.ceil((midnight - now).total_seconds())))


def _current_fault() -> str | None:
    """The demo fault of the tool call running in this context, or None."""
    fault = tools.current_tags().get("demo_fault")
    return fault if fault in DEMO_FAULTS else None


def _fault_error(fault: str, app: App) -> net.PastsearchError:
    """The exception the Archive's side would give for ``fault`` (contract 13.3)."""
    if fault == "lane_down":
        return net.Offline("the demo is acting as if the network were down")
    if fault == "upstream_rate_limited":
        return net.RateLimited(
            "the demo is acting as if the Archive asked for a pause",
            retry_after=_RATE_LIMIT_PAUSE_S,
            host="archive.org",
        )
    if fault == "budget_exhausted":
        return net.BudgetExhausted(
            "the daily wayback request limit is used up; it resets at 00:00 UTC",
            name="wayback",
            retry_after_s=_seconds_to_midnight(app),
        )
    return net.NetError("the demo is acting as if the Archive timed out", timed_out=True)


def _fault_skip(fault: str, app: App) -> tuple[str, str, float | None]:
    """``(status, reason, retry_after_s)`` of the faulty lane's coverage entry."""
    status, reason = _FAULT_COVERAGE[fault]
    retry: float | None = None
    if fault == "upstream_rate_limited":
        retry = _RATE_LIMIT_PAUSE_S
    elif fault == "budget_exhausted":
        retry = _seconds_to_midnight(app)
    return status, reason, retry


# ============================================================ answer log


class _AnswerLog:
    """The demo's answers log: answer id to ``(url, hit id)`` pairs, at most 1000 answers."""

    def __init__(self) -> None:
        self._answers: OrderedDict[str, list[tuple[str, str | None]]] = OrderedDict()
        self._lock = threading.Lock()

    def put(self, answer_id: str, pairs: Sequence[tuple[str, str | None]]) -> None:
        kept: list[tuple[str, str | None]] = []
        seen: set[str] = set()
        for url, hit_id in pairs:
            key = util.url_key(url)
            if key and key not in seen:
                seen.add(key)
                kept.append((url, hit_id))
        with self._lock:
            self._answers.pop(answer_id, None)
            self._answers[answer_id] = kept
            while len(self._answers) > _MAX_ANSWERS:
                self._answers.popitem(last=False)

    def pairs(self, answer_id: object) -> list[tuple[str, str | None]]:
        if not isinstance(answer_id, str):
            return []
        with self._lock:
            return list(self._answers.get(answer_id, []))


class DemoAnswers:
    """What ``answers_of(app)`` gives: the demo's answers log, read like Build 2's ``Store.answers``."""

    def __init__(self, log: _AnswerLog) -> None:
        """Read ``log``; nothing is copied."""
        self._log = log

    def urls(self, answer_id: str) -> list[str]:
        """The URLs of that answer in order; [] for an unknown id."""
        return [url for url, _ in self._log.pairs(answer_id)]

    def url_of(self, answer_id: str, hit_id: str) -> str | None:
        """The URL logged with ``hit_id`` in that answer; None when there is none."""
        if not isinstance(hit_id, str) or not hit_id:
            return None
        for url, logged in self._log.pairs(answer_id):
            if logged == hit_id:
                return url
        return None

    def has(self, answer_id: str, url: str) -> bool:
        """True when ``url`` (by ``url_key``) is in that answer."""
        if not isinstance(url, str):
            return False
        key = util.url_key(url)
        return bool(key) and any(util.url_key(item) == key for item in self.urls(answer_id))

    def hit_id_of(self, answer_id: str, url: str) -> str | None:
        """The hit id logged with ``url`` (by ``url_key``) in that answer, or None."""
        if not isinstance(url, str):
            return None
        key = util.url_key(url)
        for item, hit_id in self._log.pairs(answer_id):
            if key and util.url_key(item) == key:
                return hit_id
        return None


class DemoWayback:
    """What ``wayback_of(app)`` gives: ``history`` and ``host_captures`` over the demo captures."""

    def __init__(self, owner: DemoRetrieval, app: App) -> None:
        """Answer from ``owner``'s pages; ``app`` gives the exclusion ledger and the wall clock."""
        self._owner = owner
        self._app = app

    def history(
        self, url: str, date_from: object = None, date_to: object = None, limit: int = 200
    ) -> list[DemoVersion]:
        """The distinct versions of ``url`` in the window, oldest first (Build 2 7.2).

        The captures of the demo page at that address (by ``url_key``), at most
        ``limit`` of them in the window and none the ledger excludes, grouped
        by digest: A, B, A gives two versions. Each version's ``statuscode``
        and ``length`` are those of its first capture and ``replay_url``
        links that capture. An address that is not a demo page has no
        versions. Raises ``ValueError`` for a bad url, window or ``limit``
        (1 to 10000), and the fault's exception when a demo fault is set.
        """
        if not isinstance(url, str) or not url or url != url.strip():
            raise ValueError("url must be an http(s) address with no white space at its ends")
        _check_url(url)
        _check_limit(limit, _MAX_CDX_LIMIT)
        window = DemoWindow.of(date_from, date_to)
        fault = _current_fault()
        if fault is not None:
            raise _fault_error(fault, self._app)
        page = self._owner._page_at(url)
        if page is None:
            return []
        rows = [row for row in page.captures if window.contains(row["timestamp"])][:limit]
        rows = self._app.exclusions.filter(rows, key=lambda row: (page.url, row["timestamp"]))
        groups: dict[str, list[Mapping[str, Any]]] = {}
        for row in rows:
            groups.setdefault(row["digest"], []).append(row)
        versions = []
        for digest, group in groups.items():
            ordered = sorted(group, key=lambda row: row["timestamp"])
            first, last = ordered[0], ordered[-1]
            versions.append(
                DemoVersion(
                    digest=digest,
                    first_ts=first["timestamp"],
                    last_ts=last["timestamp"],
                    captures=len(ordered),
                    statuscode=first["statuscode"],
                    length=first["length"],
                    replay_url=_REPLAY_URL.format(ts=first["timestamp"], url=url),
                )
            )
        versions.sort(key=lambda version: (version.first_ts, version.digest or ""))
        return versions

    def host_captures(
        self,
        host: str,
        date_from: object,
        date_to: object,
        max_pages: int = _MAX_HOST_PAGES,
        *,
        worker: bool = False,
    ) -> list[DemoCdxRow]:
        """The pages of ``host`` captured in the window, one row each (Build 2 7.2).

        As the Archive's CDX with ``collapse=urlkey``: for every demo page on
        exactly that host (by ``url_key`` order), its first capture in the
        window that the ledger does not exclude, at most ``max_pages`` rows.
        Raises ``ValueError`` for a host that is not a bare host name, a
        ``max_pages`` outside 1..500, a ``worker`` that is not a bool, or a
        window with neither bound; the fault's exception when a demo fault is
        set.
        """
        name = _check_host(host)
        _check_limit(max_pages, _MAX_HOST_PAGES, "max_pages")
        if not isinstance(worker, bool):
            raise ValueError(f"worker must be True or False, got {worker!r}")
        window = DemoWindow.of(date_from, date_to, require=True)
        fault = _current_fault()
        if fault is not None:
            raise _fault_error(fault, self._app)
        found: list[DemoCdxRow] = []
        pages = sorted(
            (page for page in self._owner.data.pages if util.host_of(page.url).lower() == name),
            key=lambda page: util.url_key(page.url),
        )
        for page in pages:
            rows = [row for row in page.captures if window.contains(row["timestamp"])]
            rows = self._app.exclusions.filter(
                rows, key=lambda row, p=page: (p.url, row["timestamp"])
            )
            if not rows:
                continue
            row = rows[0]
            found.append(
                DemoCdxRow(
                    urlkey=util.url_key(page.url),
                    timestamp=row["timestamp"],
                    original=page.url,
                    mimetype="text/html",
                    statuscode=row["statuscode"],
                    digest=row["digest"],
                    length=row["length"],
                )
            )
            if len(found) >= max_pages:
                break
        return found


# ============================================================ retrieval


class DemoRetrieval:
    """The twelve retrieval callables of ``tools.Retrieval`` over the demo data (contract 13.3).

    Every method has the signature of the Build 2 function it stands for
    (contract 3.5) and is computed from ``data`` with the Build 2 rules. No
    method touches ``app.net``, writes to the store or records a question.
    The answers log (answer id to URLs and hit ids) is kept in memory, at
    most 1000 answers, oldest dropped first. A demo fault set for the call
    (``tools.current_tags()["demo_fault"]``) is read by ``search_past``,
    ``fetch``, ``history`` and ``host_captures``; the other methods ignore it.
    """

    def __init__(self, data: DemoData | None = None) -> None:
        """Use ``data``, or ``load_demo_data()`` when None (which may raise ``ValueError``)."""
        self.data = data if data is not None else load_demo_data()
        self._index = {page.id: n for n, page in enumerate(self.data.pages, start=1)}
        self._by_key = {util.url_key(page.url): page for page in self.data.pages}
        self._log = _AnswerLog()
        self._answers = DemoAnswers(self._log)
        plans: dict[str, list[DemoLanePlan]] = {mode: [] for mode in MODES}
        for lane in self.data.lanes:
            for mode in MODES:
                plan = lane[mode]
                ready = plan["status"] == "ready"
                plans[mode].append(
                    DemoLanePlan(
                        name=lane["name"],
                        lane=DemoLane(lane["name"], bool(lane["remote"])) if ready else None,
                        status=plan["status"],
                        reason=plan["reason"],
                    )
                )
        self._plans = plans

    # -------------------------------------------------------------- binding

    def retrieval(self) -> tools.Retrieval:
        """The twelve fields of contract 3.5 bound to this object's methods, in field order."""
        return tools.Retrieval(
            self.search_past,
            self.search,
            self.fetch,
            self.timeline,
            self.trails,
            self.extractive_answer,
            self.validate,
            self.open_budget,
            self.wayback_of,
            self.answers_of,
            self.lanes_of,
            self.window_of,
        )

    # ---------------------------------------------------------------- pages

    def page_id(self, page: DemoPage) -> int:
        """The 1-based position of ``page`` in ``data.pages``: its ``page_id`` in hits and quotes."""
        return self._index[page.id]

    def _page_at(self, url: str) -> DemoPage | None:
        return self._by_key.get(util.url_key(url)) if isinstance(url, str) else None

    def _page_by_id(self, page_id: object) -> DemoPage | None:
        if isinstance(page_id, bool) or not isinstance(page_id, int):
            return None
        if not 1 <= page_id <= len(self.data.pages):
            return None
        return self.data.pages[page_id - 1]

    def _digest_at(self, page: DemoPage, capture_ts: str | None) -> str | None:
        if capture_ts is None:
            return None
        stamp = util.to_ts14(capture_ts)
        for row in page.captures:
            if row["timestamp"] == stamp:
                return str(row["digest"])
        return None

    def _row(self, page: DemoPage) -> Page:
        """The page as a ``models.Page`` (its own capture), as a lane or the store would give it."""
        return Page(
            url=page.url,
            host="",
            title=page.title,
            snippet=page.snippet,
            source=page.source,
            capture_ts=page.capture_ts,
            dateline=page.dateline,
            date_basis=page.date_basis,
            replay_url=_replay_url(page.url, page.capture_ts),
            digest=self._digest_at(page, page.capture_ts),
            n_users=page.n_users,
            lanes=[page.lane],
        )

    def _in_window(self, page: DemoPage, window: DemoWindow) -> bool:
        """Whether a page's lane would find it in ``window``, by the date that lane filters on.

        The rules of the real lanes: ``local`` (``Store.search_fts_ids``) and
        ``hn`` (the story's date) use the date the page speaks for, its
        dateline, else its capture time; ``arquivo`` filters on the capture
        time; ``delicious`` on the bookmark date (its evidence). A page with
        no such date is outside every window that has a bound.
        """
        if window.start is None and window.end is None:
            return True
        if page.lane == "delicious" and page.evidence is not None:
            when: str | None = page.evidence["date"]
        elif page.lane == "arquivo":
            when = page.capture_ts
        else:
            when = page.dateline or page.capture_ts
        return when is not None and window.contains(when)

    def _score(self, page: DemoPage, terms: Sequence[str], mode: str) -> int:
        fields = [page.title or "", page.snippet or "", page.text or ""]
        if mode == "local" and page.tags:
            fields.extend(page.tags)
        haystack = "\n".join(fields).lower()
        return sum(1 for term in terms if term in haystack)

    def _lane_hits(self, lane: str, query: str, window: DemoWindow, mode: str) -> list[Hit]:
        """The raw hits of one lane: its pages in the window that match a term of ``query``."""
        terms = _query_terms_plain(query)
        hits: list[Hit] = []
        for page in self.data.pages:
            if page.lane != lane or not self._in_window(page, window):
                continue
            score = self._score(page, terms, mode)
            if score == 0:
                continue
            extra: dict[str, Any] = {}
            if page.text is not None:
                extra["page_id"] = self.page_id(page)
            if page.tags is not None:
                extra["tags"] = list(page.tags)
            evidence = page.evidence
            hits.append(
                Hit(
                    page=self._row(page),
                    lane=lane,
                    score=float(score),
                    evidence_date=None if evidence is None else evidence["date"],
                    evidence_basis=None if evidence is None else "bookmark",
                    evidence_count=0 if evidence is None else int(evidence["count"]),
                    extra=extra,
                )
            )
        return hits

    def _finish(self, app: App, hits: Iterable[Hit], window: DemoWindow, mode: str) -> list[Hit]:
        """Build 2's ``finish_hits``: the ledger, the licence gate, then label, voice and hit id."""
        context = _gate_context(mode)
        kept = app.exclusions.filter(
            list(hits), key=lambda hit: (hit.page.url, hit.page.capture_ts)
        )
        kept = licences.gate(kept, context, app.sources)
        return [
            dataclasses.replace(
                hit,
                label=window.label(hit.page.dateline, hit.page.capture_ts),
                voice=_voice_of(hit.page.url),
                hit_id=_hit_id(hit.page.url, hit.page.capture_ts),
            )
            for hit in kept
        ]

    @staticmethod
    def _order(hits: Iterable[Hit], rank_mode: str = "gated") -> list[Hit]:
        tiers = _TIER_ORDER[rank_mode]
        return sorted(
            hits,
            key=lambda hit: (tiers.index(hit.label), -hit.score, util.url_key(hit.page.url)),
        )

    def _snippet_ceiling(self, app: App, hits: Sequence[Hit]) -> list[Hit]:
        """Shared mode: each snippet cut to its word ceiling, at most ``quotes_per_voice`` per voice."""
        cfg = app.cfg
        used: Counter[str] = Counter()
        out: list[Hit] = []
        for hit in hits:
            snippet = hit.page.snippet
            if not snippet:
                out.append(hit)
                continue
            group = _voice_group(hit)
            cut: str | None
            if used[group] >= cfg.quotes_per_voice:
                cut = None
            else:
                used[group] += 1
                ceiling = cfg.quote_max_words
                page = self._page_by_id(hit.extra.get("page_id"))
                if page is not None and page.text is not None:
                    words = _count_words(page.text)
                    ceiling = min(
                        cfg.quote_max_words, max(1, math.floor(cfg.quote_max_fraction * words))
                    )
                cut = _cut_words(snippet, ceiling) or None
            out.append(dataclasses.replace(hit, page=dataclasses.replace(hit.page, snippet=cut)))
        return out

    def find(
        self,
        app: App,
        query: str,
        date_from: object,
        date_to: object,
        mode: str = "shared",
        *,
        lanes: Sequence[str] | None = None,
        rank_mode: str = "gated",
    ) -> list[Hit]:
        """Every finished hit of ``query`` in the window, best first, from the lanes ready in ``mode``.

        The lanes are those of ``lanes_of(app, mode)`` that are ready (only
        ``lanes`` when given). No fault is applied and nothing is logged.
        Raises ``ValueError`` for a bad query, window, mode or rank mode.
        """
        text = _check_query(query)
        window = DemoWindow.of(date_from, date_to)
        _gate_context(mode)
        if rank_mode not in _TIER_ORDER:
            raise ValueError(f"rank_mode must be one of gated, brief, got {rank_mode!r}")
        found: list[Hit] = []
        for plan in self._plans[mode]:
            if plan.status != "ready" or (lanes is not None and plan.name not in lanes):
                continue
            found.extend(
                self._finish(app, self._lane_hits(plan.name, text, window, mode), window, mode)
            )
        return self._order(found, rank_mode)

    # ---------------------------------------------------------------- tools

    def search_past(
        self,
        app: App,
        query: str,
        date_from: object,
        date_to: object,
        limit: int = 30,
        lanes: Sequence[str] | None = None,
        mode: str = "shared",
        *,
        rank_mode: str = "gated",
    ) -> dict[str, Any]:
        """Search every lane the mode allows for ``query`` in a window; an envelope, never raises.

        Data keys, in order: ``answer_id``, ``query``, ``window``, ``hits``,
        ``voices``, ``timeline``, ``dead_pages`` (always []) and
        ``archived_of_dead`` (always []). Coverage: the window, the ledger,
        one entry per lane plan (ready lanes searched with their hits and
        window, the others skipped with their status and reason, the lane
        ``arquivo`` skipped as the demo fault says when one is set, its hits
        left out), ``live_check`` not enabled, no remote request and whether
        the period evidence is thin. A bad query, limit, mode, rank mode, lane
        name or window (both bounds None included) gives a ``bad_request``
        envelope.
        """
        echo = {
            "tool": "search_past",
            "query": _echo(query),
            "window": {"from": _echo(date_from), "to": _echo(date_to)},
            "limit": _echo(limit),
            "lanes": _echo(list(lanes) if isinstance(lanes, list | tuple) else lanes),
            "mode": _echo(mode),
            "rank_mode": _echo(rank_mode),
        }
        try:
            text = _check_query(query)
            count = _check_limit(limit, _MAX_LIMIT)
            _gate_context(mode)
            if not isinstance(rank_mode, str) or rank_mode not in _TIER_ORDER:
                raise ValueError(f"rank_mode must be one of gated, brief, got {rank_mode!r}")
            window = DemoWindow.of(date_from, date_to, require=True)
            names = _check_lane_names(lanes)
        except ValueError as exc:
            return envelope.from_exception(exc, request=echo)

        request = {
            "tool": "search_past",
            "query": text,
            "window": window.to_dict(),
            "limit": count,
            "lanes": names,
            "mode": mode,
            "rank_mode": rank_mode,
        }
        cov = Coverage(clock=app.clock)
        cov.window(window.raw_from, window.raw_to)
        cov.exclusions(app.exclusions.version(), app.exclusions.freshness())
        bounds = window.to_dict()
        fault = _current_fault()
        found: list[Hit] = []
        for plan in self._plans[mode]:
            if names is not None and plan.name not in names:
                continue
            entry = cov.lane(plan.name)
            if plan.status != "ready" or plan.lane is None:
                entry.skipped(plan.status, plan.reason)
                continue
            if plan.lane.remote:
                source = app.sources.get(plan.name)
                if source is not None and source.get("terms_checked_on") is None:
                    cov.note("terms", f"{source['name']}: terms of use not yet read by a person")
            if fault is not None and plan.name == _FAULT_LANE:
                status, reason, retry = _fault_skip(fault, app)
                entry.skipped(status, reason, retry_after_s=retry)
                continue
            raw = self._lane_hits(plan.name, text, window, mode)
            entry.searched(len(raw), window=(bounds["from"], bounds["to"]))
            found.extend(self._finish(app, raw, window, mode))
        ranked = self._order(found, rank_mode)
        hits = ranked[:count]
        if mode == "shared":
            hits = self._snippet_ceiling(app, hits)
        cov.lane("live_check").skipped("not_enabled", _LIVE_CHECK_REASON)
        answer_id = _answer_id("search_past", mode, text, window.raw_from, window.raw_to, count)
        self._log.put(answer_id, [(hit.page.url, hit.hit_id) for hit in hits])
        timeline = self._timeline_of(cov, ranked, window)
        data = {
            "answer_id": answer_id,
            "query": text,
            "window": bounds,
            "hits": [hit.to_dict() for hit in hits],
            "voices": _voices(hits),
            "timeline": timeline,
            "dead_pages": [],
            "archived_of_dead": [],
        }
        cov.thin_evidence(sum(1 for hit in hits if hit.label in dating.PERIOD_EVIDENCE))
        cov.remote(0, 0)
        return envelope.ok(data, coverage=cov, request=request)

    def _timeline_of(
        self, cov: Coverage, ranked: Sequence[Hit], window: DemoWindow
    ) -> list[dict[str, Any]]:
        try:
            buckets = self._buckets(ranked, window, _grain(window))
        except ValueError:
            cov.note("timeline", "the window is too long for a timeline")
            return []
        if not any(bucket.total for bucket in buckets):
            return []
        return [bucket.to_dict() for bucket in buckets]

    def search(self, app: App, query: str, limit: int = 20, mode: str = "shared") -> dict[str, Any]:
        """Search the pages of the lane ``local`` with no window; an envelope, never raises.

        Best score first, then ``url_key``; snippets cut to the quote
        ceilings in shared mode; the URLs and hit ids logged under the answer
        id. Data ``{"answer_id", "query", "hits"}``. A bad query, limit or
        mode gives a ``bad_request`` envelope.
        """
        echo = {"tool": "search", "query": _echo(query), "limit": _echo(limit), "mode": _echo(mode)}
        try:
            text = _check_query(query)
            count = _check_limit(limit, _MAX_LIMIT)
            _gate_context(mode)
        except ValueError as exc:
            return envelope.from_exception(exc, request=echo)
        request = {"tool": "search", "query": text, "limit": count, "mode": mode}
        cov = Coverage(clock=app.clock)
        cov.exclusions(app.exclusions.version(), app.exclusions.freshness())
        window = DemoWindow.of(None, None)
        # Build 2's search reads the local lane alone and merges nothing, so a hit records
        # no lane and its page shows its source (models.Page.to_dict), as there.
        raw = [
            dataclasses.replace(hit, page=dataclasses.replace(hit.page, lanes=[]))
            for hit in self._lane_hits("local", text, window, mode)
        ]
        raw.sort(key=lambda hit: (-hit.score, util.url_key(hit.page.url)))
        finished = self._finish(app, raw[:count], window, mode)
        hits = self._snippet_ceiling(app, finished) if mode == "shared" else finished
        cov.lane("local").searched(len(hits), window=(None, None))
        answer_id = _answer_id("search", mode, text, None, None, count)
        self._log.put(answer_id, [(hit.page.url, hit.hit_id) for hit in hits])
        data = {"answer_id": answer_id, "query": text, "hits": [hit.to_dict() for hit in hits]}
        return envelope.ok(data, coverage=cov, request=request)

    def fetch(
        self,
        app: App,
        url: str,
        when: object = None,
        max_chars: int = 20000,
        *,
        question: str | None = None,
        worker: bool = False,
        mode: str = "shared",
        coverage: Coverage | None = None,
    ) -> DemoFetchResult:
        """One capture of a demo page, the one nearest ``when`` (the newest without it).

        A replay link stands for the address inside it (and its time for
        ``when`` when none is given). ``fetched_via`` is ``local`` for a page
        with stored text, else ``wayback``; ``text`` is the stored text cut to
        ``max_chars`` in local mode and "" in shared mode (with the note "full
        text is shown in local mode only"); ``label`` is the page's period
        label against ``when``, "U" without it. ``question`` is never
        recorded. Raises ``ValueError`` for a bad url, ``when``,
        ``max_chars`` (1 to 200000), mode, question, worker or coverage;
        ``net.Excluded`` for an excluded address; ``net.NotArchived`` ("no
        copy of that address was found") for an address that is not a demo
        page; the fault's exception when a demo fault is set.
        """
        target = _check_url(url)
        when = _check_when(when)
        if isinstance(max_chars, bool) or not isinstance(max_chars, int):
            raise ValueError(f"max_chars must be a whole number, got {max_chars!r}")
        if not 1 <= max_chars <= _MAX_FETCH_CHARS:
            raise ValueError(f"max_chars must be from 1 to {_MAX_FETCH_CHARS}, got {max_chars}")
        _gate_context(mode)
        if question is not None and not isinstance(question, str):
            raise ValueError(f"question must be text or None, got {type(question).__name__}")
        if not isinstance(worker, bool):
            raise ValueError(f"worker must be True or False, got {worker!r}")
        if worker and not app.cfg.worker_enabled:
            raise ValueError("worker=True is for the frontier worker, which is turned off")
        if coverage is not None and not isinstance(coverage, Coverage):
            raise ValueError(f"coverage must be a coverage.Coverage, got {type(coverage).__name__}")
        unwrapped = util.unwrap_archive_url(target)
        if unwrapped != target:
            stamp = _replay_timestamp(target)
            target = _check_url(unwrapped)
            if when is None and stamp is not None:
                if util.parse_date(stamp) is None:
                    raise ValueError("the replay link's timestamp is not a readable date")
                when = stamp
        if app.exclusions.is_excluded(target, when):  # type: ignore[arg-type]
            raise net.Excluded()
        fault = _current_fault()
        if fault is not None:
            if coverage is not None:
                status, reason, retry = _fault_skip(fault, app)
                coverage.lane("wayback").skipped(status, reason, retry_after_s=retry)
            raise _fault_error(fault, app)
        page = self._page_at(target)
        if page is None:
            if coverage is not None:
                coverage.lane("wayback").searched(0)
            raise net.NotArchived()
        row = _nearest_capture(page.captures, when)
        capture_ts = util.to_iso(row["timestamp"])
        if app.exclusions.is_excluded(page.url, capture_ts):  # type: ignore[arg-type]
            raise net.Excluded()
        via = "local" if page.text is not None else "wayback"
        snippet = page.snippet
        if mode == "shared" and snippet:
            words = _count_words(page.text) if page.text is not None else None
            ceiling = app.cfg.quote_max_words
            if words is not None:
                ceiling = min(ceiling, max(1, math.floor(app.cfg.quote_max_fraction * words)))
            snippet = _cut_words(snippet, ceiling) or None
        date_basis = page.date_basis if page.date_basis != "bookmark" else "capture"
        found = Page(
            url=page.url,
            host="",
            title=page.title,
            snippet=snippet,
            source=page.source if via == "local" else "wayback",
            capture_ts=capture_ts,
            dateline=page.dateline,
            date_basis=date_basis,
            replay_url=_replay_url(page.url, row["timestamp"]),
            digest=row["digest"],
        )
        label = (
            DemoWindow.of(when, when).label(found.dateline, found.capture_ts)
            if when is not None
            else "U"
        )
        notes: list[str] = []
        if mode == "local":
            full = page.text or ""
            text, truncated = full[:max_chars], len(full) > max_chars
        else:
            text, truncated = "", False
            notes.append(_NOTE_SHARED_TEXT)
        if coverage is not None:
            coverage.lane(via).searched(1)
        return DemoFetchResult(
            page=found,
            text=text,
            fetched_via=via,
            truncated=truncated,
            label=label,
            notes=notes,
            page_id=self.page_id(page) if page.text is not None else None,
        )

    def timeline(
        self,
        hits_or_query: Sequence[Hit] | str,
        date_from: object,
        date_to: object,
        grain: str = "year",
        *,
        app: App | None = None,
        mode: str = "shared",
        limit: int = 500,
    ) -> list[DemoBucket]:
        """The hits per year or month of the window, per period label (Build 2 11.3).

        ``hits_or_query`` is a list of finished hits, or a query string: then
        the pages of the lane ``local`` in the window that match it (at most
        ``limit``, best first, through the ledger and the licence gate for
        ``mode``). A hit is placed by the first of its dateline, capture and
        evidence date inside the window. One bucket per year or month from the
        window's start to its end (an open side takes the earliest or latest
        placed date; [] when nothing is placed then). Raises ``ValueError``
        for a bad grain, mode, window or ``limit`` (1 to 500), a query string
        without ``app``, hits that are not ``models.Hit``, or more than 600
        buckets.
        """
        if not isinstance(grain, str) or grain not in ("year", "month"):
            raise ValueError(f"grain must be one of year, month, got {grain!r}")
        _gate_context(mode)
        _check_limit(limit, _MAX_TIMELINE_LIMIT)
        window = DemoWindow.of(date_from, date_to)
        if isinstance(hits_or_query, str):
            if app is None:
                raise ValueError("a timeline of a query string needs the app (its local store)")
            text = _check_query(hits_or_query)
            raw = self._lane_hits("local", text, window, mode)
            raw = self._order(self._finish(app, raw, window, mode))[:limit]
            hits = raw
        else:
            if isinstance(hits_or_query, bytes | Mapping) or not isinstance(
                hits_or_query, Iterable
            ):
                raise ValueError("hits_or_query must be a list of models.Hit or a query string")
            hits = list(hits_or_query)
            for hit in hits:
                if not isinstance(hit, Hit):
                    raise ValueError(f"timeline takes models.Hit objects, got {type(hit).__name__}")
        return self._buckets(hits, window, grain)

    @staticmethod
    def _buckets(hits: Sequence[Hit], window: DemoWindow, grain: str) -> list[DemoBucket]:
        placed: list[tuple[tuple[int, int], str]] = []
        for hit in hits:
            for value in (hit.page.dateline, hit.page.capture_ts, hit.evidence_date):
                if value and window.contains(value):
                    when = util.parse_date(value)
                    if when is not None:
                        placed.append(
                            ((when.year, when.month if grain == "month" else 1), hit.label)
                        )
                    break
        first = None if window.start is None else _bucket_key(window.start, grain)
        last = None if window.end is None else _bucket_key(window.end, grain)
        if placed:
            first = first or min(key for key, _ in placed)
            last = last or max(key for key, _ in placed)
        if first is None or last is None:
            return []
        if grain == "year":
            size = last[0] - first[0] + 1
        else:
            size = (last[0] - first[0]) * 12 + (last[1] - first[1]) + 1
        if size > _MAX_BUCKETS:
            raise ValueError(f"a timeline of more than {_MAX_BUCKETS} buckets; use a larger grain")
        counts: dict[tuple[int, int], dict[str, int]] = {}
        year, month = first
        for _ in range(size):
            counts[(year, month)] = dict.fromkeys(dating.PERIOD_ORDER, 0)
            if grain == "year":
                year += 1
            else:
                year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        for key, label in placed:
            counts[key][label] += 1
        return [
            DemoBucket(
                f"{year:04d}" if grain == "year" else f"{year:04d}-{month:02d}",
                labels,
                sum(labels.values()),
            )
            for (year, month), labels in counts.items()
        ]

    def trails(
        self, app: App, answer_id: str, hit_id: str, *, mode: str = "shared", limit: int = 20
    ) -> list[DemoTrail]:
        """The next steps from hit ``hit_id`` of answer ``answer_id`` (Build 2 11.4).

        Candidates are the page's outlinks, the answer's other URLs of the
        same voice and, in local mode, the Delicious pages sharing at least 2
        of the page's tags; only URLs the answer returned are kept, never the
        hit's own, none the ledger excludes; an address found by several kinds
        keeps the first kind; ordered by kind, then URL, at most ``limit``.
        Raises ``ValueError("unknown or expired answer id")``,
        ``ValueError("that hit is not part of this answer")``, or for a bad
        mode or a ``limit`` outside 1..100.
        """
        _gate_context(mode)
        _check_limit(limit, _MAX_TRAILS)
        urls = self._answers.urls(answer_id)
        if not urls:
            raise ValueError("unknown or expired answer id")
        url = self._answers.url_of(answer_id, hit_id)
        if url is None:
            raise ValueError("that hit is not part of this answer")
        own_key = util.url_key(url)
        candidates: list[tuple[str, str]] = []
        page = self._page_at(url)
        if page is not None:
            candidates.extend(("outlink", link) for link in page.outlinks)
        own_voice = _voice_of(url)
        if own_voice:
            candidates.extend(
                ("same_voice", other) for other in urls if _voice_of(other) == own_voice
            )
        if mode == "local" and page is not None and self._lane_ready("delicious", mode):
            candidates.extend(("co_tagged", other) for other in self._co_tagged(page))
        returned: dict[str, str] = {}
        for answered in urls:
            returned.setdefault(util.url_key(answered), answered)
        best: dict[str, tuple[int, str]] = {}
        for kind, candidate in candidates:
            key = util.url_key(candidate)
            if not key or key == own_key or key not in returned:
                continue
            shown = returned[key]
            try:
                if app.exclusions.is_excluded(candidate) or app.exclusions.is_excluded(shown):
                    continue
            except ValueError:
                continue
            rank = _TRAIL_KINDS.index(kind)
            if key not in best or rank < best[key][0]:
                best[key] = (rank, shown)
        ordered = sorted(best.values(), key=lambda item: (item[0], item[1]))[:limit]
        return [
            DemoTrail(
                kind=_TRAIL_KINDS[rank],
                url=shown,
                hit_id=self._answers.hit_id_of(answer_id, shown),
                note=_TRAIL_NOTES[_TRAIL_KINDS[rank]],
            )
            for rank, shown in ordered
        ]

    def _lane_ready(self, name: str, mode: str) -> bool:
        return any(plan.name == name and plan.status == "ready" for plan in self._plans[mode])

    def _co_tagged(self, page: DemoPage) -> list[str]:
        """Delicious pages sharing at least 2 of ``page``'s top 5 tags; most shared, then url_key.

        Every demo tag is used once per page, so the top 5 (by count, ties
        alphabetical, as Build 2 counts them) are the first 5 in alphabetical order.
        """
        if not page.tags:
            return []
        top = set(sorted(set(page.tags))[:_CO_TAG_TOP])
        if len(top) < _CO_TAG_MIN_SHARED:
            return []
        scored: list[tuple[int, str, str]] = []
        for other in self.data.pages:
            if other.id == page.id or other.lane != "delicious" or not other.tags:
                continue
            shared = len(set(other.tags) & set(top))
            if shared >= _CO_TAG_MIN_SHARED:
                scored.append((-shared, util.url_key(other.url), other.url))
        return [url for _, _, url in sorted(scored)]

    def extractive_answer(
        self,
        app: App,
        question: str,
        date_from: object,
        date_to: object,
        mode: str = "shared",
        *,
        hits: Sequence[Hit] | None = None,
        limit: int = 30,
    ) -> DemoAnswer:
        """The extractive answer to ``question`` for the window, from the demo texts (Build 2 12.1).

        Candidates are ``hits`` when given, else the matching pages of the lane
        ``local`` in the window (at most ``2 * limit``, best first); all go
        through the ledger and the licence gate and the first ``limit`` are
        kept. Each page with text is quoted once: whole-word slices around the
        question's words (at most 25 words and 10 percent of the page, one per
        page and three per voice in shared mode; 60 words and three per page
        in local mode). P1, P2 and E quotes go to ``period``, P3 to
        ``later_copies``, numbered across both; B, L and U pages are counted
        in a note. Raises ``ValueError`` for a bad question (empty or over
        500 characters), a window open on both sides or unreadable, a bad
        mode, a ``limit`` outside 1..100, or hits that are not ``models.Hit``.
        """
        text = _check_query(question, "question")
        window = DemoWindow.of(date_from, date_to, require=True)
        context = _gate_context(mode)
        count = _check_limit(limit, _MAX_LIMIT)
        if hits is not None:
            if isinstance(hits, str | bytes | Mapping) or not isinstance(hits, Iterable):
                raise ValueError("hits must be a list of models.Hit")
            given = list(hits)
            for hit in given:
                if not isinstance(hit, Hit):
                    raise ValueError(f"hits must hold models.Hit objects, got {type(hit).__name__}")
            candidates = given
        else:
            raw = self._lane_hits("local", text, window, mode)
            candidates = self._order(self._finish(app, raw, window, mode))[: 2 * count]
        bounds = window.to_dict()
        cov = Coverage(clock=app.clock)
        cov.window(window.raw_from, window.raw_to)
        cov.exclusions(app.exclusions.version(), app.exclusions.freshness())
        finished = self._finish(app, candidates, window, mode)[:count]
        cov.lane("local").searched(len(finished), window=(bounds["from"], bounds["to"]))
        cfg = app.cfg
        terms = _query_terms(text)
        per_result = _LOCAL_QUOTES_PER_RESULT if mode == "local" else int(cfg.quotes_per_result)
        drafts: list[tuple[int, dict[str, Any]]] = []
        seen: set[int] = set()
        outside = 0
        for order, hit in enumerate(finished):
            page_id = hit.extra.get("page_id")
            page = self._page_by_id(page_id)
            if page is None or page.text is None or page_id in seen:
                continue
            key = util.url_key(hit.page.url)
            if not key or util.url_key(page.url) != key:
                continue
            if not licences.gate([self._row(page)], context, app.sources):
                continue
            seen.add(page_id)  # type: ignore[arg-type]
            label = dating.period_label(
                hit.page.dateline, hit.page.capture_ts, bounds["from"], bounds["to"]
            )
            if label not in _PERIOD_LABELS + _LATER_LABELS:
                outside += 1
                continue
            stored = page.text
            ceiling = _word_ceiling(cfg, mode, _count_words(stored))
            spans = _quote_spans(stored, terms, ceiling, per_result)
            common = {
                "hit_id": hit.hit_id,
                "page_id": page_id,
                "url": hit.page.url,
                "label": label,
                "voice": hit.voice,
                "voice_basis": "voice_key",
                "dateline": hit.page.dateline,
                "capture_ts": hit.page.capture_ts,
                "date_basis": hit.page.date_basis,
                "replay_url": hit.page.replay_url,
            }
            for start, end in spans:
                drafts.append(
                    (order, dict(common, text=stored[start:end], start=start, end=end, note=""))
                )
        if mode == "shared":
            kept: list[tuple[int, dict[str, Any]]] = []
            per_voice: Counter[str] = Counter()
            for order, values in drafts:
                group = _quote_group(values["url"])
                if per_voice[group] >= cfg.quotes_per_voice:
                    continue
                per_voice[group] += 1
                kept.append((order, values))
            drafts = kept

        def order_key(draft: tuple[int, dict[str, Any]]) -> tuple[Any, ...]:
            order, values = draft
            return (
                _LABEL_RANK[values["label"]],
                _year_key(values["dateline"], values["capture_ts"]),
                values["voice"],
                order,
                -1 if values["start"] is None else values["start"],
            )

        period_drafts = sorted(
            (d for d in drafts if d[1]["label"] in _PERIOD_LABELS), key=order_key
        )
        later_drafts = sorted((d for d in drafts if d[1]["label"] in _LATER_LABELS), key=order_key)
        numbered = [
            DemoQuote(n=n, **values)
            for n, (_, values) in enumerate([*period_drafts, *later_drafts], start=1)
        ]
        period = numbered[: len(period_drafts)]
        later = numbered[len(period_drafts) :]
        notes: list[str] = []
        if outside == 1:
            notes.append("1 result outside the period was not quoted")
        elif outside > 1:
            notes.append(f"{outside} results outside the period were not quoted")
        return DemoAnswer(
            question=text,
            window=bounds,
            mode=mode,
            opening=_opening_for(period),
            period=period,
            later_copies=later,
            notes=notes,
            coverage=cov.to_dict(),
        )

    def validate(self, answer: DemoAnswer | Mapping[str, Any], app: App, mode: str) -> DemoReport:
        """Check an answer for serving in ``mode`` by every rule of Build 2 12.2.

        ``answer`` is a ``DemoAnswer`` or its ``to_dict()`` form. The rules:
        unknown_page, not_exact, excluded, licence, label_mismatch,
        wrong_section, over_ceiling (shared mode), opening and numbering; a
        quote failing a quote rule is dropped, never repaired. Raises
        ``ValueError`` for a bad mode or an answer whose shape cannot be read.
        """
        context = _gate_context(mode)
        if isinstance(answer, DemoAnswer):
            parsed = DemoAnswer.from_dict(answer.to_dict())
        elif isinstance(answer, Mapping):
            parsed = DemoAnswer.from_dict(answer)
        else:
            raise ValueError(
                f"answer must be an Answer or its dict form, got {type(answer).__name__}"
            )
        cfg = app.cfg
        low, high = parsed.window["from"], parsed.window["to"]
        errors: list[DemoIssue] = []
        dropped: list[int] = []
        kept_period: list[DemoQuote] = []
        per_page: Counter[int] = Counter()
        per_voice: Counter[str] = Counter()
        for section, quotes, allowed in (
            ("period", parsed.period, _PERIOD_LABELS),
            ("later", parsed.later_copies, _LATER_LABELS),
        ):
            for quote in quotes:
                broken: list[str] = []
                page = self._page_by_id(quote.page_id)
                stored = page.text if page is not None and page.text is not None else None
                key = util.url_key(quote.url)
                if stored is None or page is None or not key or util.url_key(page.url) != key:
                    broken.append("unknown_page")
                body = stored or ""
                if quote.text is not None and body[quote.start : quote.end] != quote.text:
                    broken.append("not_exact")
                try:
                    excluded = bool(app.exclusions.is_excluded(quote.url, quote.capture_ts))
                except ValueError:
                    excluded = True
                if excluded:
                    broken.append("excluded")
                if stored is not None and page is not None:
                    if not licences.gate([self._row(page)], context, app.sources):
                        broken.append("licence")
                if dating.period_label(quote.dateline, quote.capture_ts, low, high) != quote.label:
                    broken.append("label_mismatch")
                if quote.label not in allowed:
                    broken.append("wrong_section")
                if mode == "shared":
                    group = _quote_group(quote.url)
                    per_page[quote.page_id] += 1
                    per_voice[group] += 1
                    too_long = quote.text is not None and _count_words(quote.text) > _word_ceiling(
                        cfg, mode, _count_words(body)
                    )
                    if (
                        too_long
                        or per_page[quote.page_id] > cfg.quotes_per_result
                        or per_voice[group] > cfg.quotes_per_voice
                    ):
                        broken.append("over_ceiling")
                errors.extend(DemoIssue(rule, quote.n, _MESSAGES[rule]) for rule in broken)
                if broken:
                    if quote.n not in dropped:
                        dropped.append(quote.n)
                elif section == "period":
                    kept_period.append(quote)
        if parsed.opening != _opening_for(kept_period):
            errors.append(DemoIssue("opening", None, _MESSAGES["opening"]))
        numbers = [quote.n for quote in (*parsed.period, *parsed.later_copies)]
        if numbers != list(range(1, len(numbers) + 1)):
            errors.append(DemoIssue("numbering", None, _MESSAGES["numbering"]))
        return DemoReport(ok=not errors, errors=errors, dropped=dropped)

    def open_budget(self, cap: int | None = None) -> contextlib.AbstractContextManager[Any]:
        """The per-answer budget: ``net.answer_budget(cap)`` (the demo never spends it)."""
        return net.answer_budget(cap)

    def wayback_of(self, app: App) -> DemoWayback:
        """The object with ``history`` and ``host_captures`` over the demo captures."""
        return DemoWayback(self, app)

    def answers_of(self, app: App) -> DemoAnswers:
        """The demo's answers log (``url_of`` and the other readers of Build 2's answers log)."""
        return self._answers

    def lanes_of(self, app: App, mode: str) -> list[DemoLanePlan]:
        """The lane plans of ``site.json`` for ``mode``, in their order; ValueError for a bad mode."""
        _gate_context(mode)
        return list(self._plans[mode])

    def window_of(self, date_from: object, date_to: object, *, require: bool = False) -> DemoWindow:
        """``DemoWindow.of``: the window semantics of Build 2 3.2; raises ``ValueError``."""
        return DemoWindow.of(date_from, date_to, require=require)


def _query_terms_plain(query: str) -> list[str]:
    """Contract 13.3 matching terms: ``\\w{3,}`` of the lower-cased query, first kept, at most 10."""
    terms: list[str] = []
    for term in _TERM_RE.findall(query.lower()):
        if term not in terms:
            terms.append(term)
            if len(terms) == _MAX_TERMS:
                break
    return terms


def _check_lane_names(names: object) -> list[str] | None:
    if names is None:
        return None
    if isinstance(names, str | bytes | Mapping) or not isinstance(names, Iterable):
        raise ValueError("lanes must be a list of lane names, not a single string")
    checked: list[str] = []
    for name in names:
        if not isinstance(name, str) or name not in tools.LANE_NAMES:
            raise ValueError(
                f"unknown lane {name!r}; expected one of {', '.join(tools.LANE_NAMES)}"
            )
        if name not in checked:
            checked.append(name)
    return checked or None


def _check_when(when: object) -> object:
    if when is None or (isinstance(when, str) and not when.strip()):
        return None
    DemoWindow.of(when, when)
    return when


def _nearest_capture(captures: Sequence[Mapping[str, Any]], when: object) -> Mapping[str, Any]:
    """The capture nearest ``when`` (ties: the earlier); the newest when ``when`` is None."""
    if when is None:
        return captures[-1]
    target = util.parse_date(when)  # type: ignore[arg-type]
    if target is None:
        return captures[-1]

    def distance(row: Mapping[str, Any]) -> tuple[float, str]:
        at = util.parse_date(row["timestamp"])
        gap = math.inf if at is None else abs((at - target).total_seconds())
        return gap, row["timestamp"]

    return min(captures, key=distance)


def _bucket_key(when: datetime, grain: str) -> tuple[int, int]:
    return (when.year, when.month if grain == "month" else 1)


def _grain(window: DemoWindow) -> str:
    """``month`` for a window with both bounds and at most 24 months long, else ``year``."""
    if window.start is None or window.end is None:
        return "year"
    months = (window.end.year - window.start.year) * 12 + window.end.month - window.start.month
    return "month" if months + 1 <= _MONTH_GRAIN_MONTHS else "year"


def _voices(hits: Sequence[Hit]) -> list[dict[str, Any]]:
    """One summary per voice: ``{"voice", "kind", "hits", "labels"}``; most hits first."""
    found: dict[str, dict[str, Any]] = {}
    for hit in hits:
        key = _voice_group(hit)
        entry = found.get(key)
        if entry is None:
            try:
                kind = voice.voice_kind(hit.page.url)
            except ValueError:
                kind = "unknown"
            entry = found[key] = {"voice": key, "kind": kind, "hits": 0, "labels": {}}
        entry["hits"] += 1
        entry["labels"][hit.label] = entry["labels"].get(hit.label, 0) + 1
    for entry in found.values():
        entry["labels"] = {
            label: entry["labels"][label]
            for label in dating.PERIOD_ORDER
            if label in entry["labels"]
        }
    return sorted(found.values(), key=lambda entry: (-entry["hits"], entry["voice"]))


# ================================================================ middleware


class FaultHeaderMiddleware:
    """Pure ASGI: reads ``X-Pastsearch-Demo-Fail`` into the request's scope tags.

    For an http scope with the header: a value in ``DEMO_FAULTS`` sets
    ``scope[httpsec.SCOPE_TAGS_KEY] = {"demo_fault": value}`` (on a copy of the
    scope); any other value is answered at once with the ``bad_request``
    envelope ``UNKNOWN_FAULT_MESSAGE`` and the security headers (this
    middleware sits outside ``SecurityHeadersMiddleware``). No header, and
    every other scope type (lifespan, websocket), pass through untouched.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Wrap ``app``."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass the request on, tagged; or answer 400 for an unknown fault name."""
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        wanted = DEMO_FAULT_HEADER.encode("latin-1")
        values = [
            value
            for name, value in scope.get("headers") or ()
            if isinstance(name, bytes) and name.lower() == wanted
        ]
        if not values:
            await self.app(scope, receive, send)
            return
        texts = {value.decode("latin-1").strip() for value in values}
        if len(texts) == 1 and next(iter(texts)) in DEMO_FAULTS:
            tagged = dict(scope)
            tagged[httpsec.SCOPE_TAGS_KEY] = {"demo_fault": next(iter(texts))}
            await self.app(tagged, receive, send)
            return
        response = httpsec.envelope_response(
            envelope.error("bad_request", UNKNOWN_FAULT_MESSAGE),
            headers=httpsec.security_headers(),
        )
        await response(scope, receive, send)


# ==================================================================== server


@dataclass
class DemoServer:
    """The demo's assembled app: ``assembly`` (``serve.Assembly``), its ``asgi`` and the ``root``.

    ``asgi`` is ``assembly.asgi``, already wrapped by ``FaultHeaderMiddleware``.
    ``close`` closes the assembly and then removes ``root`` when
    ``build_demo`` created it.
    """

    assembly: Assembly
    asgi: ASGIApp
    root: Path
    owns_root: bool = field(default=False, repr=False)

    def close(self) -> None:
        """``assembly.close()``, then remove ``root`` if ``build_demo`` made it. Idempotent."""
        self.assembly.close()
        if self.owns_root:
            shutil.rmtree(self.root, ignore_errors=True)


def build_demo(
    *,
    mode: str = "shared",
    host: str = "127.0.0.1",
    port: int = 8000,
    root: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    environ: Mapping[str, str] | None = None,
    plans: Mapping[str, Mapping[str, int]] | None = None,
) -> DemoServer:
    """The demo app (contract 13.4): an App on a fresh store, a KeyStore and the assembled server.

    ``root`` is where the store and the keys live (default: a new temporary
    folder, removed by ``DemoServer.close``). The configuration keeps no
    question (``asks_retention_days`` 0) and allows no Archive request
    (``daily_wayback_requests`` 0) and no request to any other service
    (``daily_lane_requests`` 0 for each). ``transport`` is passed to ``App`` (tests
    pass one that fails on any request). ``environ`` (default
    ``os.environ``) is read for ``PASTSEARCH_TOKEN`` only. ``plans`` replaces
    the default plans. Raises ``ValueError`` for a bad mode, host, port, plan
    or demo data file, and whatever building a part raises; anything opened
    is closed again first (and a folder it made removed).
    """
    from pastsearch import serve
    from pastsearch.app import App
    from pastsearch.keys import KeyStore

    made = root is None
    folder = Path(tempfile.mkdtemp(prefix="pastsearch-demo-")) if root is None else Path(root)
    env = os.environ if environ is None else environ
    opened: list[Callable[[], object]] = []
    try:
        settings_cfg: dict[str, Any] = {
            "archive_root": folder / "archive",
            "models_root": folder / "models",
            "mode": mode,
            "bind_host": host,
            "bind_port": port,
            "daily_wayback_requests": 0,
            # Every other service gets no request a day either: the demo sends nothing,
            # even if a later change reached a real lane by mistake.
            "daily_lane_requests": dict.fromkeys(DAILY_LANE_NAMES, 0),
            "asks_retention_days": 0,
        }
        if plans is not None:
            settings_cfg["plans"] = plans
        cfg = Config(**settings_cfg)
        data = load_demo_data()
        app = App(cfg, transport=transport)
        opened.append(app.close)
        token = (env.get(TOKEN_ENV) or "").strip() or None
        keystore = KeyStore(
            cfg.keys_db_path, cfg.plans, operator_token=token, routes=tools.route_names()
        )
        opened.append(keystore.close)
        settings = httpsec.ServerSettings.from_config(
            cfg, notice=data.notice, examples=data.examples
        )
        assembly = serve.assemble(
            cfg,
            app=app,
            keystore=keystore,
            retrieval=DemoRetrieval(data).retrieval(),
            settings=settings,
            wrappers=[FaultHeaderMiddleware],
            environ=env,
        )
    except BaseException:
        for close in reversed(opened):
            with contextlib.suppress(Exception):
                close()
        if made:
            shutil.rmtree(folder, ignore_errors=True)
        raise
    return DemoServer(assembly=assembly, asgi=assembly.asgi, root=folder, owns_root=made)


def run_demo(
    *,
    mode: str = "shared",
    host: str = "127.0.0.1",
    port: int = 8000,
    check_only: bool = False,
    out: TextIO | None = None,
    err: TextIO | None = None,
    run_server: Callable[[Any], None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Build the demo and serve it (``serve.serve_assembly`` with ``DEMO_BANNER``); an exit code.

    Returns what ``serve_assembly`` returns (0 after the server stops, or at
    once with ``check_only``; 2 when the configuration is refused), or 2 when
    the demo cannot be built: a ``ValueError`` or ``FileNotFoundError`` prints
    its message on ``err``, any other exception only its type name. The demo
    is always closed before returning. ``out`` and ``err`` None mean the
    process's standard output and error at the time of the call (not at
    import, so a replaced ``sys.stdout`` is honoured).
    """
    from pastsearch import serve

    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    try:
        demo = build_demo(mode=mode, host=host, port=port, environ=environ)
    except (ValueError, FileNotFoundError) as exc:
        print(f"pastsearch: cannot start the demo: {exc}", file=err)
        return 2
    except Exception as exc:  # its text may hold anything: show the type only
        print(f"pastsearch: cannot start the demo: {type(exc).__name__}", file=err)
        return 2
    try:
        return serve.serve_assembly(
            demo.assembly,
            extra_lines=[DEMO_BANNER],
            check_only=check_only,
            out=out,
            err=err,
            run_server=run_server,
        )
    finally:
        demo.close()


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m pastsearch.mock [--host H] [--port N] [--mode shared|local] [--check]``.

    Runs ``run_demo`` and returns its exit code; ``--check`` prints the
    banner and stops without serving.
    """
    parser = argparse.ArgumentParser(
        prog="pastsearch demo", description="Serve pastsearch over invented demo data."
    )
    parser.add_argument("--host", default="127.0.0.1", help="the address to listen on")
    parser.add_argument("--port", type=int, default=8000, help="the port to listen on")
    parser.add_argument("--mode", choices=MODES, default="shared", help="shared or local")
    parser.add_argument(
        "--check", action="store_true", help="check the configuration and print the banner only"
    )
    args = parser.parse_args(argv)
    return run_demo(mode=args.mode, host=args.host, port=args.port, check_only=args.check)


if __name__ == "__main__":
    raise SystemExit(main())
