"""Configuration: paths, rate limits, budgets, allow and deny lists, the User-Agent.

Every setting has a default that suits the planned host, so ``Config()`` alone
is a working configuration. ``load_config`` layers the operator's choices on
top, in this order (a later layer wins):

1. the defaults below;
2. a YAML file: the ``path`` argument, else the file named by the
   ``PASTSEARCH_CONFIG`` environment variable (a mapping of field name to
   value; an unknown key is an error, so a typo never passes silently);
3. environment variables ``PASTSEARCH_<FIELD>`` (upper case), for example
   ``PASTSEARCH_CONTACT`` or ``PASTSEARCH_CDX_PER_MINUTE``. Their text is
   coerced to the field's type: booleans accept ``1/0``, ``true/false``,
   ``yes/no``, ``on/off``; lists are comma-separated; lists of paths
   (``external_warc_roots``) are separated by the operating system's path
   separator (``os.pathsep``: ``:`` on Linux, ``;`` on Windows); paths may
   start with ``~``. An empty variable counts as not set, so a blank entry in
   a compose file can never wipe the deny list; clear a list in the YAML file
   instead. ``plans`` and ``daily_lane_requests`` are nested mappings and are
   read from the YAML file only; ``PASTSEARCH_PLANS`` and
   ``PASTSEARCH_DAILY_LANE_REQUESTS`` are refused rather than silently ignored.

The seven derived paths (``data_root``, ``warc_root``, ``delicious_root``,
``wishlist_path``, ``ledger_path``, ``keys_db_path``, ``evidence_root``) follow
``archive_root`` (and the last four follow ``data_root``) unless they are set
themselves.
``dataclasses.replace`` copies the derived values as they are; pass them as
``None`` to derive them again.

This module must never hold or reveal a secret. ``PASTSEARCH_TOKEN`` (the
operator's access token, ``TOKEN_ENV``) and ``PASTSEARCH_LEDGER_KEY`` (the
HMAC key of the exclusion feed, ``LEDGER_KEY_ENV``) live in the environment
only: no ``Config`` field, ``repr`` or error message ever carries their
values, and the modules that need them read them from the environment
themselves. This module also never touches the file system beyond reading
the YAML file it is asked for, and never makes a network request.
"""

from __future__ import annotations

import ipaddress
import math
import os
import re
import typing
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

import yaml

from pastsearch import __version__
from pastsearch.util import host_matches, host_of

__all__ = [
    "CONFIG_ENV",
    "CONTACT_PLACEHOLDER",
    "DAILY_LANE_NAMES",
    "DEFAULT_DAILY_LANE_REQUESTS",
    "DEFAULT_DENY_HOSTS",
    "DEFAULT_PLANS",
    "DEFAULT_SHALLOW_PATTERNS",
    "ENV_PREFIX",
    "LEDGER_KEY_ENV",
    "MAX_AGENT_MODEL_CHARS",
    "MAX_CDX_PER_MINUTE",
    "MAX_DAILY_LANE_REQUESTS",
    "MAX_DAILY_WAYBACK_REQUESTS",
    "MAX_LANE_PER_SECOND",
    "MAX_PER_ANSWER_CAP",
    "MAX_QUOTES_PER_RESULT",
    "MAX_QUOTES_PER_VOICE",
    "MAX_QUOTE_FRACTION",
    "MAX_QUOTE_WORDS",
    "MAX_RECHECK_DAYS",
    "MAX_SIMHASH_DISTANCE",
    "MAX_TOOL_FETCH_PER_SECOND",
    "MAX_WORKER_FETCH_PER_SECOND",
    "MODES",
    "PACKAGED_SOURCES_PATH",
    "PLAN_LIMIT_KEYS",
    "REQUIRED_PLANS",
    "TOKEN_ENV",
    "Config",
    "load_config",
]

ENV_PREFIX = "PASTSEARCH_"
CONFIG_ENV = "PASTSEARCH_CONFIG"

# Secrets: read from the environment by the modules that need them, never a
# Config field, never in a repr or an error message, never in the YAML file.
TOKEN_ENV = "PASTSEARCH_TOKEN"
LEDGER_KEY_ENV = "PASTSEARCH_LEDGER_KEY"
_SECRET_ENVS = frozenset({TOKEN_ENV, LEDGER_KEY_ENV})

# "shared" (the default): other people may reach the server. "local": only
# the operator. Whether "local" is actually granted (loopback bind, a token,
# no forwarding headers) is decided by mode.py, not here.
MODES: tuple[str, ...] = ("shared", "local")

# The Archive's pace (brief section 5) is a ceiling, not a suggestion: a
# configuration may go slower, never faster. net.py uses the same numbers.
MAX_CDX_PER_MINUTE = 24.0
MAX_TOOL_FETCH_PER_SECOND = 2.0
MAX_WORKER_FETCH_PER_SECOND = 1.0
MAX_PER_ANSWER_CAP = 6
MAX_DAILY_WAYBACK_REQUESTS = 50000

