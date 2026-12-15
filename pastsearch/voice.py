"""Voices: who is speaking on a page, what kind of speaker that is, and what a withdrawn voice may show.

One host is one voice (DESIGN.md sections 3.3 and 5), except where many people
share a host: a GeoCities address, a LiveJournal, a Tripod member page, a
``~user`` folder on a university server. ``voice_key`` gives those their own
key, so an answer can keep at most three results per voice, group passages by
voice, and show one row per voice in the companion page. The platform rules
are one data table, ``PLATFORM_RULES``, at the top of this module; the code
below only reads it.

``voice_kind`` says whether a voice is ``"personal"``, an ``"organisation"``,
``"media"`` or ``"unknown"``, and is conservative: a custom domain with no
other signal is ``"unknown"``, and so is anything this module is unsure about.
Only a hosting platform built for one person's homepage, journal or blog
(the ``kind`` column of the table), a ``~user`` folder, or a card (an explicit
``voice_kind``, or a directory listing such as ``Top/News/Newspapers``) gives
another answer. The kinds are heuristic and are labelled as such wherever
they are shown.

``visibility`` applies the privacy rule for withdrawn voices (DESIGN.md
section 2, invariant 6): a personal voice whose author took the page down is
hidden in shared mode, and in local mode too unless the operator asked to see
such pages as pointers. A host that shut down (GeoCities in 2009) is not a
withdrawal: the author did not take anything back, so a withdrawal inferred
only from the page being gone does not count on a closed host. A withdrawal
the author made (or the operator recorded) still counts when the host later
closed.

What this module must never do: touch the network or the disk (it is pure
string work), guess a kind from weak signals such as a top-level domain or a
word in the host name, treat a closed host as a withdrawal, let a closed host
cancel a withdrawal that was not inferred from absence, or let any setting
show a withdrawn personal voice in shared mode.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

from pastsearch.config import MODES
from pastsearch.util import host_of

__all__ = [
    "DIRECTORY_HINTS",
    "GEOCITIES_NEIGHBOURHOODS",
    "JOURNAL_SERVICE_LABELS",
    "MEMBER_FORMS",
    "PLATFORM_RULES",
    "VISIBILITIES",
    "VOICE_KEY_VERSION",
    "VOICE_KINDS",
    "WITHDRAWAL_SOURCES",
    "WITHDRAWN_REASON",
    "PlatformRule",
    "visibility",
    "voice_key",
    "voice_kind",
]

# Bump whenever a rule changes: stored and exported voice keys name the version.
VOICE_KEY_VERSION = "pastsearch-voice/1"

VOICE_KINDS: tuple[str, ...] = ("personal", "organisation", "media", "unknown")
VISIBILITIES: tuple[str, ...] = ("visible", "pointer_only", "hidden")
WITHDRAWN_REASON = "withdrawn: the author took this page down"
# How a withdrawal is known: "explicit" (the author asked, the page says so, the
# operator recorded it) or "inferred" (only from the page being gone). Only an
# inferred one gives way to a closed host.
WITHDRAWAL_SOURCES: tuple[str, ...] = ("explicit", "inferred")

# How a platform names its member, read from the host and the path's folders:
#   "journal"      LiveJournal-style: NAME.HOST, users.HOST/NAME, HOST/users/NAME,
#                  HOST/~NAME, and community.HOST/NAME or HOST/community/NAME for
#                  a group; all spellings give NAME.HOST ("_" written "-").
#   "blogspot"     NAME.blogspot.<any country spelling> gives NAME.blogspot.com.
#   "first_folder" HOST/NAME (a leading "~" dropped, so ~NAME and NAME agree).
#   "address"      GeoCities-style: the folders up to the first all-digit one
#                  within the first three (/Area/Suburb/1234), else a vanity
#                  /NAME that is not a neighbourhood's own folder.
#   "two_folders"  HOST/CATEGORY/NAME.
#   "google_site"  HOST/site/NAME, HOST/view/NAME or HOST/a/DOMAIN/NAME.
#   "host"         the host itself is one member (one blog per subdomain).
MEMBER_FORMS: tuple[str, ...] = (
    "journal",
    "blogspot",
    "first_folder",
    "address",
    "two_folders",
    "google_site",
    "host",
)


@dataclass(frozen=True)
class PlatformRule:
    """One hosting platform where many people share a host.

    ``host`` is a regular expression matched against the whole host (lower
    case, no port, no leading ``www.``). ``member`` is one of ``MEMBER_FORMS``.
    ``kind`` is the kind of a member's voice: ``"personal"`` where the
    platform was built for one person's homepage, journal or blog, else
    ``"unknown"``. A page of the platform itself (no member in the address) is
    always ``"unknown"``.
    """

    platform: str
    host: str
    member: str
    kind: str


# --------------------------------------------------------------- the platform table
# The first rule whose host pattern matches decides. Order matters where two
# patterns overlap: users.livejournal.com is a journal address, not a
# members-style homepage host.
PLATFORM_RULES: tuple[PlatformRule, ...] = (
    # LiveJournal and the sites that ran its code (one journal, four spellings).
    PlatformRule(
        "livejournal",
        r"(?:(?P<sub>[a-z0-9_-]+)\.)?"
        r"(?P<family>livejournal\.com|deadjournal\.com|insanejournal\.com|dreamwidth\.org)",
        "journal",
        "personal",
    ),
    # Blogger: NAME.blogspot.com and its country spellings (.co.uk, .de, .com.au).
    PlatformRule(
        "blogspot",
        r"(?P<name>[a-z0-9-]+)\.blogspot\.(?:com?\.[a-z]{2}|[a-z]{2,3})",
        "blogspot",
        "personal",
    ),
    # Member homepages on ISP and homepage hosts: members.HOST/NAME, hometown.HOST/NAME,
    # homepage(s).HOST/NAME, users.HOST/NAME, perso.HOST/NAME (Tripod's members.tripod.com too).
    PlatformRule(
        "member-homepages",
        r"(?:members|homepages?|hometown|users|perso)\.[a-z0-9-]+(?:\.[a-z0-9-]+)+",
        "first_folder",
        "personal",
    ),
    # GeoCities (and its regional sites and mirrors): /Neighbourhood[/Suburb]/NNNN or /NAME.
    PlatformRule(
        "geocities",
        r"(?:[a-z0-9-]+\.)?"
        r"(?:geocities\.(?:com|co\.jp|jp)|oocities\.(?:org|com)|reocities\.com)",
        "address",
        "personal",
    ),
    # FortuneCity: /area/street/NNN, the same shape as GeoCities.
    PlatformRule("fortunecity", r"fortunecity\.(?:com|co\.uk|de|es|fr|it)", "address", "personal"),
    # Angelfire: /CATEGORY/NAME, where the category is a state code (/ca/, /ca2/) or a theme.
    PlatformRule("angelfire", r"angelfire\.(?:com|lycos\.com)", "two_folders", "personal"),
    # Google Sites: schools, clubs, firms and people alike, so the kind stays unknown.
    PlatformRule("google-sites", r"sites\.google\.com", "google_site", "unknown"),
    # One homepage, journal or blog per subdomain: the host already is the voice.
    PlatformRule(
        "subdomain-homepages",
        r"[a-z0-9-]+\."
        r"(?:tripod\.com|angelfire\.com|wordpress\.com|typepad\.com|tumblr\.com|xanga\.com"
        r"|diaryland\.com|deviantart\.com|posterous\.com|over-blog\.com|canalblog\.com"
        r"|narod\.ru|free\.fr)",
        "host",
        "personal",
    ),
)

# Subdomains of a LiveJournal-style site that serve the site, not a journal.
JOURNAL_SERVICE_LABELS: frozenset[str] = frozenset(
    {"files", "l-stat", "l-userpic", "m", "pics", "stat", "status", "userpic"}
)
# Path words that name a journal in a LiveJournal-style address, and whether it
# is a group (a community, or a feed copied from elsewhere) rather than a person.
_JOURNAL_PATH_WORDS: Mapping[str, bool] = {"users": False, "community": True, "syndicated": True}

# GeoCities neighbourhoods: a first folder with one of these names and no
# numeric address is the neighbourhood's own page, not a member's vanity name.
GEOCITIES_NEIGHBOURHOODS: frozenset[str] = frozenset(
    name.lower()
    for name in (
        "Area51 Athens Augusta Baja BourbonStreet Broadway CapeCanaveral CapitolHill"
        " CollegePark Colosseum EnchantedForest Eureka FashionAvenue Heartland Hollywood"
        " HotSprings MadisonAvenue MotorCity NapaValley Nashville Paris Pentagon Petsburgh"
        " Pipeline RainForest ResearchTriangle SiliconValley SoHo SouthBeach SunsetStrip"
        " TelevisionCity TheTropics TimesSquare Tokyo Vienna WallStreet Wellesley"
        " WestHollywood Yosemite"
    ).split()
)

# Directory listings (DMOZ-style paths on a card) that name a kind. One folder
# name per entry, compared without regard to case; within one path the deepest
# matching folder wins.
DIRECTORY_HINTS: Mapping[str, str] = {
    "news": "media",
    "news_and_media": "media",
    "newspapers": "media",
    "magazines_and_e-zines": "media",
    "business": "organisation",
    "companies": "organisation",
    "organizations": "organisation",
    "government": "organisation",
    "colleges_and_universities": "organisation",
    "personal_homepages": "personal",
    "personal_pages": "personal",
}

_COMPILED_RULES: tuple[tuple[PlatformRule, re.Pattern[str]], ...] = tuple(
    (rule, re.compile(rule.host)) for rule in PLATFORM_RULES
)
_WWW_RE = re.compile(r"^www[0-9]*\.(?=[^.]+\.)")
_NAME_RE = re.compile(r"^[a-z0-9_-]+$")
_DIGITS_RE = re.compile(r"^[0-9]+$")
_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.IGNORECASE)


@dataclass(frozen=True)
class _Voice:
    key: str
    kind: str


# ------------------------------------------------------------------ reading a URL


def _host(url: object) -> str:
    if not isinstance(url, str):
        raise ValueError(f"url must be a string, got {type(url).__name__}")
    host = host_of(url)
    if not host:
        raise ValueError(f"no host in {url!r}")
    return _WWW_RE.sub("", host)


def _folders(url: str) -> list[str]:
    """The folders of the URL's path, decoded and lower-cased; a final file name is left out.

    ``/a/b/`` and ``/a/b`` both give ``["a", "b"]``; ``/a/b.html`` gives
    ``["a"]``. A last segment counts as a folder when it has no dot.
    """
    text = re.sub(r"[\t\r\n]", "", url).strip()
    match = _SCHEME_RE.match(text)
    if match:
        text = text[match.end() :]
    elif text.startswith("//"):
        text = text[2:]
    text = re.split(r"[?#]", text, maxsplit=1)[0]
    slash = text.find("/")
    if slash == -1:
        return []
    raw = text[slash + 1 :].split("/")
    folders: list[str] = []
    for index, segment in enumerate(raw):
        name = unquote(segment, errors="replace").strip().lower()
        if name in ("", "."):
            continue
        if name == "..":
            if folders:
                folders.pop()
            continue
        if index == len(raw) - 1 and "." in name:
            continue  # a file name
        folders.append(name)
    return folders


def _journal(match: re.Match[str], folders: list[str]) -> _Voice | None:
    sub, family = match["sub"], match["family"]
    group = False
    name: str | None = None
    if sub is None:
        if len(folders) >= 2 and folders[0] in _JOURNAL_PATH_WORDS:
            name, group = folders[1], _JOURNAL_PATH_WORDS[folders[0]]
        elif folders and folders[0].startswith("~"):
            name = folders[0][1:]
    elif sub in _JOURNAL_PATH_WORDS:
        if folders:
            name, group = folders[0].removeprefix("~"), _JOURNAL_PATH_WORDS[sub]
    elif sub not in JOURNAL_SERVICE_LABELS:
        name = sub
    if not name or not _NAME_RE.match(name):
        return None
    return _Voice(f"{name.replace('_', '-')}.{family}", "unknown" if group else "personal")


def _address(host: str, folders: list[str]) -> str | None:
    for index, folder in enumerate(folders[:3]):
        if _DIGITS_RE.match(folder):
            return f"{host}/{'/'.join(folders[: index + 1])}"
    if folders and folders[0] not in GEOCITIES_NEIGHBOURHOODS:
        return f"{host}/{folders[0]}"
    return None


def _google_site(host: str, folders: list[str]) -> str | None:
    if len(folders) >= 2 and folders[0] in ("site", "view"):
        return f"{host}/{folders[0]}/{folders[1]}"
    if len(folders) >= 3 and folders[0] == "a":
        return f"{host}/a/{folders[1]}/{folders[2]}"
    return None


def _member(
    rule: PlatformRule, match: re.Match[str], host: str, folders: list[str]
) -> _Voice | None:
    """The member a platform address names, or None for a page of the platform itself."""
    if rule.member == "journal":
        return _journal(match, folders)
    key: str | None
    if rule.member == "blogspot":
        key = f"{match['name']}.blogspot.com"
    elif rule.member == "first_folder":
        name = folders[0].removeprefix("~") if folders else ""
        key = f"{host}/{name}" if name else None
    elif rule.member == "address":
        key = _address(host, folders)
    elif rule.member == "two_folders":
        key = f"{host}/{folders[0]}/{folders[1]}" if len(folders) >= 2 else None
    elif rule.member == "google_site":
        key = _google_site(host, folders)
    elif rule.member == "host":
        key = host
    else:  # a typo in the table must fail loudly, not quietly merge voices
        raise ValueError(f"unknown member form {rule.member!r} in rule {rule.platform!r}")
    return None if key is None else _Voice(key, rule.kind)


def _read_voice(url: object) -> _Voice:
    host = _host(url)
    folders = _folders(url)  # type: ignore[arg-type]  # _host checked it is a str
    for rule, pattern in _COMPILED_RULES:
        match = pattern.fullmatch(host)
        if match is None:
            continue
        member = _member(rule, match, host, folders)
        if member is not None:
            return member
        break
    if folders and folders[0].startswith("~") and len(folders[0]) > 1:
        return _Voice(f"{host}/{folders[0]}", "personal")
    return _Voice(host, "unknown")


# ----------------------------------------------------------------------- the API


def voice_key(url: str) -> str:
    """The key of the voice that speaks on ``url``: its host, or host plus member for shared hosts.

    The host is lower-cased, without port or leading ``www.`` (or ``www2.``).
    On a platform in ``PLATFORM_RULES`` the member's part of the address is
    added (``geocities.com/athens/1234``, ``members.example.net/name``), and
    every spelling of one member gives one key: the LiveJournal forms
    ``livejournal.com/users/NAME`` and ``NAME.livejournal.com`` both give
    ``NAME.livejournal.com``, and ``NAME.blogspot.co.uk`` gives
    ``NAME.blogspot.com``. A first folder ``~NAME`` on any other host gives
    ``host/~NAME``. Member parts are decoded and lower-cased. A page of the
    platform itself keys to its host. The key is a grouping label, not a URL.

    Raises ``ValueError`` when ``url`` is not a string or has no host.
    """
    return _read_voice(url).key


def _kind_from_directories(paths: object) -> str | None:
    if paths is None:
        return None
    if isinstance(paths, str) or not isinstance(paths, Iterable):
        raise ValueError("card dir_paths must be a list of directory paths")
    kinds: set[str] = set()
    for path in paths:
        if not isinstance(path, str):
            raise ValueError(f"a directory path must be a string, got {path!r}")
        found = None
        for folder in path.lower().split("/"):
            found = DIRECTORY_HINTS.get(folder.strip(), found)
        if found is not None:
            kinds.add(found)
    return kinds.pop() if len(kinds) == 1 else None


def _card_kind(card: object) -> str | None:
    if card is None:
        return None
    if not isinstance(card, Mapping):
        raise ValueError(f"a card must be a mapping, got {type(card).__name__}")
    explicit = card.get("voice_kind")
    if explicit is not None:
        if explicit not in VOICE_KINDS:
            raise ValueError(
                f"voice_kind must be one of {', '.join(VOICE_KINDS)}, got {explicit!r}"
            )
        if explicit != "unknown":
            return explicit
    return _kind_from_directories(card.get("dir_paths"))


def voice_kind(url: str, card: Mapping[str, Any] | None = None) -> str:
    """The kind of voice speaking on ``url``: one of ``VOICE_KINDS``; ``"unknown"`` when unsure.

    The first signal that says something decides:

    1. the card's own ``voice_kind``, when it is not ``"unknown"``;
    2. the card's ``dir_paths`` (DMOZ-style directory paths, see
       ``DIRECTORY_HINTS``), when every path that names a kind names the same
       one;
    3. the address: a member of a platform in ``PLATFORM_RULES`` gets the
       rule's kind (a LiveJournal community is a group, so ``"unknown"``), and
       a ``~NAME`` folder is ``"personal"``.

    Anything else, including a custom domain with no card, a platform's own
    pages and every top-level domain, is ``"unknown"``.

    Raises ``ValueError`` for a URL ``voice_key`` refuses, a card that is not a
    mapping, a card ``voice_kind`` outside ``VOICE_KINDS``, or ``dir_paths``
    that is not a list of strings.
    """
    found = _read_voice(url)
    from_card = _card_kind(card)
    if from_card is not None:
        return from_card
    return found.kind


def _flag(record: Mapping[str, Any], name: str) -> bool:
    value = record.get(name)
    if value is None:
        return False
    if isinstance(value, bool) or (isinstance(value, int) and value in (0, 1)):
        return bool(value)
    raise ValueError(f"{name} must be true or false, got {value!r}")


def visibility(
    record: Mapping[str, Any], mode: str, settings: Mapping[str, Any] | None = None
) -> tuple[str, str]:
    """What may be shown of a record: ``(visibility, reason)``, visibility one of ``VISIBILITIES``.

    ``record`` is a mapping. ``withdrawn=True`` means the author took the
    page down; ``withdrawal_source`` says how that is known, one of
    ``WITHDRAWAL_SOURCES`` (``"explicit"`` when missing or None: a doubt
    hides). ``closed=True`` means the host shut down. The voice's kind is
    ``record["voice_kind"]`` when present, else ``voice_kind(record["url"],
    record.get("card"))``, else ``"unknown"``.

    - A withdrawn personal voice is ``"hidden"`` in ``"shared"`` mode, always.
    - In ``"local"`` mode it is ``"hidden"`` too, unless
      ``settings["show_withdrawn_pointers"]`` is True; then it is
      ``"pointer_only"`` (the address and dates, no quote or copy).
    - A closed host is never a withdrawal by itself: ``closed=True`` without
      ``withdrawn`` is visible, and a withdrawal inferred from absence
      (``withdrawal_source="inferred"``) does not count on a closed host,
      because every page of a closed host is gone. An explicit withdrawal
      counts whether or not the host later closed.
    - A withdrawn voice of any other kind is not hidden.
    - Everything else is ``"visible"``.

    ``reason`` is ``WITHDRAWN_REASON`` for ``"hidden"`` and
    ``"pointer_only"``, and ``""`` for ``"visible"``.

    Raises ``ValueError`` for a record or settings that are not mappings, a
    mode outside ``config.MODES``, a ``withdrawn`` or ``closed`` that is not a
    boolean (or 0/1), a ``withdrawal_source`` outside ``WITHDRAWAL_SOURCES``,
    a ``show_withdrawn_pointers`` that is not a boolean, a ``voice_kind``
    outside ``VOICE_KINDS``, or a URL ``voice_key`` refuses.
    """
    if not isinstance(record, Mapping):
        raise ValueError(f"record must be a mapping, got {type(record).__name__}")
    if mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}, got {mode!r}")
    show_pointers = False
    if settings is not None:
        if not isinstance(settings, Mapping):
            raise ValueError(f"settings must be a mapping, got {type(settings).__name__}")
        show_pointers = settings.get("show_withdrawn_pointers", False)
        if not isinstance(show_pointers, bool):
            raise ValueError(
                f"show_withdrawn_pointers must be true or false, got {show_pointers!r}"
            )
    kind = record.get("voice_kind")
    if kind is not None and kind not in VOICE_KINDS:
        raise ValueError(f"voice_kind must be one of {', '.join(VOICE_KINDS)}, got {kind!r}")
    withdrawn = _flag(record, "withdrawn")
    closed = _flag(record, "closed")
    source = record.get("withdrawal_source")
    if source is None:
        source = "explicit"
    if source not in WITHDRAWAL_SOURCES:
        raise ValueError(
            f"withdrawal_source must be one of {', '.join(WITHDRAWAL_SOURCES)}, got {source!r}"
        )
    if not withdrawn or (closed and source == "inferred"):
        return "visible", ""
    if kind is None:
        url = record.get("url")
        kind = "unknown" if url is None else voice_kind(url, record.get("card"))
    if kind != "personal":
        return "visible", ""
    if mode == "local" and show_pointers:
        return "pointer_only", WITHDRAWN_REASON
    return "hidden", WITHDRAWN_REASON
