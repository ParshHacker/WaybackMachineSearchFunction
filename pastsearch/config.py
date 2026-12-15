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
   ``yes/no``, ``on/off``; lists are comma-separated; paths may start with
   ``~``. An empty variable counts as not set, so a blank entry in a compose
   file can never wipe the deny list; clear a list in the YAML file instead.

The four derived paths (``data_root``, ``warc_root``, ``delicious_root``,
``wishlist_path``) follow ``archive_root`` (and ``wishlist_path`` follows
``data_root``) unless they are set themselves. ``dataclasses.replace`` copies
the derived values as they are; pass them as ``None`` to derive them again.
"""

from __future__ import annotations

import math
import os
import re
import typing
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from pastsearch import __version__
from pastsearch.util import host_matches, host_of

__all__ = [
    "CONFIG_ENV",
    "CONTACT_PLACEHOLDER",
    "DEFAULT_DENY_HOSTS",
    "DEFAULT_SHALLOW_PATTERNS",
    "ENV_PREFIX",
    "MAX_CDX_PER_MINUTE",
    "MAX_PER_ANSWER_CAP",
    "MAX_TOOL_FETCH_PER_SECOND",
    "MAX_WORKER_FETCH_PER_SECOND",
    "Config",
    "load_config",
]

ENV_PREFIX = "PASTSEARCH_"
CONFIG_ENV = "PASTSEARCH_CONFIG"

# The Archive's pace (brief section 5) is a ceiling, not a suggestion: a
# configuration may go slower, never faster. net.py uses the same numbers.
MAX_CDX_PER_MINUTE = 24.0
MAX_TOOL_FETCH_PER_SECOND = 2.0
MAX_WORKER_FETCH_PER_SECOND = 1.0
MAX_PER_ANSWER_CAP = 6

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

_DERIVED_PATHS = ("data_root", "warc_root", "delicious_root", "wishlist_path")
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
        self._validate()

    # ------------------------------------------------------------------ derived

    @property
    def user_agent(self) -> str:
        """``pastsearch/<version> (+<contact>)``, sent with every remote request."""
        return f"pastsearch/{__version__} (+{self.contact or CONTACT_PLACEHOLDER})"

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
        if problems:
            raise ValueError("invalid configuration: " + "; ".join(problems))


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
        if item.name in _DERIVED_PATHS:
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
        if kind == "list":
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

    raise TypeError(f"{origin}: unknown kind {kind!r}")  # pragma: no cover


def _read_yaml(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")  # a missing file is an error: it was asked for
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: not valid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping of setting names to values")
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
        values[name] = _coerce(kind, raw, f"environment variable {key}")

    return Config(**values)