# Quoting in shared mode (DESIGN invariant 6) is a ceiling too: a configuration
# may quote less, never more, or a "quote" could be the whole page. A stored
# quote is checked again at least once a year.
MAX_QUOTE_WORDS = 25
MAX_QUOTE_FRACTION = 0.10
MAX_QUOTES_PER_RESULT = 1
MAX_QUOTES_PER_VOICE = 3
MAX_RECHECK_DAYS = 365

# Near-duplicate texts differ in at most this many of the 64 simhash bits. The
# band index of openexport/cluster.py finds every such pair only up to 3.
MAX_SIMHASH_DISTANCE = 3

# The other public archives (Arquivo.pt, HN search, the Common Crawl index)
# get a polite pace too; no configuration may push a lane past this.
MAX_LANE_PER_SECOND = 5.0

# Requests a day to each of the other services, counted by net.Net (the
# Archive's own daily count is daily_wayback_requests). "ia_items" is the
# Archive's item search and metadata APIs, which also count as Wayback
# requests. 0 means the lane sends nothing that day. YAML only; a partial
# mapping is merged over these defaults.
DAILY_LANE_NAMES: tuple[str, ...] = ("arquivo", "hn", "commoncrawl", "ia_items")
DEFAULT_DAILY_LANE_REQUESTS: Mapping[str, int] = MappingProxyType(
    {"arquivo": 500, "hn": 500, "commoncrawl": 500, "ia_items": 100}
)
MAX_DAILY_LANE_REQUESTS = 100000

# The model driving the requests, named in the User-Agent as the Archive's
# bots page asks of an AI agent: printable ASCII without "(", ")" or ";", so
# it can never break out of the User-Agent comment.
MAX_AGENT_MODEL_CHARS = 80
_AGENT_MODEL_FORBIDDEN = frozenset("();")

# Limits on callers of THIS server (not on the archives), per plan: requests
# per minute and per day, 0 meaning unlimited. They are placeholders for the
# operator to tune; keys.py enforces them. "anonymous" and "operator" must
# always exist.
PLAN_LIMIT_KEYS: tuple[str, ...] = ("per_minute", "per_day")
REQUIRED_PLANS: tuple[str, ...] = ("anonymous", "operator")
DEFAULT_PLANS: Mapping[str, Mapping[str, int]] = MappingProxyType(
    {
        "anonymous": MappingProxyType({"per_minute": 30, "per_day": 2000}),
        "free": MappingProxyType({"per_minute": 60, "per_day": 10000}),
        "research": MappingProxyType({"per_minute": 120, "per_day": 50000}),
        "commercial": MappingProxyType({"per_minute": 300, "per_day": 200000}),
        "operator": MappingProxyType({"per_minute": 0, "per_day": 0}),
    }
)

# The source registry shipped with the package, used while sources_path is None.
PACKAGED_SOURCES_PATH = Path(__file__).resolve().parent / "data" / "sources.json"

# The User-Agent must carry a way to reach the operator (brief section 5). Until
# the operator supplies one, this reserved, undeliverable address stands in.
CONTACT_PLACEHOLDER = "contact-not-set@example.invalid"

# Hosts the snowball never expands into. A plain name covers its subdomains;
# a name with a wildcard is a glob (see util.host_matches).
DEFAULT_DENY_HOSTS: tuple[str, ...] = (
    "reddit.com",
    "fanfiction.net",
    "archiveofourown.org",
    "pinterest.*",
    "facebook.com",
    "twitter.com",
    "x.com",
)

# Forum threads: worth one page, never a crawl. Each pattern is searched in the
# host (the ``^`` ones are meant for it) and in the path with its query.
DEFAULT_SHALLOW_PATTERNS: tuple[str, ...] = (
    r"^forums?\.",
    r"^boards?\.",
    r"/viewtopic\.php",
    r"/showthread\.php",
    r"/forums?/",
    r"/threads?/",
)

_DERIVED_PATHS = (
    "data_root",
    "warc_root",
    "delicious_root",
    "wishlist_path",
    "ledger_path",
    "keys_db_path",
    "evidence_root",
)
# Fields that the environment may not set (nested values belong in YAML).
_YAML_ONLY = frozenset({"plans", "daily_lane_requests"})
_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.IGNORECASE)


