"""Licence evidence from one page's own HTML and headers, for the open-licence export.

``detect`` reads one stored page (its HTML, URL, capture time and HTTP
headers) and returns its licence Evidence: every signal found, a tier and the
reasons for it. It never touches the network, and it never trusts a single
signal. The evaluation order is the same for every route:

1. Collect evidence items: ``rel="license"`` on ``link``, ``a`` and ``area``
   (an ``about`` attribute narrows the scope), CC REL RDFa
   (cc:attributionName, cc:attributionURL, cc:morePermissions), schema.org
   ``license`` in JSON-LD and microdata, Dublin Core rights, an HTTP ``Link``
   header with rel="license", licence words in the text, restriction words
   (NC, ND, "all rights reserved" in six languages), restricted licence URLs,
   reviewed-domain entries, reviewed federal hosts and third-party notices.
2. Tier C, final, on any region: a restriction phrase or a restricted licence
   URL anywhere ("restricted"), two different licence families among
   page-scoped items ("conflict"), or a licence carried only by image-scoped or
   about-scoped items ("image_only", "about_scoped").
3. The voice rule: the page must speak for itself. A platform host, a
   canonical link or syndication marker pointing to another host, a comment or
   submission section, or a byline that does not match the attribution fails
   it (tier None, "voice_failed"); a byline with nothing to compare it to
   leaves it undetermined (tier None, "voice_undetermined").
4. Tier A routes, in order:
   - detector: a machine half (a ``<link rel="license">`` in the head, the
     page's own JSON-LD CreativeWork ``license``, or a Link header) plus a
     words half (a grant phrase and a licence name in one block of marked main
     content) naming the same licence;
   - domain review: a reviewed_domains.yaml entry covering host, path and
     capture day, plus the page's own item naming the same family;
   - statute: a reviewed federal_hosts.yaml entry (host equality, path prefix)
     and no third-party notice, giving family "pdm".
5. Anything else is tier B, which is never exported.

The Public Domain Mark is a label, not a grant: the detector and domain review
routes never approve it (reason "licence_unlisted"); only the statute route
gives "pdm".

Regions: until extract.boilerplate_regions exists, ``default_regions`` places
elements. It never guesses "main": only ``<main>``, ``<article>``,
role="main" and main-like id or class tokens count, and everything it cannot
place is UNKNOWN_REGION, which no route accepts. Classes on ``<html>`` and
``<body>`` are ignored, so a page-wide class cannot make the whole page main.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import urljoin, urlsplit

import yaml
from lxml import etree
from lxml import html as lxml_html

from pastsearch import surt, util

__all__ = [
    "DETECTOR_VERSION",
    "FAMILIES",
    "GRANT_PHRASES",
    "LICENCE_NAMES",
    "MACHINE_SIGNALS",
    "REASONS",
    "REGIONS",
    "RESTRICTION_PHRASES",
    "ROUTES",
    "SYNDICATION_MARKERS",
    "TIERS",
    "UNKNOWN_REGION",
    "VOICE_STATES",
    "DomainReview",
    "Evidence",
    "EvidenceItem",
    "FederalHost",
    "Rights",
    "default_regions",
    "detect",
    "is_restricted_licence_url",
    "load_rights",
    "normalise_licence_url",
    "spdx_id",
]

DETECTOR_VERSION: str = "pastsearch-licence-detect/1"
FAMILIES: tuple[str, ...] = ("by", "by-sa", "cc0", "pdm")
TIERS: tuple[str, ...] = ("A", "B", "C")
REGIONS: tuple[str, ...] = ("head", "main", "footer", "sidebar", "header")
ROUTES: tuple[str, ...] = ("detector", "domain_review", "statute")
VOICE_STATES: tuple[str, ...] = ("ok", "failed", "undetermined", "not_checked")
UNKNOWN_REGION: str = "unknown"  # what default_regions gives an element it cannot place
MACHINE_SIGNALS: tuple[str, ...] = ("rel_license", "jsonld_license", "http_link_license")
GRANT_PHRASES: tuple[str, ...] = (
    "licensed under",
    "licenced under",
    "released under",
    "available under",
    "published under",
    "dedicated to the public domain",
)
LICENCE_NAMES: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "by-sa": (
            "creative commons attribution-sharealike",
            "creative commons attribution sharealike",
            "creative commons attribution-share alike",
            "cc by-sa",
            "cc-by-sa",
        ),
        "by": ("creative commons attribution", "cc by", "cc-by"),
        "cc0": ("cc0", "creative commons zero"),
        "pdm": ("public domain mark",),
    }
)
REASONS: tuple[str, ...] = (
    "restricted",
    "conflict",
    "image_only",
    "about_scoped",
    "licence_unlisted",
    "voice_failed",
    "voice_undetermined",
    "no_machine_signal",
    "no_words_in_main",
    "words_differ",
    "no_own_signal",
    "third_party_notice",
    "unparseable",
)
# [M] the translations other than English
RESTRICTION_PHRASES: Mapping[str, Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {
        "arr": MappingProxyType(
            {
                "en": ("all rights reserved",),
                "fr": ("tous droits réservés",),
                "de": ("alle rechte vorbehalten",),
                "es": ("todos los derechos reservados",),
                "pt": ("todos os direitos reservados",),
                "it": ("tutti i diritti riservati",),
            }
        ),
        "nc": MappingProxyType(
            {
                "en": ("noncommercial", "non-commercial"),
                "fr": ("pas d'utilisation commerciale",),
                "de": ("nicht kommerziell", "nicht-kommerziell"),
                "es": ("no comercial",),
                "pt": ("não comercial", "nãocomercial"),
                "it": ("non commerciale",),
            }
        ),
        "nd": MappingProxyType(
            {
                "en": ("no derivatives", "noderivatives", "noderivs"),
                "fr": ("pas de modification",),
                "de": ("keine bearbeitung",),
                "es": ("sin obras derivadas", "sin derivadas"),
                "pt": ("sem derivações", "sem derivados"),
                "it": ("non opere derivate",),
            }
        ),
    }
)
# [M] the markers other than English
SYNDICATION_MARKERS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "en": ("originally published at", "via", "source:"),
        "fr": ("publié à l'origine", "via", "source :"),
        "de": ("ursprünglich veröffentlicht", "via", "quelle:"),
        "es": ("publicado originalmente", "vía", "fuente:"),
        "pt": ("publicado originalmente", "via", "fonte:"),
        "it": ("pubblicato originariamente", "via", "fonte:"),
    }
)

_SIGNALS = (
    "rel_license",
    "ccrel_attribution",
    "ccrel_more_permissions",
    "jsonld_license",
    "microdata_license",
    "dc_rights",
    "http_link_license",
    "licence_words",
    "restriction_words",
    "licence_url_restricted",
    "domain_review",
    "federal_statute",
    "third_party_notice",
)
_SCOPES = ("page", "image", "other")
_LOCATIONS = (*REGIONS, UNKNOWN_REGION, "http_header")
# Signals whose value is a licence (a URL, or a family for the words).
_URL_SIGNALS = frozenset(
    {"rel_license", "jsonld_license", "microdata_license", "dc_rights", "http_link_license"}
)
_LICENCE_SIGNALS = _URL_SIGNALS | {"licence_words"}
_FAMILY_SIGNALS = _LICENCE_SIGNALS | {"domain_review"}
_APPROVABLE = frozenset({"by", "by-sa", "cc0"})  # families the detector and review routes approve

_VERSIONS = ("1.0", "2.0", "2.5", "3.0", "4.0")
_PORT_VERSIONS = ("1.0", "2.0", "2.5", "3.0")
_JURISDICTION_RE = re.compile(r"[a-z]{2}(-[a-z]{2})?")
_CC_HOSTS = ("creativecommons.org", "www.creativecommons.org")
_TAIL_RE = re.compile(
    r"legalcode(\.[a-z]{2,3}([-_][a-z0-9]+)*)?|deed\.[a-z]{2,3}([-_][a-z0-9]+)*|rdf"
)
_RESTRICTED_RE = re.compile(
    r"^(?:https?:)?//(?:www\.)?(?:creativecommons\.org/licenses|i\.creativecommons\.org/l"
    r"|licensebuttons\.net/l)/([a-z0-9+_-]+)(?:[/?#]|$)"
)
_RESTRICTED_SCAN_RE = re.compile(
    r"(?:(?:https?:)?//)?(?:www\.)?"
    r"(?:creativecommons\.org/licenses|i\.creativecommons\.org/l|licensebuttons\.net/l)"
    r"/([a-z0-9+_-]+)[^\s\"'<>]*",
    re.IGNORECASE,
)

_BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "li",
        "td",
        "th",
        "dd",
        "blockquote",
        "section",
        "article",
        "main",
        "footer",
        "header",
        "aside",
        "nav",
        "address",
        "body",
    }
)
# Inline elements join their text to the words around them; every other
# element separates words, so "<td>a</td><td>b</td>" never reads "ab".
_INLINE_TAGS = frozenset(
    {
        "a",
        "abbr",
        "acronym",
        "b",
        "bdi",
        "bdo",
        "big",
        "cite",
        "code",
        "data",
        "dfn",
        "em",
        "font",
        "i",
        "kbd",
        "label",
        "mark",
        "nobr",
        "q",
        "s",
        "samp",
        "small",
        "span",
        "strike",
        "strong",
        "sub",
        "sup",
        "time",
        "tt",
        "u",
        "var",
        "wbr",
    }
)
_HIDDEN_TAGS = frozenset({"script", "style", "noscript", "template"})
_FOOTER_WORDS = ("footer", "copyright", "colophon", "legal", "siteinfo")
_SIDEBAR_WORDS = ("sidebar", "nav")
_HEADER_WORDS = ("header", "masthead")
_MAIN_TOKENS = frozenset({"main", "content", "article", "post", "entry", "story"})
_COMMENT_TOKENS = frozenset(
    {"comment", "comments", "commentlist", "disqus", "respond", "guestbook"}
)
_SECTION_TAGS = frozenset({"div", "section", "ol", "ul", "aside", "article", "form", "dl", "table"})
_BYLINE_TOKENS = frozenset({"byline", "author"})
_NO_BYLINE_TAGS = frozenset({"html", "head", "body", *_HIDDEN_TAGS})
_BYLINE_MAX_CHARS = 200  # a longer "author" element is a biography box, not a byline
_OWN_TYPES = frozenset({"creativework", "webpage", "article", "blogposting", "newsarticle"})
_MEDIA_TYPES = frozenset(
    {"imageobject", "videoobject", "audioobject", "mediaobject", "photograph", "3dmodel"}
)
_MEDIA_KEYS = frozenset({"image", "associatedmedia", "thumbnail", "logo", "video", "audio"})
_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp", ".tif", ".tiff")
_DC_META_NAMES = frozenset(
    {"dc.rights", "dcterms.rights", "dc.rights.license", "dcterms.license", "dc.license"}
)
_DC_LINK_RELS = frozenset({"dc.rights", "dcterms.rights", "dcterms.license", "dc.license"})
_RIGHTS_META_RE = re.compile(r"rights|copyright|licen[cs]e")
_SYNDICATION_NAMES = frozenset({"original-source", "syndication-source"})
_SITE_NAME_KEYS = frozenset({"og:site_name", "application-name"})
_DOMAIN_KEYS = frozenset(
    {"host", "path_prefix", "licence_url", "valid_from", "valid_to", "reviewed_on"}
)
_FEDERAL_KEYS = frozenset({"host", "path_prefix", "criteria"})
_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")
_DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TS14_RE = re.compile(r"[0-9]{14}")
_SPLIT_TOKENS_RE = re.compile(r"[\W_]+")
_LINK_HEADER_RE = re.compile(r"<([^>]*)>([^<]*)")
_LINK_PARAM_RE = re.compile(r"([A-Za-z*][\w*.-]*)\s*=\s*(\"[^\"]*\"|[^;,\s]*)")
_VERSION_RE = re.compile(r"(?<![0-9.])(1\.0|2\.0|2\.5|3\.0|4\.0)(?![0-9])")
_VERSION_WINDOW = 20
_BY_RESTRICTED_RE = re.compile(r"[-\s]?(non-?commercial|nc|no-?deriv\w*|nd)(?![a-z])")
_BY_SHAREALIKE_RE = re.compile(r"[-\s]?(share|sa(?![a-z]))")


def _fold(text: str) -> str:
    """NFKC, case-folded, with curly apostrophes made straight."""
    text = unicodedata.normalize("NFKC", text).casefold()
    return text.replace("’", "'").replace("‘", "'")


def _phrase_regex(phrases: Sequence[str]) -> re.Pattern[str]:
    parts = []
    for phrase in sorted({_fold(phrase) for phrase in phrases}, key=lambda p: (-len(p), p)):
        tail = r"(?!\w)" if phrase[-1].isalnum() else ""
        parts.append(re.escape(phrase) + tail)
    return re.compile(r"(?<!\w)(?:" + "|".join(parts) + ")")


_GRANT_RE = _phrase_regex(GRANT_PHRASES)
_RESTRICTION_RES = {
    kind: _phrase_regex([phrase for phrases in languages.values() for phrase in phrases])
    for kind, languages in RESTRICTION_PHRASES.items()
}
_SYNDICATION_RE = _phrase_regex(
    [marker for markers in SYNDICATION_MARKERS.values() for marker in markers]
)
_NOTICE_RE = re.compile(r"©|(?<!\w)copyright(?!\w)")
_NAME_FAMILY = {_fold(name): family for family, names in LICENCE_NAMES.items() for name in names}
_NAME_RE = re.compile(
    r"(?<!\w)("
    + "|".join(re.escape(name) for name in sorted(_NAME_FAMILY, key=lambda n: (-len(n), n)))
    + r")(?!\w)"
)


# --------------------------------------------------------------------------
# Data classes.


@dataclass(frozen=True)
class EvidenceItem:
    """One licence signal found on a page.

    ``signal`` is one of rel_license, ccrel_attribution,
    ccrel_more_permissions, jsonld_license, microdata_license, dc_rights,
    http_link_license, licence_words, restriction_words,
    licence_url_restricted, domain_review, federal_statute or
    third_party_notice. ``value`` is what it says (a canonical licence URL
    when one is recognised, a family and version for words). ``location`` is
    one of REGIONS, UNKNOWN_REGION or "http_header". ``scope`` is "page",
    "image" or "other". Bad values raise ValueError.
    """

    signal: str
    value: str
    location: str
    scope: str

    def __post_init__(self) -> None:
        if self.signal not in _SIGNALS:
            raise ValueError(f"signal must be one of {_SIGNALS}")
        if not isinstance(self.value, str):
            raise ValueError("value must be a string")
        if self.location not in _LOCATIONS:
            raise ValueError(f"location must be one of {_LOCATIONS}")
        if self.scope not in _SCOPES:
            raise ValueError(f"scope must be one of {_SCOPES}")


@dataclass(frozen=True)
class Evidence:
    """The licence evidence of one page and the tier it earns.

    ``tier`` is one of TIERS, or None when the voice rule excluded the page.
    ``family``, ``spdx``, ``licence_url`` and ``route`` are set for tier A
    only. ``conflicts`` lists the families that conflict (tier C). ``voice``
    is one of VOICE_STATES. ``reasons`` holds codes from REASONS, in the order
    found, saying why the tier is not A (empty for tier A). ``creator`` comes
    from cc:attributionName, the page's own JSON-LD author or meta author.
    Bad values raise ValueError.
    """

    items: tuple[EvidenceItem, ...]
    tier: str | None
    family: str | None
    spdx: str | None
    licence_url: str | None
    route: str | None
    conflicts: tuple[str, ...]
    voice: str
    creator: str | None
    reasons: tuple[str, ...]
    detector_version: str

    def __post_init__(self) -> None:
        if not all(isinstance(item, EvidenceItem) for item in self.items):
            raise ValueError("items must be EvidenceItem objects")
        if self.tier is not None and self.tier not in TIERS:
            raise ValueError(f"tier must be one of {TIERS} or None")
        if self.family is not None and self.family not in FAMILIES:
            raise ValueError(f"family must be one of {FAMILIES} or None")
        if self.route is not None and self.route not in ROUTES:
            raise ValueError(f"route must be one of {ROUTES} or None")
        if self.voice not in VOICE_STATES:
            raise ValueError(f"voice must be one of {VOICE_STATES}")
        if not all(reason in REASONS for reason in self.reasons):
            raise ValueError("reasons must be codes from REASONS")
        if self.tier == "A" and (self.family is None or self.route is None or self.reasons):
            raise ValueError("tier A needs a family and a route, and has no reasons")
        object.__setattr__(self, "items", tuple(self.items))
        object.__setattr__(self, "conflicts", tuple(self.conflicts))
        object.__setattr__(self, "reasons", tuple(self.reasons))


def _require_host(value: object, what: str = "host") -> str:
    if not isinstance(value, str):
        raise ValueError(f"{what} must be a string")
    host = value.strip().lower().rstrip(".")
    if not _HOST_RE.fullmatch(host):
        raise ValueError(f"{what} must be a bare host name such as www.example.com")
    return host


def _require_prefix(value: object, what: str = "path_prefix") -> str:
    if not isinstance(value, str) or not value.startswith("/"):
        raise ValueError(f"{what} must be a string starting with '/'")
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


@dataclass(frozen=True)
class DomainReview:
    """A reviewed_domains.yaml entry: a host and path prefix reviewed as one licence.

    It covers a capture when the host is equal, the URL path starts with
    ``path_prefix`` at a "/" boundary, and the capture day lies from
    ``valid_from`` to ``valid_to`` inclusive (None: open). ``licence_url``
    must be one normalise_licence_url accepts and is kept in canonical form.
    Bad values raise ValueError.
    """

    host: str
    path_prefix: str
    licence_url: str
    valid_from: str
    valid_to: str | None
    reviewed_on: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "host", _require_host(self.host))
        _require_prefix(self.path_prefix)
        if not isinstance(self.licence_url, str):
            raise ValueError("licence_url must be a string")
        found = normalise_licence_url(self.licence_url)
        if found is None:
            raise ValueError("licence_url is not a licence the export accepts")
        object.__setattr__(self, "licence_url", found[1])
        valid_from = _require_day(self.valid_from, "valid_from")
        valid_to = None if self.valid_to is None else _require_day(self.valid_to, "valid_to")
        if valid_to is not None and valid_to < valid_from:
            raise ValueError("valid_to lies before valid_from")
        object.__setattr__(self, "valid_from", valid_from)
        object.__setattr__(self, "valid_to", valid_to)
        object.__setattr__(self, "reviewed_on", _require_day(self.reviewed_on, "reviewed_on"))


@dataclass(frozen=True)
class FederalHost:
    """A federal_hosts.yaml entry: a host and path prefix reviewed against recorded criteria.

    The host is matched by equality only; there is no suffix rule. Bad values,
    or an empty criteria list, raise ValueError.
    """

    host: str
    path_prefix: str
    criteria: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "host", _require_host(self.host))
        _require_prefix(self.path_prefix)
        if isinstance(self.criteria, str):
            raise ValueError("criteria must be a list of strings")
        criteria = tuple(self.criteria)
        if not criteria or not all(isinstance(item, str) and item.strip() for item in criteria):
            raise ValueError("criteria must be a non-empty list of non-empty strings")
        object.__setattr__(self, "criteria", criteria)


@dataclass(frozen=True)
class Rights:
    """The reviewed rights files: domain reviews, federal hosts and platform hosts."""

    domains: tuple[DomainReview, ...] = ()
    federal_hosts: tuple[FederalHost, ...] = ()
    platform_hosts: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        domains = tuple(self.domains)
        federal = tuple(self.federal_hosts)
        if not all(isinstance(item, DomainReview) for item in domains):
            raise ValueError("domains must be DomainReview objects")
        if not all(isinstance(item, FederalHost) for item in federal):
            raise ValueError("federal_hosts must be FederalHost objects")
        if isinstance(self.platform_hosts, str):
            raise ValueError("platform_hosts must be a set of host names")
        platforms = frozenset(_require_host(host) for host in self.platform_hosts)
        object.__setattr__(self, "domains", domains)
        object.__setattr__(self, "federal_hosts", federal)
        object.__setattr__(self, "platform_hosts", platforms)


# --------------------------------------------------------------------------
# Rights files.


def _refuse_remote(path: str | os.PathLike[str]) -> Path:
    text = os.fspath(path)
    if not isinstance(text, str):
        raise ValueError("path must be a text path")
    if "://" in text:
        raise ValueError(f"remote inputs are refused: {text[:80]}")
    return Path(text)


def _load_yaml_list(file: Path, list_key: str) -> list[Any]:
    try:
        data = yaml.safe_load(file.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        raise ValueError(f"{file.name} is not YAML") from None
    if not isinstance(data, dict) or set(data) != {"schema_version", list_key}:
        raise ValueError(f"{file.name} must hold exactly 'schema_version' and {list_key!r}")
    version = data["schema_version"]
    if isinstance(version, bool) or version != 1:
        raise ValueError(f"{file.name} schema_version must be 1")
    items = data[list_key]
    if not isinstance(items, list):
        raise ValueError(f"{file.name} {list_key} must be a list")
    return items


def _entry_keys(file: Path, number: int, item: object, allowed: frozenset[str]) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError(f"{file.name} entry {number} must be a mapping")
    unknown = sorted(str(key) for key in item if key not in allowed)
    if unknown:
        raise ValueError(f"{file.name} entry {number} has unknown keys {unknown}")
    return item


def load_rights(directory: str | os.PathLike[str]) -> Rights:
    """Read the reviewed rights files of one folder into a Rights value.

    Each file is optional: reviewed_domains.yaml (``{"schema_version": 1,
    "domains": [{"host", "path_prefix" (default "/"), "licence_url",
    "valid_from", "valid_to" (day or null), "reviewed_on"}]}``),
    federal_hosts.yaml (``{"schema_version": 1, "hosts": [{"host",
    "path_prefix", "criteria": [str]}]}``) and platform_hosts.yaml
    (``{"schema_version": 1, "hosts": [str]}``). Unknown keys, missing keys, a
    licence_url normalise_licence_url does not accept, or any other bad value
    raise ValueError. A remote path raises ValueError before anything is
    opened; a folder that does not exist raises FileNotFoundError.
    """
    folder = _refuse_remote(directory)
    if not folder.is_dir():
        raise FileNotFoundError(f"rights folder not found: {folder.name}")
    domains: list[DomainReview] = []
    file = folder / "reviewed_domains.yaml"
    if file.is_file():
        for number, raw in enumerate(_load_yaml_list(file, "domains"), start=1):
            item = _entry_keys(file, number, raw, _DOMAIN_KEYS)
            missing = sorted(_DOMAIN_KEYS - {"path_prefix"} - set(item))
            if missing:
                raise ValueError(f"{file.name} entry {number} lacks {missing}")
            domains.append(
                DomainReview(
                    host=item["host"],
                    path_prefix=item.get("path_prefix", "/"),
                    licence_url=item["licence_url"],
                    valid_from=item["valid_from"],
                    valid_to=item["valid_to"],
                    reviewed_on=item["reviewed_on"],
                )
            )
    federal: list[FederalHost] = []
    file = folder / "federal_hosts.yaml"
    if file.is_file():
        for number, raw in enumerate(_load_yaml_list(file, "hosts"), start=1):
            item = _entry_keys(file, number, raw, _FEDERAL_KEYS)
            missing = sorted(_FEDERAL_KEYS - set(item))
            if missing:
                raise ValueError(f"{file.name} entry {number} lacks {missing}")
            if not isinstance(item["criteria"], list):
                raise ValueError(f"{file.name} entry {number} criteria must be a list")
            federal.append(
                FederalHost(
                    host=item["host"],
                    path_prefix=item["path_prefix"],
                    criteria=tuple(item["criteria"]),
                )
            )
    platforms: list[str] = []
    file = folder / "platform_hosts.yaml"
    if file.is_file():
        for number, raw in enumerate(_load_yaml_list(file, "hosts"), start=1):
            platforms.append(_require_host(raw, f"{file.name} host {number}"))
    return Rights(
        domains=tuple(domains), federal_hosts=tuple(federal), platform_hosts=frozenset(platforms)
    )


# --------------------------------------------------------------------------
# Licence URLs.


def _parse_cc(url: str) -> tuple[str, str, str] | None:
    """(family, canonical URL, version) of a listed Creative Commons URL, else None."""
    text = url.strip().lower()
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.netloc not in _CC_HOSTS:
        return None
    path = parts.path
    if not path.startswith("/"):
        return None
    segments = path[1:].split("/")
    if segments and segments[-1] == "":
        segments.pop()
    if segments and _TAIL_RE.fullmatch(segments[-1]):
        segments.pop()
    if any(segment == "" for segment in segments):
        return None
    if len(segments) == 3 and segments[0] == "publicdomain" and segments[2] == "1.0":
        if segments[1] == "zero":
            return ("cc0", "https://creativecommons.org/publicdomain/zero/1.0/", "1.0")
        if segments[1] == "mark":
            return ("pdm", "https://creativecommons.org/publicdomain/mark/1.0/", "1.0")
        return None
    if len(segments) not in (3, 4) or segments[0] != "licenses":
        return None
    code, version = segments[1], segments[2]
    if code not in ("by", "by-sa") or version not in _VERSIONS:
        return None
    canonical = f"https://creativecommons.org/licenses/{code}/{version}/"
    if len(segments) == 4:
        jurisdiction = segments[3]
        # [M] the jurisdiction codes of the Creative Commons ports
        if version not in _PORT_VERSIONS or not (
            jurisdiction == "scotland" or _JURISDICTION_RE.fullmatch(jurisdiction)
        ):
            return None
        canonical += f"{jurisdiction}/"
    return (code, canonical, version)


def normalise_licence_url(url: str) -> tuple[str, str] | None:
    """Map a licence URL to (family, canonical URL), or None when it is not listed.

    Listed: CC BY and CC BY-SA 1.0, 2.0, 2.5, 3.0 and 4.0
    ("https://creativecommons.org/licenses/<by|by-sa>/<version>/"), their
    jurisdiction ports of versions 1.0 to 3.0 (a two-letter code, optionally
    "xx-yy", or "scotland", kept as a final "<jurisdiction>/"), CC0 1.0
    ("https://creativecommons.org/publicdomain/zero/1.0/") and the Public
    Domain Mark 1.0 ("https://creativecommons.org/publicdomain/mark/1.0/").
    Matching ignores case, accepts http or https, an optional "www.", an
    optional trailing slash, a query or fragment, and a final "legalcode",
    "legalcode.<lang>", "deed.<lang>" or "rdf" segment. NC and ND variants,
    Sampling, Developing Nations, CC-GPL, CC-LGPL and anything else give None.
    A non-string raises ValueError.
    """
    if not isinstance(url, str):
        raise ValueError("url must be a string")
    found = _parse_cc(url)
    return None if found is None else (found[0], found[1])


def is_restricted_licence_url(url: str) -> bool:
    """True for a Creative Commons licence URL whose licence code has "nc" or "nd".

    That covers creativecommons.org/licenses/<code>/... (any case, http or
    https or protocol-relative, optional "www.") and the licence badge images
    under i.creativecommons.org/l/<code>/ and licensebuttons.net/l/<code>/, so
    a BY-NC badge lowers a page just as the BY-NC link does. A non-string
    raises ValueError.
    """
    if not isinstance(url, str):
        raise ValueError("url must be a string")
    found = _RESTRICTED_RE.match(url.strip().lower())
    return found is not None and _code_is_restricted(found.group(1))


def _code_is_restricted(code: str) -> bool:
    tokens = code.lower().replace("_", "-").split("-")
    return "nc" in tokens or "nd" in tokens


def spdx_id(family: str, licence_url: str) -> str | None:
    """The SPDX identifier of a listed licence, or None when SPDX has none here.

    "CC-BY-<version>" and "CC-BY-SA-<version>" for unported CC BY and BY-SA,
    "CC0-1.0" for CC0; jurisdiction ports and the Public Domain Mark give
    None. ``family`` must be one of FAMILIES and ``licence_url`` a URL that
    normalise_licence_url maps to that family; anything else raises
    ValueError.
    """
    if family not in FAMILIES:
        raise ValueError(f"family must be one of {FAMILIES}")
    if not isinstance(licence_url, str):
        raise ValueError("licence_url must be a string")
    found = _parse_cc(licence_url)
    if found is None or found[0] != family:
        raise ValueError("licence_url does not name a listed licence of that family")
    found_family, canonical, version = found
    if found_family == "cc0":
        return "CC0-1.0"
    unported = f"https://creativecommons.org/licenses/{found_family}/{version}/"
    if found_family == "pdm" or canonical != unported:
        return None
    return f"CC-{found_family.upper()}-{version}"


# --------------------------------------------------------------------------
# Regions.


def _tokens(value: str) -> set[str]:
    return {token for token in _SPLIT_TOKENS_RE.split(value.casefold()) if token}


def _own_region(element: Any) -> str | None:
    tag = element.tag.lower()
    if tag == "head":
        return "head"
    if tag in ("html", "body"):
        return None
    ident = " ".join(filter(None, (element.get("id"), element.get("class")))).casefold()
    if tag == "footer" or any(word in ident for word in _FOOTER_WORDS):
        return "footer"
    if tag in ("aside", "nav") or any(word in ident for word in _SIDEBAR_WORDS):
        return "sidebar"
    if tag == "header" or any(word in ident for word in _HEADER_WORDS):
        return "header"
    role = (element.get("role") or "").strip().casefold()
    if tag in ("main", "article") or role == "main" or _tokens(ident) & _MAIN_TOKENS:
        return "main"
    return None


def _is_element(node: Any) -> bool:
    return isinstance(getattr(node, "tag", None), str)


def default_regions(root: Any) -> dict[Any, str]:
    """Place every element of a parsed page in a region, without guessing "main".

    - "head" for ``<head>`` and everything in it;
    - "footer" for ``<footer>`` and an id or class containing "footer",
      "copyright", "colophon", "legal" or "siteinfo";
    - "sidebar" for ``<aside>``, ``<nav>`` and an id or class containing
      "sidebar" or "nav";
    - "header" for ``<header>`` and an id or class containing "header" or
      "masthead";
    - "main" for ``<main>``, ``<article>``, role="main", and an id or class
      with a token (split at every character that is not a letter or digit)
      equal to "main", "content", "article", "post", "entry" or "story";
    - UNKNOWN_REGION for everything else.

    The nearest marked ancestor (or the element itself) decides, and an
    element matching two regions takes the first of footer, sidebar, header,
    main. Marks on ``<html>`` and ``<body>`` are ignored. ``root`` must be an
    lxml element; anything else raises ValueError.
    """
    if not _is_element(root) or not hasattr(root, "iterchildren"):
        raise ValueError("root must be a parsed lxml element")
    regions: dict[Any, str] = {}
    stack: list[tuple[Any, str]] = [(root, UNKNOWN_REGION)]
    while stack:
        element, inherited = stack.pop()
        if not _is_element(element):
            continue
        if inherited == "head":
            region = "head"
        else:
            region = _own_region(element) or inherited
        regions[element] = region
        for child in reversed(list(element.iterchildren())):
            stack.append((child, region))
    return regions


# --------------------------------------------------------------------------
# Visible text with element spans.


class _Text:
    """The visible text of a page, folded, with the span of every element in it."""

    def __init__(self, root: Any) -> None:
        self._parts: list[str] = []
        self._length = 0
        self._space = True
        self.spans: dict[Any, tuple[int, int]] = {}
        self.depth: dict[Any, int] = {}
        self._walk(root, 0)
        self.text = "".join(self._parts)

    def _emit(self, piece: str) -> None:
        folded = _fold(piece)
        words = folded.split()
        if not words:
            if folded and not self._space:
                self._parts.append(" ")
                self._length += 1
                self._space = True
            return
        out = " ".join(words)
        if folded[0].isspace() and not self._space:
            out = " " + out
        if folded[-1].isspace():
            out += " "
        self._parts.append(out)
        self._length += len(out)
        self._space = out.endswith(" ")

    def _separate(self) -> None:
        if not self._space:
            self._parts.append(" ")
            self._length += 1
            self._space = True

    def _walk(self, root: Any, start_depth: int) -> None:
        # Iterative, so a deeply nested page cannot exhaust the stack.
        stack: list[tuple[Any, int, bool]] = [(root, start_depth, False)]
        starts: dict[Any, int] = {}
        while stack:
            element, depth, leaving = stack.pop()
            tag = element.tag.lower()
            separates = tag not in _INLINE_TAGS
            if leaving:
                self.spans[element] = (starts[element], self._length)
                if separates:
                    self._separate()
                if element.tail:
                    self._emit(element.tail)
                continue
            self.depth[element] = depth
            if tag in _HIDDEN_TAGS:
                self.spans[element] = (self._length, self._length)
                if element.tail:
                    self._emit(element.tail)
                continue
            if separates:
                self._separate()
            starts[element] = self._length
            if element.text:
                self._emit(element.text)
            stack.append((element, depth, True))
            children = list(element.iterchildren())
            for child in reversed(children):
                if _is_element(child):
                    stack.append((child, depth + 1, False))
                else:
                    stack.append((_TailOnly(child), depth + 1, False))

    def of(self, element: Any) -> str:
        start, end = self.spans.get(element, (0, 0))
        return self.text[start:end].strip()


class _TailOnly:
    """A comment or processing instruction: hidden itself, but its tail is page text."""

    tag = "script"

    def __init__(self, node: Any) -> None:
        self.tail = node.tail
        self.text = None

    def iterchildren(self) -> Iterator[Any]:
        return iter(())


# --------------------------------------------------------------------------
# Collection.


@dataclass(frozen=True)
class _Found:
    item: EvidenceItem
    family: str | None = None
    version: str | None = None
    canonical: str | None = None
    unlisted: bool = False


@dataclass
class _Page:
    url: str
    key: str
    host: str
    host_name: str
    path: str
    day: str
    root: Any
    regions: Mapping[Any, str]
    text: _Text
    blocks: list[Any]
    found: list[_Found] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    creators: list[str] = field(default_factory=list)
    bylines: list[str] = field(default_factory=list)
    site_names: list[str] = field(default_factory=list)
    canonicals: list[str | None] = field(default_factory=list)
    elsewhere_urls: list[str | None] = field(default_factory=list)
    comment_section: bool = False
    statement_blocks: set[Any] = field(default_factory=set)

    def region(self, element: Any) -> str:
        return self.regions.get(element, UNKNOWN_REGION)

    def add(self, found: _Found) -> None:
        self.found.append(found)

    def reason(self, code: str) -> None:
        if code not in self.reasons:
            self.reasons.append(code)

    def resolve(self, href: str | None) -> str | None:
        """An absolute http(s) URL for a link on the page, replay links unwrapped."""
        if href is None:
            return None
        href = href.strip()
        if not href:
            return None
        try:
            absolute = urljoin(self.url, href)
        except ValueError:
            return None
        absolute = util.unwrap_archive_url(absolute)
        if not absolute.lower().startswith(("http://", "https://")):
            return None
        return absolute

    def same_page(self, url: str | None) -> bool:
        if url is None:
            return False
        try:
            return surt.urlkey_guess(url) == self.key
        except ValueError:
            return False

    def same_host(self, url: str) -> bool:
        return util.host_of(url) == self.host

    def innermost_block(self, start: int, end: int) -> Any | None:
        best = None
        for block in self.blocks:
            block_start, block_end = self.text.spans.get(block, (0, 0))
            if block_start <= start and end <= block_end and block_end > block_start:
                if best is None or self.text.depth[block] > self.text.depth[best]:
                    best = block
        return best

    def location_of(self, start: int, end: int) -> tuple[Any | None, str]:
        block = self.innermost_block(start, end)
        if block is not None:
            return (block, self.region(block))
        head = self.root.find("head")
        if head is not None:
            head_start, head_end = self.text.spans.get(head, (0, 0))
            if head_start <= start and end <= head_end:
                return (None, "head")
        return (None, UNKNOWN_REGION)


def _url_found(page: _Page, signal: str, raw: str, location: str, scope: str) -> None:
    """Record a licence given as a URL (or as text where a URL was expected).

    A restricted licence URL is recorded by the scan in _restriction_items,
    which reads every attribute, JSON-LD block, text and header.
    """
    raw = raw.strip()
    looks_like_url = bool(raw) and not re.search(r"\s", raw)
    absolute = page.resolve(raw) if looks_like_url else None
    value = absolute or raw
    parsed = _parse_cc(absolute) if absolute else None
    if parsed is not None:
        family, canonical, version = parsed
        page.add(
            _Found(
                EvidenceItem(signal, canonical, location, scope),
                family=family,
                version=version,
                canonical=canonical,
            )
        )
        return
    restricted = absolute is not None and is_restricted_licence_url(absolute)
    is_url = absolute is not None
    unlisted = not restricted and (is_url or signal != "dc_rights") and bool(value)
    page.add(_Found(EvidenceItem(signal, value, location, scope), unlisted=unlisted))


def _about_scope(page: _Page, element: Any) -> str:
    """ "page", "image" or "other", from the nearest ``about`` attribute."""
    for node in (element, *element.iterancestors()):
        about = node.get("about")
        if about is None:
            continue
        about = about.strip()
        if about in ("", "#"):
            return "page"
        target = page.resolve(about)
        if target is not None and "#" not in about and page.same_page(target):
            return "page"
        path = urlsplit(target).path.lower() if target else about.lower()
        return "image" if path.endswith(_IMAGE_EXTENSIONS) else "other"
    return "page"


def _rel_tokens(element: Any, attribute: str = "rel") -> list[str]:
    return [token.casefold() for token in (element.get(attribute) or "").split()]


def _local_name(token: str) -> str:
    return re.split(r"[:#/]", token)[-1]


def _link_header_items(page: _Page, pairs: list[tuple[str, str]]) -> None:
    for name, value in pairs:
        if name != "link":
            continue
        for target, params in _LINK_HEADER_RE.findall(value):
            found = {
                key.casefold(): item.strip('"') for key, item in _LINK_PARAM_RE.findall(params)
            }
            rels = [_local_name(token) for token in found.get("rel", "").casefold().split()]
            anchor = found.get("anchor")
            scope = "page"
            if anchor is not None and anchor.strip() not in ("", "#"):
                scope = "page" if page.same_page(page.resolve(anchor)) else "other"
            # [M] the Link header form: <url>; rel="license"
            if "license" in rels:
                _url_found(page, "http_link_license", target, "http_header", scope)
            if "canonical" in rels:
                page.canonicals.append(page.resolve(target))


def _schema_types(node: Mapping[str, Any]) -> set[str]:
    raw = node.get("@type")
    values = raw if isinstance(raw, list) else [raw]
    types = set()
    for value in values:
        if isinstance(value, str):
            types.add(re.split(r"[:/#]", value)[-1].casefold())
    return types


def _jsonld_urls(value: Any) -> list[str]:
    values = value if isinstance(value, list) else [value]
    urls = []
    for item in values:
        if isinstance(item, Mapping):
            item = item.get("@id") or item.get("url")
        if isinstance(item, str):
            urls.append(item)
    return urls


def _jsonld_names(value: Any) -> list[str]:
    values = value if isinstance(value, list) else [value]
    names = []
    for item in values:
        if isinstance(item, Mapping):
            item = item.get("name")
        if isinstance(item, str) and item.strip():
            names.append(item.strip())
    return names


def _jsonld_scope(page: _Page, node: Mapping[str, Any], parent: str | None) -> str:
    if parent in _MEDIA_KEYS:
        return "image"
    if parent == "haspart":
        return "other"
    types = _schema_types(node)
    if types & _MEDIA_TYPES:
        return "image"
    if not types & _OWN_TYPES:
        return "other"
    for key in ("url", "@id", "mainEntityOfPage"):
        for value in _jsonld_urls(node.get(key)):
            if value.lower().startswith(("http://", "https://")) and not page.same_page(value):
                return "other"
    return "page"


def _jsonld_walk(
    page: _Page, node: Any, location: str, parent: str | None, inherited: str | None
) -> None:
    if isinstance(node, list):
        for item in node:
            _jsonld_walk(page, item, location, parent, inherited)
        return
    if not isinstance(node, Mapping):
        return
    if inherited in ("image", "other"):
        scope = inherited
    else:
        scope = _jsonld_scope(page, node, parent)
    if "license" in node:
        values = node["license"] if isinstance(node["license"], list) else [node["license"]]
        for value in values:
            if isinstance(value, Mapping):
                value = value.get("@id") or value.get("url") or value.get("name")
            if isinstance(value, str):
                _url_found(page, "jsonld_license", value, location, scope)
    if scope == "page" and "author" in node:
        names = _jsonld_names(node["author"])
        page.creators.extend(names)
        page.bylines.extend(names)
    for key, value in node.items():
        if key in ("@context", "license", "author"):
            continue
        key_folded = key.casefold() if isinstance(key, str) else ""
        if key == "@graph":
            _jsonld_walk(page, value, location, None, None)
        elif key_folded in _MEDIA_KEYS or key_folded == "haspart":
            _jsonld_walk(
                page, value, location, key_folded, "image" if key_folded != "haspart" else "other"
            )
        else:
            _jsonld_walk(page, value, location, key_folded, scope if scope != "page" else None)


def _jsonld_items(page: _Page, element: Any) -> None:
    raw = element.text or ""
    location = page.region(element)
    data: Any = None
    for candidate in (raw, re.sub(r"^\s*(<!--|//\s*<!\[CDATA\[)|(-->|//\s*\]\]>)\s*$", "", raw)):
        try:
            data = json.loads(candidate)
            break
        except (ValueError, RecursionError):
            data = None
    if data is None:
        page.reason("unparseable")
        return
    _jsonld_walk(page, data, location, None, None)


def _microdata_scope(page: _Page, element: Any) -> str:
    for node in (element, *element.iterancestors()):
        if node.get("itemscope") is None:
            continue
        types = {
            re.split(r"[:/#]", token)[-1].casefold()
            for token in (node.get("itemtype") or "").split()
        }
        if types & _MEDIA_TYPES:
            return "image"
        if not types & _OWN_TYPES:
            return "other"
        item_id = page.resolve(node.get("itemid"))
        if item_id is not None and not page.same_page(item_id):
            return "other"
        return "page"
    return "page"


def _add_byline(page: _Page, text: str) -> None:
    if text and len(text) <= _BYLINE_MAX_CHARS:
        page.bylines.append(text)


def _plain_text(element: Any) -> str:
    """An element's visible text with its letter case kept and whitespace collapsed.

    Script, style, noscript and template content and comments are left out,
    as in the folded page text. Used where the text is shown (the creator).
    """
    pieces: list[str] = []
    stack: list[Any] = [element]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            pieces.append(node)
            continue
        if node is not element and node.tail:
            stack.append(node.tail)
        if not _is_element(node) or node.tag.lower() in _HIDDEN_TAGS:
            continue
        stack.extend(reversed(list(node.iterchildren())))
        if node.text:
            stack.append(node.text)
    return " ".join(unicodedata.normalize("NFKC", "".join(pieces)).split())


def _element_items(page: _Page) -> None:
    for element in page.root.iter():
        if not _is_element(element):
            continue
        tag = element.tag.lower()
        location = page.region(element)
        rels = _rel_tokens(element)
        rel_names = {_local_name(token) for token in rels}
        if tag in ("link", "a", "area"):
            href = element.get("href")
            if "license" in rel_names and href is not None:
                _url_found(page, "rel_license", href, location, _about_scope(page, element))
            if "canonical" in rel_names:
                page.canonicals.append(page.resolve(href))
            if rel_names & _SYNDICATION_NAMES:
                page.elsewhere_urls.append(page.resolve(href))
            if tag == "link" and set(rels) & _DC_LINK_RELS and href is not None:
                _url_found(page, "dc_rights", href, location, "page")
            if tag == "a" and "author" in rel_names:
                _add_byline(page, page.text.of(element))
        if "morepermissions" in rel_names and element.get("href") is not None:
            target = page.resolve(element.get("href")) or element.get("href", "")
            page.add(
                _Found(
                    EvidenceItem(
                        "ccrel_more_permissions", target, location, _about_scope(page, element)
                    )
                )
            )
        if "attributionurl" in rel_names and element.get("href") is not None:
            target = page.resolve(element.get("href"))
            page.add(
                _Found(
                    EvidenceItem(
                        "ccrel_attribution",
                        target or element.get("href", ""),
                        location,
                        _about_scope(page, element),
                    )
                )
            )
            page.elsewhere_urls.append(target)
        properties = {_local_name(token) for token in _rel_tokens(element, "property")}
        if "attributionname" in properties:
            name = " ".join((element.get("content") or _plain_text(element)).split())
            if name:
                page.add(
                    _Found(
                        EvidenceItem(
                            "ccrel_attribution", name, location, _about_scope(page, element)
                        )
                    )
                )
                page.creators.insert(0, name)
        if "license" in {_local_name(token) for token in _rel_tokens(element, "itemprop")}:
            value = (
                element.get("href")
                or element.get("content")
                or element.get("src")
                or page.text.of(element)
            )
            if value:
                _url_found(
                    page, "microdata_license", value, location, _microdata_scope(page, element)
                )
        if tag == "meta":
            name = (element.get("name") or element.get("property") or "").strip().casefold()
            content = element.get("content")
            if content is not None:
                if name in _DC_META_NAMES:
                    _url_found(page, "dc_rights", content, location, "page")
                elif name == "author" and content.strip():
                    page.bylines.append(content.strip())
                    page.creators.append(content.strip())
                elif name in _SITE_NAME_KEYS and content.strip():
                    page.site_names.append(content.strip())
                elif name in _SYNDICATION_NAMES or name == "syndication":
                    page.elsewhere_urls.append(page.resolve(content))
        if tag == "script" and (element.get("type") or "").strip().casefold() == (
            "application/ld+json"
        ):
            _jsonld_items(page, element)
        ident_tokens = _tokens(" ".join(filter(None, (element.get("id"), element.get("class")))))
        if tag in _SECTION_TAGS and ident_tokens & _COMMENT_TOKENS:
            page.comment_section = True
        # Any element marked as a byline counts (p, span, div, a, ...), except
        # the page-wide html and body, whose class says nothing about authorship.
        if tag not in _NO_BYLINE_TAGS and ident_tokens & _BYLINE_TOKENS:
            _add_byline(page, page.text.of(element))
        if tag == "form" and any(True for _ in element.iter("textarea")):
            page.comment_section = True


def _find_names(text: str) -> list[tuple[int, int, str | None, str | None, str | None]]:
    """(start, end, family, version, restriction) for every licence name in folded text.

    A "by" name followed directly by an NC or ND code is a restriction ("nc"
    or "nd"), not a "by" name; one followed by a share-alike word that is not
    a listed BY-SA name is skipped rather than misread as plain BY.
    """
    matches = list(_NAME_RE.finditer(text))
    hits: list[tuple[int, int, str | None, str | None, str | None]] = []
    for index, match in enumerate(matches):
        family = _NAME_FAMILY[match.group(1)]
        end = match.end()
        after = text[end : end + 40]
        if family == "by":
            restricted = _BY_RESTRICTED_RE.match(after)
            if restricted:
                code = restricted.group(1)
                kind = "nc" if ("c" in code and "deriv" not in code) else "nd"
                hits.append((match.start(), end, None, None, kind))
                continue
            if _BY_SHAREALIKE_RE.match(after):
                continue
        limit = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        window = text[end : min(end + _VERSION_WINDOW + 3, limit)]
        version_match = _VERSION_RE.search(window)
        version = None
        if version_match and version_match.start() <= _VERSION_WINDOW:
            version = version_match.group(1)
        hits.append((match.start(), end, family, version, None))
    return hits


def _words_items(page: _Page) -> None:
    text = page.text.text
    statements: list[Any] = []
    for match in _GRANT_RE.finditer(text):
        block = page.innermost_block(match.start(), match.end())
        if block is not None and block not in page.statement_blocks:
            page.statement_blocks.add(block)
            statements.append(block)
    for block in statements:
        block_text = page.text.of(block)
        names = [
            (family, version)
            for _, _, family, version, restriction in _find_names(block_text)
            if family is not None and restriction is None
        ]
        links: list[tuple[str, str]] = []
        for anchor in block.iter("a"):
            target = page.resolve(anchor.get("href"))
            parsed = _parse_cc(target) if target else None
            if parsed is not None:
                links.append((parsed[0], parsed[2]))
        families = list(dict.fromkeys([family for family, _ in names] + [f for f, _ in links]))
        location = page.region(block)
        for family in families:
            versions = [version for name_family, version in names if name_family == family]
            versions += [version for link_family, version in links if link_family == family]
            given = list(dict.fromkeys(version for version in versions if version))
            for version in given or [None]:
                value = family if version is None else f"{family} {version}"
                page.add(
                    _Found(
                        EvidenceItem("licence_words", value, location, "page"),
                        family=family,
                        version=version,
                    )
                )


def _restriction_items(page: _Page, pairs: list[tuple[str, str]]) -> None:
    text = page.text.text
    hits: list[tuple[int, int, str]] = []
    for kind, pattern in _RESTRICTION_RES.items():
        hits.extend((match.start(), match.end(), kind) for match in pattern.finditer(text))
    for start, end, _, _, restriction in _find_names(text):
        if restriction is not None:
            hits.append((start, end, restriction))
    for start, end, kind in sorted(hits):
        _, location = page.location_of(start, end)
        page.add(_Found(EvidenceItem("restriction_words", kind, location, "page")))
    # Meta elements that state rights are text too ("All rights reserved").
    for element in page.root.iter("meta"):
        name = (element.get("name") or element.get("property") or "").casefold()
        content = element.get("content")
        if content is None or not _RIGHTS_META_RE.search(name):
            continue
        folded = " ".join(_fold(content).split())
        location = page.region(element)
        for kind, pattern in _RESTRICTION_RES.items():
            if pattern.search(folded):
                page.add(_Found(EvidenceItem("restriction_words", kind, location, "page")))
        for _, _, _, _, restriction in _find_names(folded):
            if restriction is not None:
                page.add(_Found(EvidenceItem("restriction_words", restriction, location, "page")))
    # Restricted licence URLs anywhere: attributes, JSON-LD, text and headers.
    for element in page.root.iter():
        if not _is_element(element):
            continue
        location = page.region(element)
        values = list(element.attrib.values())
        if element.tag.lower() == "script" and (element.get("type") or "").strip().casefold() == (
            "application/ld+json"
        ):
            values.append(element.text or "")
        for value in values:
            for match in _RESTRICTED_SCAN_RE.finditer(value):
                if _code_is_restricted(match.group(1)):
                    page.add(
                        _Found(
                            EvidenceItem("licence_url_restricted", match.group(0), location, "page")
                        )
                    )
    for match in _RESTRICTED_SCAN_RE.finditer(text):
        if _code_is_restricted(match.group(1)):
            _, location = page.location_of(match.start(), match.end())
            page.add(
                _Found(EvidenceItem("licence_url_restricted", match.group(0), location, "page"))
            )
    for _, value in pairs:
        for match in _RESTRICTED_SCAN_RE.finditer(value):
            if _code_is_restricted(match.group(1)):
                page.add(
                    _Found(
                        EvidenceItem(
                            "licence_url_restricted", match.group(0), "http_header", "page"
                        )
                    )
                )


def _notice_items(page: _Page) -> None:
    for match in _NOTICE_RE.finditer(page.text.text):
        block = page.innermost_block(match.start(), match.end())
        if block is None:
            continue
        region = page.region(block)
        # Main content, and unplaced content too: an unmarked page may hold a
        # third party's work anywhere outside its footer, sidebar and header.
        if region not in ("main", UNKNOWN_REGION):
            continue
        if any(node in page.statement_blocks for node in (block, *block.iterancestors())):
            continue
        value = "©" if match.group(0) == "©" else "copyright"
        page.add(_Found(EvidenceItem("third_party_notice", value, region, "page")))


def _syndicated(page: _Page) -> bool:
    text = page.text.text
    for match in _SYNDICATION_RE.finditer(text):
        block = page.innermost_block(match.start(), match.end())
        if block is None:
            continue
        for anchor in block.iter("a"):
            target = page.resolve(anchor.get("href"))
            start = page.text.spans.get(anchor, (-1, -1))[0]
            if target is not None and start >= match.end() and not page.same_host(target):
                return True
    return False


def _rights_items(page: _Page, rights: Rights) -> None:
    for review in rights.domains:
        if review.host != page.host_name or not _path_covered(page.path, review.path_prefix):
            continue
        if page.day < review.valid_from or (
            review.valid_to is not None and page.day > review.valid_to
        ):
            continue
        parsed = _parse_cc(review.licence_url)
        if parsed is None:  # pragma: no cover - DomainReview validated it
            continue
        page.add(
            _Found(
                EvidenceItem("domain_review", parsed[1], UNKNOWN_REGION, "page"),
                family=parsed[0],
                version=parsed[2],
                canonical=parsed[1],
            )
        )
    for federal in rights.federal_hosts:
        if federal.host == page.host_name and _path_covered(page.path, federal.path_prefix):
            value = "; ".join(federal.criteria)
            page.add(_Found(EvidenceItem("federal_statute", value, UNKNOWN_REGION, "page")))


def _path_covered(path: str, prefix: str) -> bool:
    if prefix == "/" or path == prefix:
        return True
    if prefix.endswith("/"):
        return path.startswith(prefix)
    return path.startswith(prefix + "/")


def _normalised_name(text: str) -> str:
    return " ".join(_SPLIT_TOKENS_RE.split(_fold(text))).strip()


def _names_match(byline: str, reference: str) -> bool:
    if not byline or not reference:
        return False
    padded_byline, padded_reference = f" {byline} ", f" {reference} "
    return padded_reference in padded_byline or padded_byline in padded_reference


def _voice(page: _Page, rights: Rights) -> str:
    failed = False
    undetermined = False
    if util.host_matches(page.host_name, rights.platform_hosts):
        failed = True
    for canonical in page.canonicals:
        if canonical is None:
            undetermined = True
        elif not page.same_host(canonical):
            failed = True
    for target in page.elsewhere_urls:
        if target is not None and not page.same_host(target):
            failed = True
    if page.comment_section or _syndicated(page):
        failed = True
    bylines = [_normalised_name(byline) for byline in page.bylines]
    bylines = [byline for byline in bylines if byline]
    if bylines:
        references = [
            _normalised_name(found.item.value)
            for found in page.found
            if found.item.signal == "ccrel_attribution" and not found.item.value.startswith("http")
        ]
        references += [_normalised_name(name) for name in page.site_names]
        references = [reference for reference in references if reference]
        if not references:
            undetermined = True
        elif not all(
            any(_names_match(byline, reference) for reference in references) for byline in bylines
        ):
            failed = True
    if failed:
        return "failed"
    return "undetermined" if undetermined else "ok"


# --------------------------------------------------------------------------
# The detector.


def _header_pairs(headers: object) -> list[tuple[str, str]]:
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
        pairs.append((name.strip().casefold(), value))
    return pairs


def _capture_day(capture_ts: object) -> str:
    """The day of an exact capture (14 digits or ISO text with "T"), else ValueError."""
    if isinstance(capture_ts, str) and (_TS14_RE.fullmatch(capture_ts) or "T" in capture_ts):
        iso = util.to_iso(capture_ts)
        if util.to_ts14(capture_ts) is not None and iso is not None:
            return iso[:10]
    raise ValueError("capture_ts must be an exact capture: 14 digits or an ISO instant")


def _parse_html(html: str | bytes, content_type: str | None) -> Any:
    if isinstance(html, bytes):
        from pastsearch.extract import decode_html

        html = decode_html(html, content_type)
    elif not isinstance(html, str):
        raise ValueError("html must be str or bytes")
    html = re.sub(r"^\s*<\?xml[^>]*\?>", "", html.removeprefix("﻿"))
    if html.strip():
        try:
            return lxml_html.document_fromstring(html)
        except (etree.ParserError, ValueError):
            pass
    return lxml_html.document_fromstring("<html><head></head><body></body></html>")


def _dedupe(found: list[_Found]) -> list[_Found]:
    seen: set[EvidenceItem] = set()
    kept: list[_Found] = []
    for item in found:
        if item.item not in seen:
            seen.add(item.item)
            kept.append(item)
    return kept


def _evidence(
    page: _Page,
    found: list[_Found],
    *,
    tier: str | None,
    voice: str,
    reasons: list[str],
    family: str | None = None,
    canonical: str | None = None,
    route: str | None = None,
    conflicts: tuple[str, ...] = (),
) -> Evidence:
    spdx = spdx_id(family, canonical) if family and canonical else None
    return Evidence(
        items=tuple(item.item for item in found),
        tier=tier,
        family=family,
        spdx=spdx,
        licence_url=canonical,
        route=route,
        conflicts=conflicts,
        voice=voice,
        creator=page.creators[0] if page.creators else None,
        reasons=tuple(dict.fromkeys(reasons)),
        detector_version=DETECTOR_VERSION,
    )


def detect(
    html: str | bytes,
    *,
    page_url: str,
    capture_ts: str,
    headers: Mapping[str, str] | Sequence[tuple[str, str]] = (),
    rights: Rights = Rights(),  # noqa: B008 - an immutable value
    regions: Callable[[Any], Mapping[Any, str]] | None = None,
) -> Evidence:
    """Collect one page's licence evidence and decide its tier.

    ``html`` is the page's own stored HTML (bytes are decoded with the
    Content-Type charset of ``headers``), ``page_url`` its http(s) URL (a
    replay link is unwrapped), ``capture_ts`` its exact capture time (14
    digits or an ISO instant), ``headers`` its HTTP headers (a mapping or
    (name, value) pairs), ``rights`` the reviewed rights files, and
    ``regions`` a callable giving each element's region (default
    ``default_regions``); it must return values from REGIONS or
    UNKNOWN_REGION, and an element it leaves out is UNKNOWN_REGION.

    The evaluation order and the routes are those of the module docstring.
    Bad arguments raise ValueError. Nothing here touches the network.
    """
    if not isinstance(page_url, str):
        raise ValueError("page_url must be a string")
    url = util.unwrap_archive_url(page_url.strip())
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise ValueError("page_url must be an http(s) URL with a host")
    try:
        key = surt.urlkey_guess(url)
    except ValueError:
        raise ValueError("page_url is not a usable http(s) URL") from None
    day = _capture_day(capture_ts)
    pairs = _header_pairs(headers)
    if not isinstance(rights, Rights):
        raise ValueError("rights must be a Rights value (load_rights)")
    if regions is not None and not callable(regions):
        raise ValueError("regions must be a callable or None")
    content_type = next((value for name, value in pairs if name == "content-type"), None)
    root = _parse_html(html, content_type)
    region_map = default_regions(root) if regions is None else regions(root)
    if not isinstance(region_map, Mapping):
        raise ValueError("regions must return a mapping of element to region")
    allowed = (*REGIONS, UNKNOWN_REGION)
    if not all(value in allowed for value in region_map.values()):
        raise ValueError(f"regions must give values from {allowed}")

    text = _Text(root)
    blocks = [
        element
        for element in root.iter()
        if _is_element(element) and element.tag.lower() in _BLOCK_TAGS
    ]
    page = _Page(
        url=url,
        key=key,
        host=util.host_of(url),
        host_name=parts.hostname.lower().rstrip("."),
        path=parts.path or "/",
        day=day,
        root=root,
        regions=region_map,
        text=text,
        blocks=blocks,
    )

    # (1) Collect.
    _link_header_items(page, pairs)
    _element_items(page)
    _words_items(page)
    _restriction_items(page, pairs)
    _notice_items(page)
    _rights_items(page, rights)
    found = _dedupe(page.found)
    for item in found:
        if item.unlisted:
            page.reason("licence_unlisted")

    # (2) Tier C, final.
    c_reasons: list[str] = []
    if any(f.item.signal in ("restriction_words", "licence_url_restricted") for f in found):
        c_reasons.append("restricted")
    page_families = list(
        dict.fromkeys(
            f.family
            for f in found
            if f.family is not None and f.item.scope == "page" and f.item.signal in _FAMILY_SIGNALS
        )
    )
    conflicts: tuple[str, ...] = ()
    if len(page_families) > 1:
        c_reasons.append("conflict")
        conflicts = tuple(sorted(page_families))
    licence_items = [
        f
        for f in found
        if f.item.signal in _LICENCE_SIGNALS and (f.family is not None or f.unlisted)
    ]
    if licence_items and not any(f.item.scope == "page" for f in licence_items):
        image_only = all(f.item.scope == "image" for f in licence_items)
        c_reasons.append("image_only" if image_only else "about_scoped")
    if c_reasons:
        return _evidence(
            page,
            found,
            tier="C",
            voice="not_checked",
            reasons=c_reasons + page.reasons,
            conflicts=conflicts,
        )

    # (3) Voice.
    voice = _voice(page, rights)
    if voice != "ok":
        code = "voice_failed" if voice == "failed" else "voice_undetermined"
        return _evidence(page, found, tier=None, voice=voice, reasons=[*page.reasons, code])

    # (4) Tier A routes.
    blocking = list(page.reasons)
    route_reasons: list[str] = []
    machine = [
        f
        for f in found
        if f.item.signal in MACHINE_SIGNALS
        and f.item.scope == "page"
        and f.family is not None
        and (f.item.signal != "rel_license" or f.item.location == "head")
    ]
    words = [f for f in found if f.item.signal == "licence_words" and f.item.location == "main"]
    detector_ok = False
    if not machine:
        route_reasons.append("no_machine_signal")
    if not words:
        route_reasons.append("no_words_in_main")
    if machine and words:
        canonicals = {f.canonical for f in machine}
        families = {f.family for f in machine} | {f.family for f in words}
        word_versions = {f.version for f in words if f.version}
        machine_versions = {f.version for f in machine}
        if (
            len(canonicals) != 1
            or len(families) != 1
            or (word_versions and word_versions != machine_versions)
        ):
            route_reasons.append("words_differ")
        elif machine[0].family not in _APPROVABLE:
            route_reasons.append("licence_unlisted")
        else:
            detector_ok = True
    if detector_ok and not blocking:
        first = machine[0]
        return _evidence(
            page,
            found,
            tier="A",
            voice=voice,
            reasons=[],
            family=first.family,
            canonical=first.canonical,
            route="detector",
        )

    reviews = [f for f in found if f.item.signal == "domain_review"]
    if reviews:
        review = reviews[0]
        own = [
            f
            for f in found
            if f.family is not None
            and f.item.scope == "page"
            and f.item.signal not in ("domain_review", "federal_statute")
        ]
        if not any(f.family == review.family for f in own):
            route_reasons.append("no_own_signal")
        elif review.family not in _APPROVABLE:
            route_reasons.append("licence_unlisted")
        elif not blocking:
            return _evidence(
                page,
                found,
                tier="A",
                voice=voice,
                reasons=[],
                family=review.family,
                canonical=review.canonical,
                route="domain_review",
            )

    if any(f.item.signal == "federal_statute" for f in found):
        if any(f.item.signal == "third_party_notice" for f in found):
            route_reasons.append("third_party_notice")
        elif not blocking:
            return _evidence(
                page, found, tier="A", voice=voice, reasons=[], family="pdm", route="statute"
            )

    # (5) Tier B.
    return _evidence(page, found, tier="B", voice=voice, reasons=blocking + route_reasons)
