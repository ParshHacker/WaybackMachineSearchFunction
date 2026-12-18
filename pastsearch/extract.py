"""Turn one HTML page into what pastsearch stores and ranks.

``extract`` gives the clean text and title (trafilatura), the dateline, meaning
the day the page says it was written (htmldate), the outlinks and the blogroll
links the snowball worker follows, a declared or guessed language, a word count
and the page's link density. ``decode_html`` turns raw bytes into text the way a
browser of the time would have, and ``looks_parked`` spots the parked or
for-sale page that often stands where a dead blog used to be.

Two hooks let other modules read the tree this module parses, without a second
parse: ``extract(..., on_tree=...)`` hands the parsed page to a callback (media
extraction uses it), and ``boilerplate_regions`` says which part of a page each
element sits in (the licence detector uses it). ``EXTRACT_VERSION`` names this
version of the extraction; text stored under another version is read again.

Every function here is total: old web pages are full of broken markup, wrong
charsets and binary junk, so bad input gives empty results, never an exception.
Nothing here touches the network. trafilatura and htmldate are only ever given
a parsed tree, because htmldate downloads any string that looks like a URL.
"""

from __future__ import annotations

import codecs
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urldefrag, urljoin, urlsplit

import htmldate
import trafilatura
from lxml import etree
from lxml import html as lxml_html

from pastsearch.util import (
    ARCHIVE_HOSTS,
    end_of_day,
    host_matches,
    host_of,
    now_utc,
    parse_date,
    same_site,
    unwrap_archive_url,
    url_key,
)

__all__ = [
    "EXTRACT_VERSION",
    "REGIONS",
    "UNKNOWN_REGION",
    "Extracted",
    "boilerplate_regions",
    "decode_html",
    "extract",
    "looks_parked",
]

log = logging.getLogger("pastsearch")

# The version of the text extraction. Raise it whenever the same page would give
# another text, title or dateline; compare.py reads a stored capture again when
# it was extracted under another version. Version 1 is the only one so far, so
# every stored text was made by it; the store must record the version per page
# from the day it is raised.
EXTRACT_VERSION = "pastsearch-extract/1"


@dataclass
class Extracted:
    """What one page yields.

    ``dateline`` is the day the page says it was written, as ``YYYY-MM-DD``, or
    None when the page does not say; it is never later than the capture.
    ``outlinks`` are every followable link on the page; ``blogroll`` is the part
    of them that sits in a sidebar or link list and points to another site.
    ``link_density`` is the share of the page's visible text (boilerplate
    included) that is link text, from 0 to 1.
    """

    title: str | None = None
    text: str = ""
    dateline: str | None = None
    outlinks: list[str] = field(default_factory=list)
    blogroll: list[str] = field(default_factory=list)
    lang: str | None = None
    n_words: int = 0
    link_density: float = 0.0


# ------------------------------------------------------------------- decoding

# Labels that mean another encoding on the web than they do in Python. Pages
# labelled ISO-8859-1 or ASCII were in practice written in windows-1252 (curly
# quotes in 0x91-0x94), and browsers have always read them that way; the same
# goes for the old East Asian labels and their Windows supersets.
# Source: the WHATWG Encoding Standard.
_CHARSET_ALIASES: dict[str, str] = {
    **dict.fromkeys(
        (
            "ascii",
            "us-ascii",
            "ansi_x3.4-1968",
            "iso-8859-1",
            "iso8859-1",
            "iso_8859-1",
            "iso-ir-100",
            "latin1",
            "latin-1",
            "l1",
            "cp819",
            "ibm819",
            "csisolatin1",
            "x-cp1252",
        ),
        "cp1252",
    ),
    **dict.fromkeys(("iso-8859-9", "iso8859-9", "iso_8859-9", "latin5", "l5"), "cp1254"),
    **dict.fromkeys(("tis-620", "iso-8859-11"), "cp874"),
    **dict.fromkeys(("gb2312", "gbk", "x-gbk", "gb_2312-80", "csgb2312", "chinese"), "gb18030"),
    **dict.fromkeys(
        ("shift_jis", "shift-jis", "sjis", "x-sjis", "ms_kanji", "windows-31j", "csshiftjis"),
        "cp932",
    ),
    **dict.fromkeys(("euc-kr", "ks_c_5601-1987", "korean", "windows-949"), "cp949"),
    **dict.fromkeys(("big5", "big5-hkscs", "x-x-big5", "cn-big5"), "big5hkscs"),
    **dict.fromkeys(("unicode-1-1-utf-8", "unicode11utf8", "unicode20utf8"), "utf-8"),
}
# Never decode with these: UTF-7 can smuggle markup past a reader, and mbcs/oem
# exist only on Windows, so a page would decode differently on the server.
_REFUSED_CODECS = frozenset({"utf-7", "mbcs", "oem", "x-user-defined", "replacement"})