@dataclass
class Config:
    """Every setting pastsearch reads. See the module docstring for how files and env apply."""

    # Paths. The four derived ones are filled in by __post_init__ when left as None.
    archive_root: Path = Path("/archive/offline")
    models_root: Path = Path("/archive/models")
    data_root: Path = None  # type: ignore[assignment]  # archive_root / "pastsearch"
    warc_root: Path = None  # type: ignore[assignment]  # archive_root / "warc"; one folder per source
    delicious_root: Path = None  # type: ignore[assignment]  # archive_root / "corpus" / "delicious"
    wishlist_path: Path = None  # type: ignore[assignment]  # data_root / "wishlist.yaml"

    # Identification (brief section 5): "pastsearch/<version> (+<contact>)".
    contact: str = CONTACT_PLACEHOLDER

    # Manners towards the Internet Archive (brief section 5).
    cdx_per_minute: float = 24.0
    tool_fetch_per_second: float = 2.0
    worker_fetch_per_second: float = 1.0
    per_answer_cap: int = 6
    daily_cdx_rows: int = 20000
    daily_fetches: int = 50000
    cdx_cache_ttl_days: float = 7.0
    availability_cache_ttl_days: float = 30.0
    timeout_seconds: float = 15.0
    offline_after_failures: int = 3
    offline_probe_seconds: float = 30.0

    # Fetching and storing.
    store_live: bool = True
    check_dead_limit: int = 10
    max_body_bytes: int = 5_000_000

    # The snowball (brief section 8).
    deny_hosts: list[str] = field(default_factory=lambda: list(DEFAULT_DENY_HOSTS))
    allow_hosts: list[str] = field(default_factory=list)
    shallow_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_SHALLOW_PATTERNS))
    depth_limit: int = 2
    per_host_daily_cap: int = 200
    useful_threshold: float = 0.35

    # Companion services and optional lanes.
    searxng_url: str | None = None
    pywb_url: str | None = None
    pywb_collection: str = "wayback"
    enable_arquivo: bool = True
    enable_hn: bool = True
    enable_commoncrawl: bool = True

    # Deployment: who may reach the server, and where it listens. Whether
    # "local" is granted at run time is mode.py's decision (DESIGN section 2).
    mode: str = "shared"
    bind_host: str = "127.0.0.1"
    bind_port: int = 8000
    require_token: bool = False

    # The Wayback budget for a whole day (a ceiling like the other Archive
    # limits); 0 means no request to the Archive is ever sent.
    daily_wayback_requests: int = 1000
    worker_enabled: bool = False

    # Questions are kept this many days for the operator's review; 0 means
    # they are never recorded.
    asks_retention_days: int = 30

    # Folders of WARC or ARC files indexed where they lie (never copied).
    external_warc_roots: list[Path] = field(default_factory=list)

    # More derived paths (data_root / "ledger.db", data_root / "keys.db").
    ledger_path: Path = None  # type: ignore[assignment]
    keys_db_path: Path = None  # type: ignore[assignment]
    # None means the packaged registry, PACKAGED_SOURCES_PATH.
    sources_path: Path | None = None

    # Per-plan limits on callers of this server (see DEFAULT_PLANS). YAML only.
    plans: dict[str, dict[str, int]] = field(default_factory=lambda: _copy_plans(DEFAULT_PLANS))

    # Quoting in shared mode (DESIGN section 2): the longest quote in words and
    # as a share of the page's words, quotes per result and per voice.
    quote_max_words: int = 25
    quote_max_fraction: float = 0.10
    quotes_per_result: int = 1
    quotes_per_voice: int = 3
    # A stored quote whose last CDX confirmation is older than this is re-checked.
    recheck_days: int = 30

    # Pace for the other public archives, requests per second (at most 5).
    arquivo_per_second: float = 1.0
    hn_per_second: float = 1.0
    commoncrawl_per_second: float = 1.0
    enable_delicious: bool = True

    # Requests a day per other service (DAILY_LANE_NAMES); YAML only, merged
    # over DEFAULT_DAILY_LANE_REQUESTS.
    daily_lane_requests: dict[str, int] = field(
        default_factory=lambda: dict(DEFAULT_DAILY_LANE_REQUESTS)
    )
    # The model driving the requests, when an AI agent does ("" when none);
    # it is added to the User-Agent.
    agent_model: str = ""

    # Model profiles (pastsearch/ai): the folder of profile YAML files (None
    # means the examples packaged with pastsearch) and the profile used when a
    # caller names none (None: the only profile, when there is exactly one).
    profiles_dir: Path | None = None
    default_profile_id: str | None = None
    # The claim verifier: a score from the supported threshold up counts as
    # supported, from the partial threshold up as partly supported.
    verify_supported_threshold: float = 0.5
    verify_partial_threshold: float = 0.25

    # Evidence rows written by the source ingests (data_root / "evidence").
    evidence_root: Path = None  # type: ignore[assignment]
    # The open export: an ai-agents signal file older than this many days is
    # read again; a network re-check older than this many hours is repeated,
    # with at most this many live requests per host; texts within this many
    # simhash bits are near-duplicates (at most MAX_SIMHASH_DISTANCE).
    ai_agents_max_age_days: int = 180
    recheck_max_age_hours: int = 24
    recheck_live_per_host: int = 3
    simhash_max_distance: int = 3

    def __post_init__(self) -> None:
        self.archive_root = _as_path(self.archive_root)
        self.models_root = _as_path(self.models_root)
        self.data_root = _as_path(self.data_root, self.archive_root / "pastsearch")
        self.warc_root = _as_path(self.warc_root, self.archive_root / "warc")
        self.delicious_root = _as_path(
            self.delicious_root, self.archive_root / "corpus" / "delicious"
        )
        self.wishlist_path = _as_path(self.wishlist_path, self.data_root / "wishlist.yaml")
        self.contact = (self.contact or "").strip()
        self.deny_hosts = list(self.deny_hosts)
        self.allow_hosts = list(self.allow_hosts)
        self.shallow_patterns = list(self.shallow_patterns)
        self.searxng_url = _clean_url(self.searxng_url)
        self.pywb_url = _clean_url(self.pywb_url)
        self.pywb_collection = (self.pywb_collection or "").strip().strip("/")
        self.ledger_path = _as_path(self.ledger_path, self.data_root / "ledger.db")
        self.keys_db_path = _as_path(self.keys_db_path, self.data_root / "keys.db")
        self.sources_path = None if self.sources_path is None else _as_path(self.sources_path)
        self.evidence_root = _as_path(self.evidence_root, self.data_root / "evidence")
        self.profiles_dir = None if self.profiles_dir is None else _as_path(self.profiles_dir)
        if isinstance(self.default_profile_id, str):
            self.default_profile_id = self.default_profile_id.strip() or None
        self.external_warc_roots = _as_path_list(self.external_warc_roots, "external_warc_roots")
        if isinstance(self.mode, str):
            self.mode = self.mode.strip().lower()
        if isinstance(self.bind_host, str):
            self.bind_host = self.bind_host.strip()
        if isinstance(self.agent_model, str):
            self.agent_model = self.agent_model.strip()
        self.plans = _check_plans(self.plans)
        self.daily_lane_requests = _check_daily_lane_requests(self.daily_lane_requests)
        self._validate()

    # ------------------------------------------------------------------ derived

    @property
    def user_agent(self) -> str:
        """The User-Agent sent with every remote request.

        ``pastsearch/<version> (+<contact>)``, or, when ``agent_model`` is set,
        ``pastsearch/<version> (+<contact>; agent model <agent_model>)``.
        """
        contact = self.contact or CONTACT_PLACEHOLDER
        if self.agent_model:
            return f"pastsearch/{__version__} (+{contact}; agent model {self.agent_model})"
        return f"pastsearch/{__version__} (+{contact})"

    @property
    def db_path(self) -> Path:
        """The SQLite store: ``data_root / 'pastsearch.db'``."""
        return self.data_root / "pastsearch.db"

    @property
    def contact_is_placeholder(self) -> bool:
        """True while the User-Agent carries no real way to reach the operator.

        Blank, the default placeholder, and any address or URL on a reserved
        test name (``.invalid``, ``.example``, ``example.com/.net/.org``) count.
        """
        contact = self.contact.strip().lower()
        if not contact or contact == CONTACT_PLACEHOLDER:
            return True
        domain = contact.rsplit("@", 1)[1] if "@" in contact else host_of(contact)
        domain = domain.strip().rstrip(".")
        if not domain or domain in ("invalid", "example", "localhost"):
            return True
        if domain.endswith((".invalid", ".example", ".localhost")):
            return True
        return host_matches(domain, ["example.com", "example.net", "example.org"])

    @property
    def bind_is_loopback(self) -> bool:
        """True when ``bind_host`` reaches this machine only.

        That is any IPv4 address in 127.0.0.0/8, the IPv6 address ``::1``
        (brackets allowed) and the name ``localhost`` (any case, an optional
        trailing dot). Every other name, including ``0.0.0.0``, ``::``, an
        IPv4-mapped IPv6 address and subdomains of ``localhost``, is not, so a
        doubtful value never counts as loopback.
        """
        host = self.bind_host.strip()
        if host.startswith("[") and host.endswith("]"):  # brackets belong to IPv6 only
            try:
                return ipaddress.IPv6Address(host[1:-1]) == _IPV6_LOOPBACK
            except ValueError:
                return False
        if host.lower().removesuffix(".") == "localhost":
            return True
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return False
        if isinstance(address, ipaddress.IPv4Address):
            return address in _IPV4_LOOPBACK
        return address == _IPV6_LOOPBACK

    @property
    def sources_file(self) -> Path:
        """The source registry in use: ``sources_path``, else the packaged one."""
        return self.sources_path if self.sources_path is not None else PACKAGED_SOURCES_PATH

    def is_shallow(self, url: str) -> bool:
        """True when ``url`` is a forum-thread page by ``shallow_patterns`` (no expansion past it)."""
        host = host_of(url)
        try:
            has_authority = bool(_SCHEME_RE.match(url)) or url.startswith("//")
            parts = urlsplit(url if has_authority else "//" + url)
            tail = parts.path + ("?" + parts.query if parts.query else "")
        except ValueError:
            tail = ""
        for pattern in self.shallow_patterns:
            regex = re.compile(pattern, re.IGNORECASE)
            if (host and regex.search(host)) or (tail and regex.search(tail)):
                return True
        return False

    # --------------------------------------------------------------- validation

    def _validate(self) -> None:
        problems: list[str] = []
        positive = (
            "cdx_per_minute",
            "tool_fetch_per_second",
            "worker_fetch_per_second",
            "timeout_seconds",
            "offline_probe_seconds",
            "max_body_bytes",
            "offline_after_failures",
        )
        for name in positive:
            if not getattr(self, name) > 0:
                problems.append(f"{name} must be greater than 0")
        not_negative = (
            "per_answer_cap",
            "daily_cdx_rows",
            "daily_fetches",
            "cdx_cache_ttl_days",
            "availability_cache_ttl_days",
            "check_dead_limit",
            "depth_limit",
            "per_host_daily_cap",
        )
        for name in not_negative:
            if getattr(self, name) < 0:
                problems.append(f"{name} must not be negative")
        ceilings = (
            ("cdx_per_minute", MAX_CDX_PER_MINUTE),
            ("tool_fetch_per_second", MAX_TOOL_FETCH_PER_SECOND),
            ("worker_fetch_per_second", MAX_WORKER_FETCH_PER_SECOND),
            ("per_answer_cap", MAX_PER_ANSWER_CAP),
        )
        for name, ceiling in ceilings:
            if getattr(self, name) > ceiling:
                problems.append(
                    f"{name} must not exceed {ceiling:g}, the Internet Archive's limit (brief §5)"
                )
        if self.worker_fetch_per_second > self.tool_fetch_per_second:
            problems.append("worker_fetch_per_second must not exceed tool_fetch_per_second")
        if not 0.0 <= self.useful_threshold <= 1.0:
            problems.append("useful_threshold must be between 0 and 1")
        if not self.pywb_collection:
            problems.append("pywb_collection must not be empty")
        for name in ("deny_hosts", "allow_hosts", "shallow_patterns"):
            if not all(isinstance(item, str) for item in getattr(self, name)):
                problems.append(f"{name} must be a list of strings")
        for pattern in self.shallow_patterns:
            try:
                re.compile(pattern)
            except (re.error, TypeError) as exc:
                problems.append(f"shallow_patterns: {pattern!r} is not a valid regex ({exc})")
        problems.extend(self._new_problems())
        if problems:
            raise ValueError("invalid configuration: " + "; ".join(problems))

    def _new_problems(self) -> list[str]:
        """Problems with the deployment, budget, quote and lane settings (type-checked)."""
        problems: list[str] = []
        if self.mode not in MODES:
            problems.append(f"mode must be one of {', '.join(MODES)}, got {self.mode!r}")
        if not isinstance(self.bind_host, str) or not self.bind_host:
            problems.append("bind_host must be a non-empty host name or address")
        whole_numbers = (
            # (name, lowest allowed, highest allowed or None, why the ceiling)
            ("bind_port", 1, 65535, ""),
            (
                "daily_wayback_requests",
                0,
                MAX_DAILY_WAYBACK_REQUESTS,
                ", the Internet Archive's limit (brief §5)",
            ),
            ("asks_retention_days", 0, None, ""),
            ("recheck_days", 1, MAX_RECHECK_DAYS, ""),
            ("quote_max_words", 1, MAX_QUOTE_WORDS, _QUOTE_WHY),
            ("quotes_per_result", 1, MAX_QUOTES_PER_RESULT, _QUOTE_WHY),
            ("quotes_per_voice", 1, MAX_QUOTES_PER_VOICE, _QUOTE_WHY),
            ("ai_agents_max_age_days", 1, None, ""),
            ("recheck_max_age_hours", 1, None, ""),
            ("recheck_live_per_host", 0, None, ""),
            (
                "simhash_max_distance",
                0,
                MAX_SIMHASH_DISTANCE,
                ", the most the near-duplicate index can guarantee",
            ),
        )
        for name, low, high, why in whole_numbers:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                problems.append(f"{name} must be a whole number, got {value!r}")
            elif value < low:
                problems.append(f"{name} must be at least {low}")
            elif high is not None and value > high:
                problems.append(f"{name} must not exceed {high}{why}")
        fractions = (
            # (name, exclusive lower bound, inclusive upper bound)
            ("quote_max_fraction", 0.0, MAX_QUOTE_FRACTION),
            ("arquivo_per_second", 0.0, MAX_LANE_PER_SECOND),
            ("hn_per_second", 0.0, MAX_LANE_PER_SECOND),
            ("commoncrawl_per_second", 0.0, MAX_LANE_PER_SECOND),
        )
        for name, above, at_most in fractions:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int | float):
                problems.append(f"{name} must be a number, got {value!r}")
            elif not above < value <= at_most:  # NaN fails this too
                problems.append(f"{name} must be above {above:g} and at most {at_most:g}")
        for name in ("require_token", "worker_enabled", "enable_delicious"):
            if not isinstance(getattr(self, name), bool):
                problems.append(f"{name} must be true or false")
        problems.extend(_agent_model_problems(self.agent_model))
        problems.extend(self._profile_problems())
        return problems

    def _profile_problems(self) -> list[str]:
        """Problems with the model-profile and verifier settings."""
        problems: list[str] = []
        if self.default_profile_id is not None and not isinstance(self.default_profile_id, str):
            problems.append("default_profile_id must be text")
        thresholds: list[float] = []
        for name in ("verify_partial_threshold", "verify_supported_threshold"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int | float):
                problems.append(f"{name} must be a number, got {value!r}")
            elif not 0.0 <= value <= 1.0:  # NaN fails this too
                problems.append(f"{name} must be between 0 and 1")
            else:
                thresholds.append(float(value))
        if len(thresholds) == 2 and thresholds[0] > thresholds[1]:
            problems.append("verify_partial_threshold must not exceed verify_supported_threshold")
        return problems


