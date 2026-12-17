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
such pages as pointers. A voice of unknown kind withdrawn explicitly is hidden
the same way, because a doubt about the kind hides. A host that shut down (GeoCities in 2009) is not a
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
from urllib.parse import parse_qs, unquote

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
# 2: dotted member names, GeoCities vanity names and mirrors, routing folders,
# LiveJournal query addresses (Fable review truth-02 to truth-06).
VOICE_KEY_VERSION = "pastsearch-voice/2"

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
#   "first_folder" HOST/NAME (a leading "~" dropped, so ~NAME and NAME agree);
#                  a routing folder before the name (a leading "_" folder such
#                  as /_ht_a/, a one-letter shard such as /a/alice/) is
#                  skipped, and a service folder (/login, /cgi-bin) is no member.
#   "address"      GeoCities-style: the folders up to the first all-digit one
#                  within the first three (/Area/Suburb/1234), else a vanity
#                  /NAME that is not a neighbourhood's own folder. On
#                  geocities.com and its regional sites the numeric form is
#                  read only under a known neighbourhood, so a vanity member's
#                  numbered subfolder (/alice/2004/) stays /alice; the mirrors
#                  oocities and reocities key as geocities.com.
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
        " PicketFence Pipeline RainForest ResearchTriangle RodeoDrive SiliconValley SoHo"
        " SouthBeach SunsetStrip"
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

# A last path segment with one of these extensions is a file name; any other
# last segment, a dotted member name such as "~j.smith" or "alice.smith"
# included, is a folder.
_FILE_EXTENSIONS: frozenset[str] = frozenset(
    "html htm shtml shtm xhtml php php3 php4 phtml asp aspx cfm cgi pl jsp bml txt text"
    " xml rss rdf atom json pdf doc rtf ps gif jpg jpeg jpe png bmp ico svg webp tif tiff"
    " css js swf mid midi wav mp3 au ra ram ogg mov avi mpg mpeg mp4 wmv zip gz tgz tar exe".split()
)
# First folders on a members.* style host that serve the host, not a member.
_SERVICE_FOLDERS: frozenset[str] = frozenset(
    "login logout signin signup register cgi-bin cgi images img css js scripts static"
    " assets search help".split()
)
# GeoCities hosts whose numeric addresses sit under the neighbourhood table, and
# the mirrors that copied geocities.com paths (keyed as geocities.com).
_GEOCITIES_COM_RE = re.compile(
    r"(?:[a-z0-9-]+\.)?geocities\.com|oocities\.(?:org|com)|reocities\.com"
)
_GEOCITIES_MIRROR_RE = re.compile(r"oocities\.(?:org|com)|reocities\.com")
# LiveJournal-style pages that name the journal in the query (talkread.bml?journal=NAME).
_JOURNAL_QUERY_KEYS: tuple[str, ...] = ("journal", "user")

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
    ``["a"]``. A last segment is a file name only when it ends in a known file
    extension (``_FILE_EXTENSIONS``) and does not start with ``~``, so a
    dotted member name written without its trailing slash (``/~j.smith``,
    ``/alice.smith``) stays a folder.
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
        if index == len(raw) - 1 and _is_file_name(name):
            continue
        folders.append(name)
    return folders


def _is_file_name(name: str) -> bool:
    if name.startswith("~") or "." not in name:
        return False
    return name.rsplit(".", 1)[1] in _FILE_EXTENSIONS


def _query_journal(url: str) -> str | None:
    """The journal a ``.bml`` page names in its query (``talkread.bml?journal=NAME``), or None."""
    text = re.sub(r"[\t\r\n]", "", url).split("#", 1)[0]
    path, mark, query = text.partition("?")
    if not mark or not path.lower().endswith(".bml"):
        return None
    values = parse_qs(query, keep_blank_values=False, errors="replace")
    for key in _JOURNAL_QUERY_KEYS:
        found = values.get(key)
        if found:
            return found[0].strip().lower()
    return None


def _journal(match: re.Match[str], folders: list[str], url: str) -> _Voice | None:
    sub, family = match["sub"], match["family"]
    group = False
    name: str | None = None
    if sub is None:
        if len(folders) >= 2 and folders[0] in _JOURNAL_PATH_WORDS:
            name, group = folders[1], _JOURNAL_PATH_WORDS[folders[0]]
        elif folders and folders[0].startswith("~"):
            name = folders[0][1:]
        else:
            name = _query_journal(url)
    elif sub in _JOURNAL_PATH_WORDS:
        if folders:
            name, group = folders[0].removeprefix("~"), _JOURNAL_PATH_WORDS[sub]
    elif sub not in JOURNAL_SERVICE_LABELS:
        name = sub
    if not name or not _NAME_RE.match(name):
        return None
    return _Voice(f"{name.replace('_', '-')}.{family}", "unknown" if group else "personal")


def _address(host: str, folders: list[str]) -> str | None:
    if _GEOCITIES_COM_RE.fullmatch(host):
        # geocities.com, its regional sites and its mirrors: a numeric address
        # lives under a neighbourhood; any other first folder is a vanity name,
        # and nothing deeper (a year, a page number) enters the key.
        if _GEOCITIES_MIRROR_RE.fullmatch(host):
            host = "geocities.com"
        names = [folders[0].removeprefix("~"), *folders[1:]] if folders else []
        if not names or not names[0]:
            return None
        if names[0] not in GEOCITIES_NEIGHBOURHOODS:
            return f"{host}/{names[0]}"
        folders = names
    for index, folder in enumerate(folders[:3]):
        if _DIGITS_RE.match(folder):
            return f"{host}/{'/'.join(folders[: index + 1])}"
    if folders and folders[0] not in GEOCITIES_NEIGHBOURHOODS:
        return f"{host}/{folders[0]}"
    return None


