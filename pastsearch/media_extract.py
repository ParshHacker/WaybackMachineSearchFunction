"""Media references on an old web page, with the words around each one.

``extract_media`` reads an HTML tree (the one ``extract.py`` parses, or raw
markup) and lists every use of an image, GIF, video, audio file or Flash movie
on the page: ``img``, ``input type=image``, ``background`` attributes, links to
media files, ``embed``, ``object`` with its ``param`` values, ``iframe`` on a
video platform, ``video``, ``audio`` and ``source``. Each use carries the text
a person would search it by: alt text, title attribute, caption or enclosing
block text, wrapping link text, the words of the file name, the nearest
preceding heading, and its size and place on the page.

Rules that matter downstream:

- Nothing here touches the network. Media bytes are never fetched.
  ``gif_frames`` only reads bytes a caller already holds (a GIF record inside a
  WARC that was ingested anyway).
- Replay links are unwrapped with ``util.unwrap_archive_url``. The archive's
  rewrite timestamp (``/web/<ts>im_/...``) is the page's capture, not the
  file's, so it is never recorded on a reference.
- A media URL that still points at a web archive after unwrapping (the replay
  toolbar's own images) is dropped, as ``extract.py`` drops such links.
- Spacer images are dropped. Every other use is kept, so the same file used
  twice gives two references.
- The kind comes from the file extension first, then from the element. A
  recognised video platform URL (YouTube, Vimeo, Dailymotion, Google Video) in
  a link, iframe, embed or object is a video unless its extension says
  otherwise (Google's ``googleplayer.swf`` stays "flash"), and every use of
  such a URL carries its platform and id. Inside ``video`` and ``audio``
  elements the element decides between video and audio, because extensions
  such as ``.ogg`` serve both.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Any
from urllib.parse import parse_qs, unquote, urldefrag, urljoin, urlsplit

from lxml import etree
from lxml import html as lxml_html

from pastsearch.util import ARCHIVE_HOSTS, host_matches, unwrap_archive_url

__all__ = [
    "MEDIA_EXTENSIONS",
    "MEDIA_KINDS",
    "SPACER_NAMES",
    "TEXT_LIMITS",
    "VIDEO_PLATFORMS",
    "MediaRef",
    "extract_media",
    "file_tokens",
    "gif_frames",
    "parse_video_id",
]

MEDIA_KINDS: tuple[str, ...] = ("image", "gif", "video", "audio", "flash")


def _extensions() -> dict[str, str]:
    table: dict[str, str] = {".gif": "gif", ".swf": "flash"}
    for ext in (".jpg", ".jpeg", ".png", ".bmp", ".webp", ".svg", ".ico", ".tif", ".tiff"):
        table[ext] = "image"
    for ext in (".mp4", ".webm", ".ogv", ".mov", ".avi", ".wmv", ".flv", ".mpg", ".mpeg"):
        table[ext] = "video"
    for ext in (".m4v", ".3gp", ".rm", ".rmvb", ".asf"):
        table[ext] = "video"
    for ext in (".mp3", ".wav", ".ogg", ".oga", ".m4a", ".aac", ".mid", ".midi", ".wma"):
        table[ext] = "audio"
    for ext in (".ra", ".ram", ".au", ".aiff", ".flac"):
        table[ext] = "audio"
    return table


MEDIA_EXTENSIONS: Mapping[str, str] = MappingProxyType(_extensions())
"""Lower-case file extension (with its dot) to media kind."""

SPACER_NAMES: frozenset[str] = frozenset(
    {"spacer", "blank", "pixel", "dot", "clear", "transparent", "1x1", "shim", "clearpixel"}
)
"""File stems (lower case, trailing digits removed) of layout images that carry no content."""

TEXT_LIMITS: Mapping[str, int] = MappingProxyType(
    {"alt": 300, "title_attr": 300, "caption": 300, "link_text": 300, "heading": 200}
)
"""The most characters kept for each context field of a MediaRef."""

VIDEO_PLATFORMS: tuple[str, ...] = ("youtube", "vimeo", "dailymotion", "googlevideo")
"""The platform names parse_video_id returns."""


@dataclass(frozen=True)
class MediaRef:
    """One use of a media file on a page, with the words around it.

    kind is one of MEDIA_KINDS. media_url is the absolute http(s) address of the
    file, unwrapped from any archive replay link and without a fragment.
    element is the tag name of the use ("img", "a", "embed", ...),
    "<tag>@background" for a background attribute, and "object" for an object
    and its param values. The text fields are None when empty and never longer
    than TEXT_LIMITS allows. width and height come from the element's
    attributes when they are plain integers. position is the 0-based order of
    this use among the uses kept on the page. platform and platform_id are set
    for a recognised video platform URL (see parse_video_id).

    Raises ValueError when kind is not one of MEDIA_KINDS, position is negative,
    or platform is set without platform_id (or the other way round).
    """

    kind: str
    media_url: str
    element: str
    alt: str | None
    title_attr: str | None
    caption: str | None
    link_text: str | None
    file_tokens: str
    heading: str | None
    width: int | None
    height: int | None
    position: int
    platform: str | None
    platform_id: str | None

    def __post_init__(self) -> None:
        if self.kind not in MEDIA_KINDS:
            raise ValueError(f"unknown media kind: {self.kind!r}")
        if not isinstance(self.position, int) or self.position < 0:
            raise ValueError("position must be a non-negative integer")
        if (self.platform is None) != (self.platform_id is None):
            raise ValueError("platform and platform_id are set together or not at all")
        if self.platform is not None and self.platform not in VIDEO_PLATFORMS:
            raise ValueError(f"unknown video platform: {self.platform!r}")

    def to_dict(self) -> dict[str, Any]:
        """Every field as a plain JSON-ready dict, keyed by field name."""
        return asdict(self)


# ------------------------------------------------------------------ file names

_TOKEN_SPLIT_RE = re.compile(r"[_\-.+\s]+")
# A letter followed by a digit, or a digit followed by a letter.
_LETTER_DIGIT_RE = re.compile(r"(?<=[^\W\d_])(?=\d)|(?<=\d)(?=[^\W\d_])")


def _basename(url: str) -> str:
    """The last path segment of a URL, URL-unquoted; '' when the path ends in "/"."""
    try:
        path = urlsplit(url).path
    except ValueError:
        path = url.split("?", 1)[0].split("#", 1)[0]
    return unquote(path.rsplit("/", 1)[-1])


def _split_ext(name: str) -> tuple[str, str]:
    """(stem, lower-case extension with its dot); a leading dot is not an extension."""
    dot = name.rfind(".")
    if dot <= 0:
        return name, ""
    return name[:dot], name[dot:].lower()


def file_tokens(url: str) -> str:
    """The words of a URL's file name: "dancing_baby2.gif" gives "dancing baby 2".

    Takes the basename of the URL path without its extension, URL-unquoted,
    splits it on "_", "-", ".", "+" and whitespace and at every letter-to-digit
    and digit-to-letter boundary, lower-cases it and joins the parts with one
    space. A URL whose path ends in "/" gives "". A bare file name works too.

    Raises ValueError when url is not a str.
    """
    if not isinstance(url, str):
        raise ValueError("url must be a str")
    stem, _ = _split_ext(_basename(url))
    words: list[str] = []
    for part in _TOKEN_SPLIT_RE.split(stem):
        words.extend(_LETTER_DIGIT_RE.sub(" ", part).split())
    return " ".join(words).lower()


def _is_spacer_name(url: str) -> bool:
    stem, _ = _split_ext(_basename(url))
    stem = stem.lower()
    trimmed = stem.rstrip("0123456789").rstrip("_-. ")
    return stem in SPACER_NAMES or trimmed in SPACER_NAMES


# --------------------------------------------------------------- video platforms

_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_VIMEO_ID_RE = re.compile(r"^[0-9]{1,12}$")
# [M] Dailymotion id pattern: five to ten lower-case letters and digits (x7tgad, k3b4...).
_DAILYMOTION_ID_RE = re.compile(r"^[a-z0-9]{5,10}$")
_GOOGLEVIDEO_ID_RE = re.compile(r"^-?[0-9]{1,20}$")

_YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "youtube-nocookie.com",
        "www.youtube-nocookie.com",
    }
)
_VIMEO_HOSTS = frozenset({"vimeo.com", "www.vimeo.com"})
_DAILYMOTION_HOSTS = frozenset({"dailymotion.com", "www.dailymotion.com"})
# [M] Google Video player hosts: video.google.com and the country hosts video.google.<tld>.
_GOOGLEVIDEO_HOST_RE = re.compile(r"^video\.google\.[a-z]{2,3}(?:\.[a-z]{2})?$")


def _segments(path: str) -> list[str]:
    return [segment for segment in path.split("/") if segment]


def _youtube(host: str, path: str, query: str) -> str | None:
    if host == "youtu.be":
        parts = _segments(path)
        return parts[0] if len(parts) == 1 else None
    if host not in _YOUTUBE_HOSTS:
        return None
    parts = _segments(path)
    if parts == ["watch"]:
        values = parse_qs(query).get("v")
        return values[0] if values else None
    if len(parts) == 2 and parts[0] in ("embed", "v"):
        # Old Flash embeds put their options in the path: /v/<id>&hl=en&fs=1
        return parts[1].split("&", 1)[0]
    return None


def _vimeo(host: str, path: str) -> str | None:
    parts = _segments(path)
    if host in _VIMEO_HOSTS and len(parts) == 1:
        return parts[0]
    if host == "player.vimeo.com" and len(parts) == 2 and parts[0] == "video":
        return parts[1]
    return None


def _dailymotion(host: str, path: str) -> str | None:
    parts = _segments(path)
    if host == "dai.ly":
        return parts[0] if len(parts) == 1 else None
    if host not in _DAILYMOTION_HOSTS:
        return None
    if len(parts) == 2 and parts[0] == "video":
        return parts[1].split("_", 1)[0]  # /video/<id>_<slug>
    if len(parts) == 3 and parts[:2] == ["embed", "video"]:
        return parts[2]
    return None


def _googlevideo(host: str, path: str, query: str) -> str | None:
    if not _GOOGLEVIDEO_HOST_RE.match(host):
        return None
    if _segments(path) not in (["videoplay"], ["googleplayer.swf"]):
        return None
    values = parse_qs(query).get("docid")
    return values[0] if values else None


def parse_video_id(url: str) -> tuple[str, str] | None:
    """(platform, id) for a video page or player URL on a known platform, else None.

    platform is one of VIDEO_PLATFORMS. Recognised forms (http, https or
    scheme-relative "//", any letter case in the host):

    - youtube: youtube.com, www., m. and youtube-nocookie.com with /watch?v=,
      /embed/ and /v/; youtu.be/<id>. The id matches ``^[A-Za-z0-9_-]{11}$``.
    - vimeo: vimeo.com/<digits> and player.vimeo.com/video/<digits>, 1 to 12 digits.
    - dailymotion: dailymotion.com/video/<id>[_slug], dailymotion.com/embed/video/<id>
      and dai.ly/<id>. The id matches ``^[a-z0-9]{5,10}$``.
    - googlevideo: video.google.com/videoplay?docid= and
      video.google.com/googleplayer.swf?docid=. The id matches ``^-?[0-9]{1,20}$``.

    Any other string, including a known host with a malformed id, gives None.
    Raises ValueError when url is not a str.
    """
    if not isinstance(url, str):
        raise ValueError("url must be a str")
    text = url.strip()
    if text.startswith("//"):
        text = "http:" + text
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not host:
        return None

    found = _youtube(host, parts.path, parts.query)
    if found is not None:
        return ("youtube", found) if _YOUTUBE_ID_RE.match(found) else None
    found = _vimeo(host, parts.path)
    if found is not None:
        return ("vimeo", found) if _VIMEO_ID_RE.match(found) else None
    found = _dailymotion(host, parts.path)
    if found is not None:
        return ("dailymotion", found) if _DAILYMOTION_ID_RE.match(found) else None
    found = _googlevideo(host, parts.path, parts.query)
    if found is not None:
        return ("googlevideo", found) if _GOOGLEVIDEO_ID_RE.match(found) else None
    return None


# ------------------------------------------------------------------------ GIFs


def _skip_sub_blocks(data: bytes, at: int) -> int | None:
    """The offset after a chain of data sub-blocks ending in a zero-size block, or None."""
    size = len(data)
    while True:
        if at >= size:
            return None
        length = data[at]
        at += 1
        if length == 0:
            return at
        at += length


def gif_frames(data: bytes) -> int | None:
    """The number of image frames in a GIF file, or None when it is not a whole GIF.

    None unless data starts with b"GIF87a" or b"GIF89a". The blocks are walked
    from the logical screen descriptor: each image descriptor (0x2C) counts one
    frame and its colour table and image data are skipped, each extension
    (0x21) is skipped with its sub-blocks, and the walk stops at the trailer
    (0x3B). Truncated data, or an unknown block, gives None. More than one
    frame means the GIF is animated.

    Raises ValueError when data is not bytes, bytearray or memoryview.
    """
    if not isinstance(data, bytes | bytearray | memoryview):
        raise ValueError("data must be bytes")
    data = bytes(data)
    if data[:6] not in (b"GIF87a", b"GIF89a"):
        return None
    if len(data) < 13:
        return None
    at = 13
    packed = data[10]
    if packed & 0x80:
        at += 3 * (1 << ((packed & 0x07) + 1))
    frames = 0
    size = len(data)
    while at < size:
        block = data[at]
        if block == 0x3B:
            return frames
        if block == 0x2C:
            if at + 10 > size:
                return None
            local = data[at + 9]
            at += 10
            if local & 0x80:
                at += 3 * (1 << ((local & 0x07) + 1))
            at += 1  # LZW minimum code size
            if at > size:
                return None
            after = _skip_sub_blocks(data, at)
            if after is None:
                return None
            at = after
            frames += 1
        elif block == 0x21:
            if at + 2 > size:
                return None
            after = _skip_sub_blocks(data, at + 2)
            if after is None:
                return None
            at = after
        else:
            return None
    return None


# ------------------------------------------------------------------- the page

_URL_STRIP_RE = re.compile(r"[\t\r\n]")
_MAX_URL_CHARS = 2048
_INT_RE = re.compile(r"^[0-9]{1,9}$")
_HEADINGS = frozenset({"h1", "h2", "h3", "h4"})
_INVISIBLE = frozenset({"script", "style", "template", "head", "title"})
_BLOCKS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "caption",
        "center",
        "dd",
        "div",
        "dt",
        "fieldset",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "li",
        "main",
        "nav",
        "p",
        "pre",
        "section",
        "td",
        "th",
    }
)
# Elements that separate the words around them in visible text.
_BREAKS = _BLOCKS | frozenset(
    {"br", "hr", "tr", "table", "ul", "ol", "dl", "img", "input", "iframe", "object", "embed"}
)
# Climbing past one of these would take the whole page as a caption.
_CAPTION_STOP = frozenset({"body", "html", "frameset", "noframes"})
_PARAM_NAMES = frozenset({"movie", "src", "url", "filename"})
# The type attribute of an embed or object whose URL shows no kind of its own.
_TYPE_KINDS = (
    ("application/x-shockwave-flash", "flash"),
    ("application/futuresplash", "flash"),
    ("image/gif", "gif"),
    ("image/", "image"),
    ("video/", "video"),
    ("audio/", "audio"),
)


def _tag(el: Any) -> str:
    """The lower-case tag name, or '' for comments and processing instructions."""
    return el.tag.lower() if isinstance(el.tag, str) else ""


def _one_line(text: str | None) -> str:
    return " ".join((text or "").split())


def _trim(text: str | None, field: str) -> str | None:
    """Whitespace collapsed, cut to the field's limit at a word boundary where one is near."""
    line = _one_line(text)
    limit = TEXT_LIMITS[field]
    if len(line) > limit:
        cut = line[:limit]
        space = cut.rfind(" ")
        line = (cut[:space] if space >= limit // 2 else cut).rstrip()
    return line or None


def _visible_text(el: Any) -> str:
    """The text a reader sees inside an element: script, style and comments left out.

    Attributes (alt, title) are never part of it. Block and replaced elements
    separate words; inline ones (a, b, font) do not, so "<a>clip</a>." stays "clip.".
    """
    parts: list[str] = []
    hidden = 0
    for event, node in etree.iterwalk(el, events=("start", "end")):
        tag = _tag(node)
        if event == "start":
            hidden += tag in _INVISIBLE or not tag
            if tag in _BREAKS:
                parts.append(" ")
            if tag and not hidden and node.text:
                parts.append(node.text)
        else:
            hidden -= tag in _INVISIBLE or not tag
            if tag in _BREAKS:
                parts.append(" ")
            if node is not el and not hidden and node.tail:
                parts.append(node.tail)
    return "".join(parts)


def _int_attr(el: Any, name: str) -> int | None:
    value = el.get(name)
    if value is None:
        return None
    value = value.strip()
    return int(value) if _INT_RE.match(value) else None


def _kind_of_type(mime: str | None) -> str | None:
    mime = (mime or "").strip().lower()
    for prefix, kind in _TYPE_KINDS:
        if mime.startswith(prefix):
            return kind
    return None


def _ext_kind(url: str) -> str | None:
    _, ext = _split_ext(_basename(url))
    return MEDIA_EXTENSIONS.get(ext)


@dataclass
class _Use:
    """A media use found on the page, before spacers are dropped and positions given."""

    kind: str
    url: str
    element: str
    source: Any  # the element whose attributes and surroundings describe the use
    heading: str | None


class _Page:
    """One walk over a document: base URL, headings and caches."""

    def __init__(self, root: Any, page_url: str) -> None:
        self.root = root
        self.base = page_url
        tree_root = root.getroottree().getroot()
        for base in tree_root.iter("base"):
            href = base.get("href")
            resolved = self._absolute(href, page_url) if href else None
            if resolved is not None:
                self.base = resolved
            break
        self.block_text: dict[Any, str] = {}

    @staticmethod
    def _absolute(raw: str | None, base: str) -> str | None:
        """An absolute http(s) URL, unwrapped from any replay link, without its fragment."""
        if not raw:
            return None
        text = _URL_STRIP_RE.sub("", raw).strip()
        if not text or len(text) > _MAX_URL_CHARS:
            return None
        try:
            url = urldefrag(urljoin(base, text))[0]
            parts = urlsplit(url)
        except ValueError:
            return None
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
            return None
        url = unwrap_archive_url(url)
        if host_matches(url, ARCHIVE_HOSTS):
            return None
        return url

    def resolve(self, raw: str | None) -> str | None:
        return self._absolute(raw, self.base)

    def block_of(self, el: Any, *, include_self: bool) -> Any | None:
        node = el if include_self else el.getparent()
        while node is not None:
            tag = _tag(node)
            if tag in _CAPTION_STOP:
                return None
            if tag in _BLOCKS:
                return node
            node = node.getparent()
        return None

    def text_of(self, el: Any) -> str:
        cached = self.block_text.get(el)
        if cached is None:
            cached = _one_line(_visible_text(el))
            self.block_text[el] = cached
        return cached


def _ancestor(el: Any, tag: str) -> Any | None:
    node = el.getparent()
    while node is not None:
        if _tag(node) == tag:
            return node
        node = node.getparent()
    return None


def _wrapping_link(el: Any) -> Any | None:
    node = el
    while node is not None:
        if _tag(node) == "a" and node.get("href") is not None:
            return node
        node = node.getparent()
    return None


def _video_kind(url: str) -> bool:
    return parse_video_id(url) is not None


def _object_urls(page: _Page, obj: Any) -> list[str]:
    """The distinct media URLs of an object: its data attribute, then its own params."""
    found: list[str] = []
    candidates = [obj.get("data")]
    for param in obj.iter("param"):
        if _ancestor(param, "object") is not obj:
            continue
        if (param.get("name") or "").strip().lower() in _PARAM_NAMES:
            candidates.append(param.get("value"))
    for raw in candidates:
        url = page.resolve(raw)
        if url is not None and url not in found:
            found.append(url)
    return found


def _kind_for(url: str, element_kind: str | None, *, platform: bool) -> str | None:
    """Extension first; then, where the element allows it, a video platform; then the default."""
    found = _ext_kind(url)
    if found is not None:
        return found
    if platform and _video_kind(url):
        return "video"
    return element_kind


def _uses(page: _Page) -> list[_Use]:
    uses: list[_Use] = []
    heading: str | None = None
    object_urls: dict[Any, list[str]] = {}

    def add(kind: str | None, url: str | None, element: str, source: Any) -> None:
        if kind is not None and url is not None:
            uses.append(_Use(kind, url, element, source, heading))

    for el in page.root.iter():
        tag = _tag(el)
        if not tag:
            continue
        if tag in _HEADINGS:
            text = _trim(page.text_of(el), "heading")
            if text is not None:
                heading = text

        background = el.get("background")
        if background is not None:
            url = page.resolve(background)
            if url is not None:
                add(_ext_kind(url) or "image", url, f"{tag}@background", el)

        if tag == "img":
            url = page.resolve(el.get("src"))
            if url is not None:
                add(_kind_for(url, "image", platform=False), url, "img", el)
        elif tag == "input":
            if (el.get("type") or "").strip().lower() == "image":
                url = page.resolve(el.get("src"))
                if url is not None:
                    add(_kind_for(url, "image", platform=False), url, "input", el)
        elif tag == "a":
            url = page.resolve(el.get("href"))
            if url is not None:
                add(_kind_for(url, None, platform=True), url, "a", el)
        elif tag in ("video", "audio"):
            url = page.resolve(el.get("src"))
            if url is not None:
                add(_media_element_kind(url, tag), url, tag, el)
        elif tag == "source":
            url = page.resolve(el.get("src"))
            if url is not None:
                parent = _tag(el.getparent()) if el.getparent() is not None else ""
                if parent in ("video", "audio"):
                    kind = _media_element_kind(url, parent)
                else:
                    kind = _kind_for(url, "image" if parent == "picture" else None, platform=False)
                add(kind, url, "source", el)
        elif tag == "iframe":
            url = page.resolve(el.get("src"))
            if url is not None and _video_kind(url):
                add(_ext_kind(url) or "video", url, "iframe", el)
        elif tag == "object":
            urls = _object_urls(page, el)
            object_urls[el] = urls
            type_kind = _kind_of_type(el.get("type"))
            for url in urls:
                add(_kind_for(url, type_kind, platform=True), url, "object", el)
        elif tag == "embed":
            url = page.resolve(el.get("src"))
            if url is None:
                continue
            outer = _ancestor(el, "object")
            if outer is not None and url in object_urls.get(outer, ()):
                continue  # the same movie as its object: one use, not two
            add(_kind_for(url, _kind_of_type(el.get("type")), platform=True), url, "embed", el)
    return uses


def _media_element_kind(url: str, element: str) -> str:
    """Kind of a video or audio element's file: the element decides between the two."""
    kind = _kind_for(url, element, platform=True)
    return element if kind in ("video", "audio") else (kind or element)


def _is_spacer(url: str, width: int | None, height: int | None) -> bool:
    if (width is not None and width <= 2) or (height is not None and height <= 2):
        return True
    return _is_spacer_name(url)


def _caption(page: _Page, use: _Use, alt: str | None) -> str | None:
    el = use.source
    figure = el if _tag(el) == "figure" else _ancestor(el, "figure")
    if figure is not None:
        for caption in figure.iter("figcaption"):
            text = _trim(page.text_of(caption), "caption")
            if text is not None:
                return text
    block = page.block_of(el, include_self=use.element.endswith("@background"))
    if block is None:
        return None
    # Visible text never holds an alt attribute. A block whose whole text repeats
    # the alt adds nothing, so the alt is removed by giving no caption at all.
    text = _trim(page.text_of(block), "caption")
    if text is not None and alt is not None and text.casefold() == alt.casefold():
        return None
    return text


def _parse(root: Any) -> Any | None:
    if isinstance(root, str):
        if not root.strip():
            return None
        parser = lxml_html.HTMLParser(encoding="utf-8", remove_comments=True, remove_pis=True)
        data = root.encode("utf-8", "replace")
    else:
        if not root.strip():
            return None
        parser = lxml_html.HTMLParser(remove_comments=True, remove_pis=True)
        data = root
    try:
        return lxml_html.document_fromstring(data, parser=parser)
    except (etree.LxmlError, ValueError):
        return None


def extract_media(root: Any, page_url: str) -> list[MediaRef]:
    """Every media use on a page, in page order, with the words around each one.

    root is an lxml HTML element (the tree extract.py parsed; it is read, never
    changed) or the page's markup as str or bytes, which is parsed with
    lxml.html.document_fromstring. Empty or unparseable markup gives [].

    page_url is the page's address. A replay link is unwrapped with
    util.unwrap_archive_url first. Media URLs are resolved against the first
    ``<base href>`` (itself resolved against page_url) and then page_url, and
    then unwrapped too, so ``/web/<ts>im_/http://example.com/a.gif`` gives
    ``http://example.com/a.gif``. The rewrite timestamp is never recorded. Only
    http(s) media URLs are kept, and one that still points at a web archive
    after unwrapping is dropped.

    What counts as a use: img src, input type=image src, any background
    attribute ("<tag>@background"), an a href with a known media extension or a
    video platform URL, embed src, object data and its param values (movie,
    src, url, filename; repeats within one object and a nested embed of the
    same URL are one use), iframe src on a video platform, video, audio and
    source src. Kind: the extension (MEDIA_EXTENSIONS) first; otherwise a
    video platform URL in an a, iframe, embed or object is "video"; otherwise
    the element's default (img, input and background give "image"; video and
    audio their own kind; embed and object their type attribute). A use with
    no kind is skipped. Inside video and audio elements the element decides
    between video and audio. platform and platform_id are set for every use of
    a video platform URL, whatever its kind.

    Spacers are dropped: width or height at most 2, or a file stem (lower case,
    trailing digits removed) in SPACER_NAMES. Every other use is kept, so the
    same URL used twice gives two references, and position counts the kept
    uses from 0.

    Context: alt and title attributes; the figcaption of an enclosing figure,
    else the visible text of the nearest enclosing block (the element itself
    for a background attribute), which never holds alt attributes and is None
    when it only repeats the alt text; the text of the
    wrapping link; file_tokens of the URL; the nearest preceding non-empty h1
    to h4 (a heading that contains the use counts). Each is cut to TEXT_LIMITS.

    Raises ValueError when root is not an lxml element, str or bytes, or when
    page_url is not an absolute http(s) URL after unwrapping.
    """
    if not isinstance(page_url, str):
        raise ValueError("page_url must be a str")
    page = unwrap_archive_url(page_url.strip())
    try:
        parts = urlsplit(page)
    except ValueError as exc:
        raise ValueError("page_url is not a valid URL") from exc
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise ValueError("page_url must be an absolute http(s) URL")

    if isinstance(root, str | bytes | bytearray):
        tree = _parse(root if isinstance(root, str) else bytes(root))
        if tree is None:
            return []
    elif etree.iselement(root):
        tree = root
    else:
        raise ValueError("root must be an lxml element, str or bytes")

    walk = _Page(tree, page)
    refs: list[MediaRef] = []
    for use in _uses(walk):
        el = use.source
        width, height = _int_attr(el, "width"), _int_attr(el, "height")
        if _is_spacer(use.url, width, height):
            continue
        alt = _trim(el.get("alt"), "alt")
        link = _wrapping_link(el)
        link_text = _trim(walk.text_of(link), "link_text") if link is not None else None
        video = parse_video_id(use.url)
        refs.append(
            MediaRef(
                kind=use.kind,
                media_url=use.url,
                element=use.element,
                alt=alt,
                title_attr=_trim(el.get("title"), "title_attr"),
                caption=_caption(walk, use, alt),
                link_text=link_text,
                file_tokens=file_tokens(use.url),
                heading=use.heading,
                width=width,
                height=height,
                position=len(refs),
                platform=video[0] if video else None,
                platform_id=video[1] if video else None,
            )
        )
    return refs