def _agent_model_problems(value: object) -> list[str]:
    """Why ``value`` cannot be ``agent_model`` (empty when it can).

    It must be text of at most ``MAX_AGENT_MODEL_CHARS`` printable ASCII
    characters without ``(``, ``)`` or ``;``. The value itself is never
    echoed: it ends up in a header, and a refused one may hold anything.
    """
    if not isinstance(value, str):
        return [f"agent_model must be text, got a {type(value).__name__}"]
    if len(value) > MAX_AGENT_MODEL_CHARS:
        return [f"agent_model must be at most {MAX_AGENT_MODEL_CHARS} characters"]
    if any(not " " <= char <= "~" or char in _AGENT_MODEL_FORBIDDEN for char in value):
        return ["agent_model must be printable ASCII without '(', ')' or ';'"]
    return []


_QUOTE_WHY = ", the shared-mode quoting limit (DESIGN invariant 6)"
_IPV4_LOOPBACK = ipaddress.IPv4Network("127.0.0.0/8")
_IPV6_LOOPBACK = ipaddress.IPv6Address("::1")


def _copy_plans(plans: Mapping[str, Mapping[str, int]]) -> dict[str, dict[str, int]]:
    """Plain, unshared dict copies of a plans mapping (no validation)."""
    return {name: dict(limits) for name, limits in plans.items()}