def _first_folder_member(host: str, folders: list[str]) -> str | None:
    """HOST/NAME for a members.* style host, past routing folders; None for a service page."""
    names = [folder.removeprefix("~") for folder in folders]
    while len(names) >= 2 and (
        names[0].startswith("_") or (len(names[0]) == 1 and names[1].startswith(names[0]))
    ):
        names = names[1:]  # /_ht_a/NAME (AOL Hometown), /a/alice (a letter shard)
    if not names or not names[0] or names[0] in _SERVICE_FOLDERS:
        return None
    return f"{host}/{names[0]}"


def _google_site(host: str, folders: list[str]) -> str | None:
    if len(folders) >= 2 and folders[0] in ("site", "view"):
        return f"{host}/{folders[0]}/{folders[1]}"
    if len(folders) >= 3 and folders[0] == "a":
        return f"{host}/a/{folders[1]}/{folders[2]}"
    return None


def _member(
    rule: PlatformRule, match: re.Match[str], host: str, folders: list[str], url: str
) -> _Voice | None:
    """The member a platform address names, or None for a page of the platform itself."""
    if rule.member == "journal":
        return _journal(match, folders, url)
    key: str | None
    if rule.member == "blogspot":
        key = f"{match['name']}.blogspot.com"
    elif rule.member == "first_folder":
        key = _first_folder_member(host, folders)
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
        member = _member(rule, match, host, folders, url)  # type: ignore[arg-type]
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


def _card_kind(card: object, *, hints: bool = True) -> str | None:
    """The kind a card names: its own ``voice_kind``, else (``hints``) its directory paths."""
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
    paths = _kind_from_directories(card.get("dir_paths"))  # checked even when not used
    return paths if hints else None


def voice_kind(url: str, card: Mapping[str, Any] | None = None) -> str:
    """The kind of voice speaking on ``url``: one of ``VOICE_KINDS``; ``"unknown"`` when unsure.

    The first signal that says something decides:

    1. the card's own ``voice_kind``, when it is not ``"unknown"``;
    2. the card's ``dir_paths`` (DMOZ-style directory paths, see
       ``DIRECTORY_HINTS``), when every path that names a kind names the same
       one, but never against an address that says ``"personal"``: DMOZ
       filed fan and personal pages under topical folders such as
       ``News_and_Media`` or ``Business``, so only the card's own
       ``voice_kind`` can turn a platform member or a ``~NAME`` page into
       another kind;
    3. the address: a member of a platform in ``PLATFORM_RULES`` gets the
       rule's kind (a LiveJournal community is a group, so ``"unknown"``), and
       a ``~NAME`` folder is ``"personal"``.

    Anything else, including a custom domain with no card, a platform's own
    pages and every top-level domain, is ``"unknown"``. The kind belongs to
    the address, not to the voice key: the same LiveJournal key reached as
    ``NAME.livejournal.com`` (``"personal"``) and as a community address
    (``"unknown"``) may differ, so a caller that stores the kind stores it
    beside the address it was read from.

    Raises ``ValueError`` for a URL ``voice_key`` refuses, a card that is not a
    mapping, a card ``voice_kind`` outside ``VOICE_KINDS``, or ``dir_paths``
    that is not a list of strings.
    """
    found = _read_voice(url)
    from_card = _card_kind(card, hints=found.kind != "personal")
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
    ``record["voice_kind"]`` when present and not ``"unknown"``, else
    ``voice_kind(record["url"], record.get("card"))``, else ``"unknown"``.

    - A withdrawn personal voice is ``"hidden"`` in ``"shared"`` mode, always.
    - In ``"local"`` mode it is ``"hidden"`` too, unless
      ``settings["show_withdrawn_pointers"]`` is True; then it is
      ``"pointer_only"`` (the address and dates, no quote or copy).
    - An explicit withdrawal of a voice whose kind is ``"unknown"`` (every
      custom domain, a record with no address) is treated as personal: a
      doubt about the kind hides, as a doubt about the source does. Only a
      voice known to be an ``"organisation"`` or ``"media"`` stays visible.
      A withdrawal inferred from absence on a voice of unknown kind is not
      hidden, or every dead link would vanish.
    - A closed host is never a withdrawal by itself: ``closed=True`` without
      ``withdrawn`` is visible, and a withdrawal inferred from absence
      (``withdrawal_source="inferred"``) does not count on a closed host,
      because every page of a closed host is gone. An explicit withdrawal
      counts whether or not the host later closed.
    - A withdrawn organisation or media voice is not hidden.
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
    if kind is None or kind == "unknown":
        url = record.get("url")
        kind = "unknown" if url is None else voice_kind(url, record.get("card"))
    if kind != "personal" and not (kind == "unknown" and source == "explicit"):
        return "visible", ""
    if mode == "local" and show_pointers:
        return "pointer_only", WITHDRAWN_REASON
    return "hidden", WITHDRAWN_REASON