_HEADER_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?\s*([^\"';,\s]+)", re.IGNORECASE)
_META_CHARSET_RE = re.compile(
    rb"<meta\b[^>]*?\bcharset\s*=\s*[\"']?\s*([a-z0-9][a-z0-9._:\-]*)", re.IGNORECASE
)
# Where to look for a <meta> charset; old pages often put it after long scripts.
_META_SCAN_BYTES = 16384


def _codec(label: str | bytes | None, *, from_meta: bool = False) -> str | None:
    """The Python codec for a charset label, or None when it is unknown or refused."""
    if isinstance(label, bytes):
        label = label.decode("ascii", "ignore")
    if not label:
        return None
    name = label.strip().strip("\"'").strip().lower()
    name = _CHARSET_ALIASES.get(name, name)
    if not name or name in _REFUSED_CODECS:
        return None
    try:
        name = codecs.lookup(name).name
        # LookupError for bytes-to-bytes codecs such as "hex" or "zlib". Not on b"":
        # Python returns '' for empty input without looking at the codec.
        b"a".decode(name, "replace")
    except (LookupError, ValueError):
        return None
    if name in _REFUSED_CODECS:
        return None
    if from_meta and name.startswith(("utf-16", "utf-32")):
        # A <meta> we could read as ASCII cannot be in UTF-16; browsers use UTF-8.
        return "utf-8"
    return name


def decode_html(raw: bytes, content_type: str | None = None) -> str:
    """Decode a page's bytes: the HTTP charset, then a ``<meta>`` charset, then UTF-8.

    A byte-order mark wins over both, as it does in every browser. Labels are
    read as browsers read them (``ISO-8859-1`` means windows-1252); an unknown
    label is skipped. Bytes that do not fit the encoding become U+FFFD, so the
    call never fails.
    """
    if isinstance(raw, str):
        return raw.removeprefix("\ufeff")
    if not raw:
        return ""
    data = bytes(raw)
    if data.startswith(codecs.BOM_UTF8):
        return data[len(codecs.BOM_UTF8) :].decode("utf-8", "replace")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", "replace")

    codec = None
    if content_type:
        found = _HEADER_CHARSET_RE.search(content_type)
        codec = _codec(found.group(1)) if found else None
    if codec is None:
        found = _META_CHARSET_RE.search(data[:_META_SCAN_BYTES])
        codec = _codec(found.group(1), from_meta=True) if found else None
    text = data.decode(codec or "utf-8", "replace")
    return text.removeprefix("\ufeff")


# ------------------------------------------------------------------ the parse

# C0 controls (but not tab, newline, carriage return): libxml2 refuses them and
# browsers never show them.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WS_RE = re.compile(r"\s+")
# Elements whose whitespace is meaningful, and elements whose text nobody sees.
_KEEP_WHITESPACE = frozenset({"pre", "textarea", "listing", "plaintext", "xmp", "script", "style"})
_INVISIBLE = frozenset({"head", "title", "script", "style", "noscript", "template"})


def _parse(markup: str) -> Any | None:
    """The document as an lxml tree (comments dropped), or None when there is no document."""
    # A parser per call: lxml parsers must not be shared between threads.
    parser = lxml_html.HTMLParser(encoding="utf-8", remove_comments=True, remove_pis=True)
    try:
        return lxml_html.document_fromstring(markup.encode("utf-8", "replace"), parser=parser)
    except (etree.LxmlError, ValueError):
        return None


def _tag(el: Any) -> str:
    """The tag name, or '' for comments, processing instructions and entities."""
    return el.tag if isinstance(el.tag, str) else ""


def _visible_chars(text: str | None) -> int:
    return len(_WS_RE.sub("", text)) if text else 0


def _prepare(root: Any) -> tuple[int, int]:
    """Collapse runs of whitespace the way a browser does; count visible and link characters.

    The whitespace is collapsed in place so that trafilatura's line breaks
    mark blocks only, not the line ends of the HTML source.
    """
    keep = invisible = in_link = 0
    visible = linked = 0
    for event, el in etree.iterwalk(root, events=("start", "end")):
        tag = _tag(el)
        is_link = tag == "a" and el.get("href") is not None
        if event == "start":
            keep += tag in _KEEP_WHITESPACE
            invisible += tag in _INVISIBLE
            in_link += is_link
            if tag and el.text:
                if not keep:
                    el.text = _WS_RE.sub(" ", el.text)
                if not invisible:
                    chars = _visible_chars(el.text)
                    visible += chars
                    linked += chars if in_link else 0
        else:
            keep -= tag in _KEEP_WHITESPACE
            invisible -= tag in _INVISIBLE
            in_link -= is_link
            if el.tail and el is not root:
                if not keep:
                    el.tail = _WS_RE.sub(" ", el.tail)
                if not invisible:
                    chars = _visible_chars(el.tail)
                    visible += chars
                    linked += chars if in_link else 0
    return visible, linked


def _page_title(root: Any) -> str | None:
    el = root.find("head/title")
    if el is None:
        el = root.find(".//title")
    if el is None:
        return None
    return _one_line(el.text_content()) or None


def _one_line(text: str | None, limit: int = 500) -> str:
    return " ".join((text or "").split())[:limit].strip()


def _clean_text(text: str | None) -> str:
    """One block per line, runs of whitespace collapsed, no empty lines."""
    lines = (" ".join(line.split()) for line in (text or "").splitlines())
    return "\n".join(line for line in lines if line)


# --------------------------------------------------------------- trafilatura

# include_links makes trafilatura write links as Markdown, [anchor](url). The
# stored text keeps the anchor and drops the address: addresses are kept as
# outlinks, and in the full-text index they would only add noise.
_MD_LINK_RE = re.compile(r"\[([^\[\]]*)\]\([^()\s]*(?:\([^()\s]*\)[^()\s]*)*\)")


def _trafilatura(root: Any, url: str) -> tuple[str | None, str]:
    """(title, text) from trafilatura; text is '' when it finds no main content."""
    try:
        out = trafilatura.extract(
            root,
            url=url or None,
            output_format="json",
            include_links=True,
            # Comments are left out: they can be written years after the post,
            # and the stored text is dated by the post's dateline (brief rule 4).
            include_comments=False,
            with_metadata=True,
            # trafilatura looks for a date as part of its metadata; the dateline
            # is found separately below, so keep this pass cheap.
            date_extraction_params={"extensive_search": False, "original_date": True},
        )
        data = json.loads(out) if out else {}
    except Exception:  # third-party heuristics on hostile markup: never fatal
        return None, ""
    if not isinstance(data, dict):
        return None, ""
    title = data.get("title")
    title = (_one_line(title) or None) if isinstance(title, str) else None
    value = data.get("text")
    text = _clean_text(_MD_LINK_RE.sub(r"\1", value)) if isinstance(value, str) else ""
    return title, text


def _choose_title(found: str | None, page_title: str | None) -> str | None:
    """trafilatura's title, unless it is only a piece of the page's own <title>.

    On blogs of the era the single <h1> is the blog's name, which trafilatura
    takes as the title of every post. The <title> element names both the post
    and the blog, so it is kept whenever trafilatura's pick is a part of it.
    """
    if found and page_title and found.casefold() in page_title.casefold():
        return page_title
    return found or page_title


# ------------------------------------------------------- stdlib text fallback

_BLOCK_TAGS = frozenset(
    "address article aside blockquote br dd div dl dt fieldset figcaption figure footer form "
    "h1 h2 h3 h4 h5 h6 header hr li main nav ol p pre section table td th tr ul".split()
)


class _TextParser(HTMLParser):
    """Visible text and <title> of any markup, however broken: the fallback reader."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title_parts: list[str] = []
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag == "title":
            self._in_title = False
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            (self.title_parts if self._in_title else self.parts).append(data)


def _html_to_text(markup: str) -> tuple[str | None, str]:
    """(title, text) with the standard library's forgiving parser."""
    parser = _TextParser()
    try:
        parser.feed(markup)
        parser.close()
    except Exception:  # keep whatever was read before the parser gave up
        pass
    if parser._in_title:  # an unclosed <title> swallowed the page
        return None, _clean_text("".join(parser.title_parts + parser.parts))
    title = _one_line("".join(parser.title_parts)) or None
    return title, _clean_text(" ".join(parser.parts))


# ------------------------------------------------------------------ dateline


def _dateline(root: Any, url: str, capture_ts: str | None) -> str | None:
    """The day the page says it was written, never later than its capture; else None."""
    capture = parse_date(capture_ts) if capture_ts else None
    now = now_utc()
    if capture is not None and capture > now:
        capture = now  # a capture from the future is bad data, not a licence
    # extensive_search=False: htmldate's default (True) falls back to the earliest
    # date or bare year anywhere in the body ("Back in 1998 I had ..."), which is
    # not when the page was written. Only structured dates and URL patterns count.
    options: dict[str, Any] = {"original_date": True, "extensive_search": False}
    if url:
        options["url"] = url  # used for date patterns in the path, never fetched
    bound = end_of_day(capture) if capture is not None else None
    if bound is not None:
        # A page can have been written on the day it was crawled, not after.
        # htmldate compares naive datetimes.
        options["max_date"] = bound.replace(tzinfo=None)
    try:
        found = htmldate.find_date(root, **options)
    except Exception:  # third-party heuristics on hostile markup: never fatal
        return None
    day = parse_date(found) if isinstance(found, str) else None
    if day is None or (bound is not None and day > bound):
        return None
    return f"{day.year:04d}-{day.month:02d}-{day.day:02d}"


# --------------------------------------------------------------------- links

_HREF_STRIP_RE = re.compile(r"[\t\r\n]")
_MAX_URL_CHARS = 2048
_BLOGROLL_RE = re.compile(r"blogroll|sidebar|links|friends", re.IGNORECASE)
# Class names that say a layout has (or lacks) a sidebar rather than being one.
_LAYOUT_FLAG_RE = re.compile(r"(?:no|has|with|without|hide|show)[-_]", re.IGNORECASE)


def _absolute(raw: str | None, base: str) -> str | None:
    """An absolute http(s) URL without its fragment, or None for anything else.

    A link into an archive's replay (``/web/<ts>/<url>``, absolute or relative)
    is unwrapped to the address it replays; a link that still points at an
    archive after that (its home page, a search) is dropped, because it is not
    a site of the period and must never reach the frontier as a live URL.
    """
    if not raw:
        return None
    href = _HREF_STRIP_RE.sub("", raw).strip()
    if not href or len(href) > _MAX_URL_CHARS:
        return None
    try:
        link = urldefrag(urljoin(base, href))[0]
        parts = urlsplit(link)
    except ValueError:  # e.g. an unclosed IPv6 bracket
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc or not host_of(link):
        return None
    link = unwrap_archive_url(link)
    if host_matches(link, ARCHIVE_HOSTS):
        return None
    return link


# id or class tokens of the main content: "post", "entry-content", "post-412",
# "hentry", "content", "main-wrapper". "widget-content" or "sidebar-content" are not.
_MAIN_CONTENT_RE = re.compile(
    r"^(?:post|posts|entry|entries|hentry|content|main|article)"
    r"(?:[-_](?:body|content|text|inner|outer|area|wrap|wrapper|main|[0-9]+))?$",
    re.IGNORECASE,
)


def _holds_main_content(el: Any) -> bool:
    """True when the element contains the page's main content (an article, a post)."""
    for inner in el.iterdescendants():
        if _tag(inner) in ("article", "main"):
            return True
        names = f"{inner.get('id') or ''} {inner.get('class') or ''}".split()
        if any(_MAIN_CONTENT_RE.match(n) for n in names):
            return True
    return False


def _in_link_list(el: Any, wrappers: dict[Any, bool]) -> bool:
    """True when an element up the tree (below <body>) is a sidebar, blogroll or link list.

    A layout wrapper named after its sidebar ("content-sidebar-wrap",
    "layout-with-sidebar") holds the post as well, so an ancestor that contains
    the main content does not count. ``wrappers`` caches that check per element.
    """
    for ancestor in el.iterancestors():
        if _tag(ancestor) in ("body", "html"):
            return False
        names = f"{ancestor.get('id') or ''} {ancestor.get('class') or ''}".split()
        if any(_BLOGROLL_RE.search(n) and not _LAYOUT_FLAG_RE.match(n) for n in names):
            if ancestor not in wrappers:
                wrappers[ancestor] = _holds_main_content(ancestor)
            if not wrappers[ancestor]:
                return True
    return False


def _links(root: Any, url: str) -> tuple[list[str], list[str]]:
    """(outlinks, blogroll), each de-duplicated by url_key in page order."""
    base = url
    base_el = root.find(".//base[@href]")
    if base_el is not None:
        joined = _absolute(base_el.get("href"), url)
        base = joined or base
    own = url_key(url)
    wrappers: dict[Any, bool] = {}
    outlinks: list[str] = []
    blogroll: list[str] = []
    seen_out: set[str] = set()
    seen_roll: set[str] = set()
    # <frame src> counts too: on a framed site of the 1990s the frames hold all the content.
    for el in root.iter("a", "area", "frame"):
        link = _absolute(el.get("src" if el.tag == "frame" else "href"), base)
        if link is None:
            continue
        key = url_key(link) or link
        if own and key == own:  # "#comments" and the like: the page itself
            continue
        if key not in seen_out:
            seen_out.add(key)
            outlinks.append(link)
        if key not in seen_roll and not same_site(link, url) and _in_link_list(el, wrappers):
            seen_roll.add(key)
            blogroll.append(link)
    return outlinks, blogroll


# ------------------------------------------------------------------ language

_LANG_RE = re.compile(r"^[a-z]{2,3}$")
_WORD_RE = re.compile(r"[a-z']+")
# Common English words that are not also common words of the other big
# languages of the old web ("a", "in", "die" and the like are left out).
_ENGLISH_WORDS = frozenset(
    "the and of to is that it was for with as on be at by this had not are but from they you "
    "have were which we there an been has their would what will when if can my his her our".split()
)


def _declared_lang(root: Any) -> str | None:
    candidates = [root.get("lang"), root.get("xml:lang")]
    for meta in root.iter("meta"):
        if (meta.get("http-equiv") or "").lower() == "content-language":
            candidates.append(meta.get("content"))
    for value in candidates:
        if value:
            code = re.split(r"[-_,;\s]", value.strip().lower(), maxsplit=1)[0]
            if _LANG_RE.match(code):
                return code
    return None


def _guess_lang(text: str) -> str | None:
    """'en' when enough of the words are common English words; None when unsure."""
    words = _WORD_RE.findall(text.lower())
    if len(words) >= 20 and sum(w in _ENGLISH_WORDS for w in words) >= 0.15 * len(words):
        return "en"
    return None


# -------------------------------------------------------------------- regions

# The parts of a page boilerplate_regions tells apart (the same names as
# openexport.detect.REGIONS), and what it gives an element it cannot place.
REGIONS: tuple[str, ...] = ("head", "main", "footer", "sidebar", "header")
UNKNOWN_REGION = "unknown"

_FOOTER_WORDS = ("footer", "copyright", "colophon", "legal", "siteinfo")
_SIDEBAR_WORDS = ("sidebar", "nav", "blogroll")
_HEADER_WORDS = ("header", "masthead")
_MAIN_TOKENS = frozenset({"main", "content", "article", "post", "entry", "story"})
_TOKEN_SPLIT_RE = re.compile(r"[\W_]+")


def _marked_region(el: Any) -> str | None:
    """The region an element's own tag, role, id or class names; None when it names none."""
    tag = _tag(el).lower()
    if tag == "head":
        return "head"
    if tag in ("html", "body"):
        return None
    ident = f"{el.get('id') or ''} {el.get('class') or ''}".casefold()
    if tag == "footer" or any(word in ident for word in _FOOTER_WORDS):
        return "footer"
    if tag in ("aside", "nav") or any(word in ident for word in _SIDEBAR_WORDS):
        return "sidebar"
    if tag == "header" or any(word in ident for word in _HEADER_WORDS):
        return "header"
    names = ident.split()
    tokens = {token for token in _TOKEN_SPLIT_RE.split(ident) if token}
    if (
        tag in ("main", "article")
        or (el.get("role") or "").strip().casefold() == "main"
        or tokens & _MAIN_TOKENS
        or any(_MAIN_CONTENT_RE.match(name) for name in names)
    ):
        return "main"
    return None


def boilerplate_regions(root: Any) -> dict[Any, str]:
    """The region of every element of a parsed page: a value of ``REGIONS`` or ``UNKNOWN_REGION``.

    ``root`` is an lxml element, as ``extract`` hands to ``on_tree``. The
    result maps each element under it (``root`` included) to:

    - ``"head"``: ``<head>`` and everything in it;
    - ``"footer"``: ``<footer>`` and an element whose id or class holds
      "footer", "copyright", "colophon", "legal" or "siteinfo";
    - ``"sidebar"``: ``<aside>``, ``<nav>`` and an id or class holding
      "sidebar", "nav" or "blogroll";
    - ``"header"``: ``<header>`` and an id or class holding "header" or
      "masthead";
    - ``"main"``: ``<main>``, ``<article>``, ``role="main"``, and an id or class
      that names the main content ("post", "entry-content", "main", "story").

    The nearest marked ancestor (or the element itself) decides, and an element
    that matches two takes the first of footer, sidebar, header, main. Marks on
    ``<html>`` and ``<body>`` are ignored.

    What no mark covers depends on the page. When the page marks a main part
    anywhere, the rest of its body is ``UNKNOWN_REGION``: the page said where
    its content is, and this is not it. When the page marks no main part (the
    table layouts of the old web), what is left of the body once the marked
    footer, sidebar and header are taken away is ``"main"``. ``<html>`` and
    ``<body>`` themselves are always ``UNKNOWN_REGION``.

    A value that is not a parsed element gives ``{}``; this function does not
    raise.
    """
    if not isinstance(getattr(root, "tag", None), str) or not hasattr(root, "iterchildren"):
        return {}
    regions: dict[Any, str | None] = {}
    marks_main = False
    stack: list[tuple[Any, str | None]] = [(root, None)]
    while stack:
        el, inherited = stack.pop()
        if not isinstance(el.tag, str):
            continue
        region = "head" if inherited == "head" else (_marked_region(el) or inherited)
        marks_main = marks_main or region == "main"
        regions[el] = region
        stack.extend((child, region) for child in el.iterchildren())
    rest = UNKNOWN_REGION if marks_main else "main"
    return {
        el: region or (UNKNOWN_REGION if _tag(el).lower() in ("html", "body") else rest)
        for el, region in regions.items()
    }


# ------------------------------------------------------------------- extract


def extract(
    html: bytes | str,
    url: str,
    capture_ts: str | None = None,
    *,
    on_tree: Callable[[Any, str], object] | None = None,
) -> Extracted:
    """Read one page: title, clean text, dateline, outlinks, blogroll, language, counts.

    ``html`` may be bytes (decoded with ``decode_html``; callers that have the
    HTTP ``Content-Type`` should decode first and pass the text) or text.
    ``url`` is the page's original address, used to resolve relative links and
    to read dates in the path; it is never fetched. ``capture_ts`` is when the
    page was crawled, in any form ``parse_date`` reads; a dateline after that
    day is impossible and is dropped. Without a capture the dateline is still
    only what the page says, never today's date.

    The text is trafilatura's main content without the comments (a comment may
    be written years after the post, and the text is dated by the post), or,
    when trafilatura finds nothing, the visible text read by the standard
    library's parser. Empty or garbage
    input gives an empty ``Extracted``; this function does not raise.

    ``on_tree``, when given, is called once as ``on_tree(root, page_url)`` with
    the parsed lxml tree this function reads and the page's own address (a
    replay link already unwrapped), before the text is extracted; it is how
    ``media_extract.extract_media`` and ``boilerplate_regions`` see the page
    without a second parse. It must not change the tree. It is not called for
    a page with no document to parse. Whatever it raises is logged (the class
    of the error only) and extraction goes on: the result is the same with
    and without a callback.
    """
    if isinstance(html, (bytes, bytearray, memoryview)):
        markup = decode_html(bytes(html))
    elif isinstance(html, str):
        markup = html
    else:
        markup = ""
    markup = _CONTROL_RE.sub("", markup)
    # A page read from a replay link is the page it replays: links resolve against
    # the original address, and the replay's timestamp is not read as a date.
    url = unwrap_archive_url(url.strip()) if isinstance(url, str) else ""
    if not markup.strip():
        return Extracted()

    root = _parse(markup)
    if root is None:
        title, text = _html_to_text(markup)
        return Extracted(title=title, text=text, lang=_guess_lang(text), n_words=len(text.split()))

    visible, linked = _prepare(root)
    if on_tree is not None:
        try:
            on_tree(root, url)
        except Exception as exc:  # a reader of the tree must never cost the page
            log.warning("pastsearch: an on_tree callback failed (%s)", type(exc).__name__)
    outlinks, blogroll = _links(root, url)
    page_title = _page_title(root)
    found_title, text = _trafilatura(root, url)
    if not text:
        fallback_title, text = _html_to_text(markup)
        page_title = page_title or fallback_title
    return Extracted(
        title=_choose_title(found_title, page_title),
        text=text,
        dateline=_dateline(root, url, capture_ts),
        outlinks=outlinks,
        blogroll=blogroll,
        lang=_declared_lang(root) or _guess_lang(text),
        n_words=len(text.split()),
        link_density=round(min(1.0, linked / visible), 4) if visible else 0.0,
    )


# ------------------------------------------------------------- parked pages

_PARKED_STRONG_RE = re.compile(
    r"""
      \b(?:this|the)\s+domain(?:\s+name)?\s+(?:is|may\s+be|might\s+be|could\s+be)\s+for\s+sale\b
    | \bbuy\s+this\s+domain\b
    | \b(?:make\s+an?\s+offer|inquire|enquire)\s+(?:on|for|about)\s+(?:this|the)\s+domain\b
    | \b(?:web\s*page|page|site|domain(?:\s+name)?)\s+is\s+parked\b
    | \bparked\s+(?:for\s+)?free\b
    | \bthis\s+domain(?:\s+name)?\s+(?:has\s+)?expired\b
    | \bthis\s+domain\s+has\s+(?:recently\s+)?been\s+registered\b
    | \bfuture\s+home\s+of\b
    | \b(?:[a-z0-9-]++\.)++[a-z]{2,}\s+(?:is|may\s+be)\s+for\s+sale\b
    """,
    re.IGNORECASE | re.VERBOSE,
)
_PARKED_WEAK = ("related searches", "sponsored listings", "sponsored results", "top searches")
# Domain-parking and domain-sale services whose scripts or links fill parked pages.
_PARKING_SERVICE_RE = re.compile(
    r"(?<![\w-])(?:sedoparking\.com|sedo\.com|parkingcrew\.net|bodis\.com|above\.com|"
    r"hugedomains\.com|dan\.com|afternic\.com|undeveloped\.com|domainsponsor\.com|"
    r"parklogic\.com|cashparking\.com|namedrive\.com|skenzo\.com|trafficz\.com|smartname\.com|"
    r"parked\.com|dsparking\.com|ztomy\.com|domainmarket\.com|buydomains\.com|"
    r"parkingpanel\.com|domainparking\.\w+)",
    re.IGNORECASE,
)
_LOOKS_LIKE_HTML_RE = re.compile(r"<\s*(?:html|head|body|title|meta|div|p|a|script)\b", re.I)
_PARKED_MAX_WORDS = 500  # longer pages are real pages, whatever they say
_PARKED_SHORT_WORDS = 80
_PARKED_MAX_CHARS = 20000  # bounds the regex work on one-word junk


def looks_parked(text_or_html: str, url: str) -> bool:
    """True when a page looks like a parked or for-sale domain, not the site that was there.

    Conservative on purpose (a false alarm hides a real page, a miss only costs
    a fetch): signals are added up and one alone is never enough. A for-sale
    or parked phrase counts most, then a parking service's script or link,
    "related searches" style ad blocks, a very short page, and a <title> that is
    only the domain name. A page of more than 500 words is never parked.
    """
    if not isinstance(text_or_html, str) or not text_or_html.strip():
        return False
    raw = text_or_html
    title = None
    text = raw
    if _LOOKS_LIKE_HTML_RE.search(raw):
        title, text = _html_to_text(raw)
    words = text.split()
    if len(words) > _PARKED_MAX_WORDS:
        return False
    n_words = len(words)
    flat = " ".join(words)[:_PARKED_MAX_CHARS]

    strong = {m.group(0).lower() for m in _PARKED_STRONG_RE.finditer(flat)}
    score = 0
    if strong:
        score += 3 if len(strong) > 1 else 2
    if _PARKING_SERVICE_RE.search(raw):
        score += 2
    lowered = flat.lower()
    score += min(2, sum(phrase in lowered for phrase in _PARKED_WEAK))
    if n_words < _PARKED_SHORT_WORDS:
        score += 1
    host = host_of(url) if isinstance(url, str) else ""
    if host and title and host_of(title) == host and " " not in title.strip():
        score += 1
    return score >= 3