def _check_plans(value: object) -> dict[str, dict[str, int]]:
    """``value`` as validated plans: a fresh dict of name -> {per_minute, per_day}.

    Raises ValueError unless every name is non-empty text, every plan is a
    mapping with exactly the keys in PLAN_LIMIT_KEYS holding whole numbers
    of at least 0, and every name in REQUIRED_PLANS is present.
    """
    prefix = "invalid configuration: plans"
    if not isinstance(value, Mapping):
        raise ValueError(f"{prefix} must be a mapping of plan name to limits, got {value!r}")
    plans: dict[str, dict[str, int]] = {}
    for name, limits in value.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{prefix}: a plan name must be non-empty text, got {name!r}")
        if not isinstance(limits, Mapping):
            raise ValueError(f"{prefix}: {name} must be a mapping of limits, got {limits!r}")
        if set(limits) != set(PLAN_LIMIT_KEYS):
            got = ", ".join(sorted(str(key) for key in limits)) or "none"
            raise ValueError(
                f"{prefix}: {name} must have exactly the keys {', '.join(PLAN_LIMIT_KEYS)}, "
                f"got {got}"
            )
        checked: dict[str, int] = {}
        for key in PLAN_LIMIT_KEYS:
            number = limits[key]
            if isinstance(number, bool) or not isinstance(number, int) or number < 0:
                raise ValueError(
                    f"{prefix}: {name}.{key} must be a whole number of at least 0 "
                    f"(0 means unlimited), got {number!r}"
                )
            checked[key] = number
        plans[name] = checked
    missing = [name for name in REQUIRED_PLANS if name not in plans]
    if missing:
        raise ValueError(f"{prefix}: the plan(s) {', '.join(missing)} must be present")
    return plans


def _check_daily_lane_requests(value: object) -> dict[str, int]:
    """``value`` merged over ``DEFAULT_DAILY_LANE_REQUESTS``, as a fresh dict.

    Raises ValueError unless ``value`` is a mapping whose every key is one of
    ``DAILY_LANE_NAMES`` and whose every value is a whole number (not a bool)
    from 0 to ``MAX_DAILY_LANE_REQUESTS``. A key left out keeps its default.
    """
    prefix = "invalid configuration: daily_lane_requests"
    if not isinstance(value, Mapping):
        raise ValueError(
            f"{prefix} must be a mapping of lane name to requests a day, "
            f"got a {type(value).__name__}"
        )
    unknown = sorted(str(key) for key in value if key not in DAILY_LANE_NAMES)
    if unknown:
        raise ValueError(
            f"{prefix}: unknown lane(s) {', '.join(unknown)}; "
            f"known lanes are: {', '.join(DAILY_LANE_NAMES)}"
        )
    merged = dict(DEFAULT_DAILY_LANE_REQUESTS)
    for name, number in value.items():
        if (
            isinstance(number, bool)
            or not isinstance(number, int)
            or not 0 <= number <= MAX_DAILY_LANE_REQUESTS
        ):
            raise ValueError(
                f"{prefix}: {name} must be a whole number from 0 to "
                f"{MAX_DAILY_LANE_REQUESTS} (0 means no requests that day), got {number!r}"
            )
        merged[name] = number
    return merged


def _as_path_list(value: object, name: str) -> list[Path]:
    """``value`` (a list or tuple of paths or path text) as a fresh list of Paths."""
    if not isinstance(value, list | tuple):
        raise ValueError(f"invalid configuration: {name} must be a list of paths, got {value!r}")
    out: list[Path] = []
    for item in value:
        if isinstance(item, str) and not item.strip():
            raise ValueError(f"invalid configuration: {name} must not contain a blank path")
        if not isinstance(item, str | os.PathLike):
            raise ValueError(f"invalid configuration: {name}: not a path: {item!r}")
        out.append(Path(item.strip() if isinstance(item, str) else item).expanduser())
    return out


def _as_path(value: object, default: Path | None = None) -> Path:
    if value is None:
        if default is None:
            raise ValueError("a path is required")
        return default
    if isinstance(value, str | os.PathLike):
        return Path(value).expanduser()
    raise ValueError(f"not a path: {value!r}")


def _clean_url(value: str | None) -> str | None:
    if value is None:
        return None
    value = str(value).strip().rstrip("/")
    return value or None


# ------------------------------------------------------------------- loading


def _field_kinds() -> dict[str, str]:
    hints = typing.get_type_hints(Config)
    kinds: dict[str, str] = {}
    for item in fields(Config):
        hint = hints[item.name]
        if ENV_PREFIX + item.name.upper() in _SECRET_ENVS:  # pragma: no cover  (a guard)
            raise TypeError(f"Config.{item.name}: a secret must never be a Config field")
        if item.name in _DERIVED_PATHS or hint == (Path | None):
            kind = "optpath"
        elif hint is bool:
            kind = "bool"
        elif hint is int:
            kind = "int"
        elif hint is float:
            kind = "float"
        elif hint is str:
            kind = "str"
        elif hint is Path:
            kind = "path"
        elif hint == list[str]:
            kind = "list"
        elif hint == (str | None):
            kind = "optstr"
        elif hint == list[Path]:
            kind = "pathlist"
        elif hint == dict[str, dict[str, int]]:
            kind = "plans"
        elif hint == dict[str, int]:
            kind = "counts"
        else:  # a new field with a new type must teach _coerce about it
            raise TypeError(f"Config.{item.name}: no coercion for type {hint!r}")
        kinds[item.name] = kind
    return kinds


_KINDS = _field_kinds()
_TRUE = frozenset({"1", "true", "yes", "on", "y", "t"})
_FALSE = frozenset({"0", "false", "no", "off", "n", "f"})


def _coerce(kind: str, value: Any, origin: str) -> Any:
    """``value`` (from YAML, or env text) as the field's type; ValueError naming ``origin``."""
    if value is None or (isinstance(value, str) and not value.strip()):
        if kind in ("optstr", "optpath"):
            return None
        if kind in ("list", "pathlist"):
            return []
        if kind == "str" and isinstance(value, str):
            return ""
        raise ValueError(f"{origin}: a value is required")

    if kind == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            word = value.strip().lower()
            if word in _TRUE:
                return True
            if word in _FALSE:
                return False
        raise ValueError(
            f"{origin}: expected a boolean (true/false, yes/no, on/off, 1/0), got {value!r}"
        )

    if kind == "int":
        if isinstance(value, bool):
            raise ValueError(f"{origin}: expected a whole number, got {value!r}")
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str):
            try:
                return int(value.strip())
            except ValueError:
                pass
        raise ValueError(f"{origin}: expected a whole number, got {value!r}")

    if kind == "float":
        number: float | None = None
        if isinstance(value, int | float) and not isinstance(value, bool):
            number = float(value)
        elif isinstance(value, str):
            try:
                number = float(value.strip())
            except ValueError:
                number = None
        if number is None or not math.isfinite(number):
            raise ValueError(f"{origin}: expected a number, got {value!r}")
        return number

    if kind in ("str", "optstr"):
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, int | float) and not isinstance(value, bool):
            return str(value)
        raise ValueError(f"{origin}: expected text, got {value!r}")

    if kind in ("path", "optpath"):
        if isinstance(value, str | os.PathLike):
            return Path(value).expanduser()
        raise ValueError(f"{origin}: expected a path, got {value!r}")

    if kind == "list":
        items: list[Any]
        if isinstance(value, str):
            items = value.split(",")
        elif isinstance(value, list | tuple):
            items = list(value)
        else:
            raise ValueError(f"{origin}: expected a list or comma-separated text, got {value!r}")
        out: list[str] = []
        for item in items:
            if isinstance(item, bool) or not isinstance(item, str | int | float):
                raise ValueError(f"{origin}: list items must be text, got {item!r}")
            text = str(item).strip()
            if text:
                out.append(text)
        return out

    if kind == "pathlist":
        parts: list[Any]
        if isinstance(value, str):
            parts = value.split(os.pathsep)
        elif isinstance(value, list | tuple):
            parts = list(value)
        else:
            raise ValueError(
                f"{origin}: expected a list of paths, or paths separated by {os.pathsep!r}, "
                f"got {value!r}"
            )
        paths: list[Path] = []
        for part in parts:
            if not isinstance(part, str | os.PathLike):
                raise ValueError(f"{origin}: expected a path, got {part!r}")
            if isinstance(part, str) and not part.strip():
                continue
            paths.append(Path(part.strip() if isinstance(part, str) else part).expanduser())
        return paths

    if kind == "plans":
        if isinstance(value, Mapping):
            return value  # Config checks names, keys and numbers
        raise ValueError(f"{origin}: expected a mapping of plan name to limits, got {value!r}")

    if kind == "counts":
        if isinstance(value, Mapping):
            return dict(value)  # Config checks the names and numbers and merges the defaults
        raise ValueError(f"{origin}: expected a mapping of name to a whole number, got {value!r}")

    raise TypeError(f"{origin}: unknown kind {kind!r}")  # pragma: no cover


def _read_yaml(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")  # a missing file is an error: it was asked for
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        # Only where, never PyYAML's own text: it quotes the offending line, which
        # may hold a secret pasted there by mistake. Not chained, for the same reason.
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        raise ValueError(f"{path}: not valid YAML{where}") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping of setting names to values")
    secrets = sorted(
        str(key)
        for key in data
        if isinstance(key, str) and ENV_PREFIX + key.upper() in _SECRET_ENVS
    )
    if secrets:  # name the key and where it belongs; never echo the value
        raise ValueError(
            f"{path}: {', '.join(secrets)} is a secret and is never read from a file; "
            f"set it in the environment ({', '.join(sorted(_SECRET_ENVS))}) instead"
        )
    unknown = sorted(str(key) for key in data if key not in _KINDS)
    if unknown:
        raise ValueError(
            f"{path}: unknown configuration key(s): {', '.join(unknown)}; "
            f"known keys are: {', '.join(_KINDS)}"
        )
    return {key: _coerce(_KINDS[key], value, f"{path}: {key}") for key, value in data.items()}


def load_config(
    path: str | os.PathLike[str] | None = None, env: Mapping[str, str] | None = None
) -> Config:
    """The configuration: defaults, then a YAML file, then ``PASTSEARCH_*`` variables.

    ``env`` defaults to ``os.environ``; pass a mapping (even an empty one) to
    keep the process environment out, as the tests do. The YAML file is
    ``path`` when given, else the one ``PASTSEARCH_CONFIG`` names in ``env``.
    Raises ``ValueError`` for an unknown key or a value of the wrong type, and
    ``FileNotFoundError`` when the named file does not exist.

    The secrets ``PASTSEARCH_TOKEN`` and ``PASTSEARCH_LEDGER_KEY`` are not
    settings: they are ignored here without error, and their values never
    reach the result or an error message. ``PASTSEARCH_PLANS`` and
    ``PASTSEARCH_DAILY_LANE_REQUESTS`` raise ``ValueError``, because those
    mappings are read from the YAML file only.
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    values: dict[str, Any] = {}

    source = path if path is not None else (environ.get(CONFIG_ENV) or "").strip() or None
    if source is not None:
        values.update(_read_yaml(Path(source).expanduser()))

    for name, kind in _KINDS.items():
        key = ENV_PREFIX + name.upper()
        raw = environ.get(key)
        if raw is None or not raw.strip():
            continue
        if name in _YAML_ONLY:
            raise ValueError(f"environment variable {key}: {name} can be set only in the YAML file")
        values[name] = _coerce(kind, raw, f"environment variable {key}")

    return Config(**values)
