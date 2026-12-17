"""Tests for pastsearch.media_extract: media uses on old pages, video ids, file words, GIF frames."""

from __future__ import annotations

import ast
import socket
import sys
from pathlib import Path

import pytest
from lxml import etree
from lxml import html as lxml_html

from pastsearch import media_extract
from pastsearch.media_extract import (
    MEDIA_EXTENSIONS,
    MEDIA_KINDS,
    SPACER_NAMES,
    TEXT_LIMITS,
    VIDEO_PLATFORMS,
    MediaRef,
    extract_media,
    file_tokens,
    gif_frames,
    parse_video_id,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MODULE_PATH = Path(media_extract.__file__)

TABLE_URL = "http://www.example.com/~hamsters/index.html"
FRAMES_URL = "http://www.example.org/retro/"
WAYBACK_TS = "20080615120000"
WAYBACK_URL = f"https://web.archive.org/web/{WAYBACK_TS}/http://www.example.org/clips/index.html"


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _page(body: str, head: str = "") -> str:
    return f"<html><head>{head}</head><body>{body}</body></html>"


def _summary(refs: list[MediaRef]) -> list[tuple[str, str, str]]:
    return [(ref.kind, ref.element, ref.media_url) for ref in refs]


# ------------------------------------------------------------------ the fixtures


def test_1990s_table_layout_gives_the_expected_refs() -> None:
    refs = extract_media(_fixture("media_table_1990s.html"), TABLE_URL)
    base = "http://www.example.com/~hamsters/"
    assert _summary(refs) == [
        ("image", "body@background", base + "images/stars.jpg"),
        ("gif", "img", base + "images/welcome_banner.gif"),
        ("gif", "td@background", base + "images/side_tile2.gif"),
        ("gif", "img", base + "images/btn_links.gif"),
        ("gif", "img", base + "images/dancing_hamster2.gif"),
        ("audio", "a", base + "sounds/hamster_song.mid"),
        ("image", "a", base + "pics/nibbles_big.jpg"),
        ("image", "img", base + "pics/nibbles_small.jpg"),
        ("gif", "img", base + "images/construction.gif"),
        ("gif", "img", base + "images/construction.gif"),
        ("gif", "img", "http://www.example.net/counter/digits.gif?id=42"),
    ]
    assert [ref.position for ref in refs] == list(range(len(refs)))

    hamster = refs[4]
    assert hamster.alt == "Dancing hamster"
    assert hamster.title_attr == "He dances all day"
    assert hamster.caption == (
        "This is Nibbles, the dancing hamster. Dancing hamster pictures are my favourite!"
    )
    assert hamster.file_tokens == "dancing hamster 2"
    assert hamster.heading == "My hamsters"
    assert (hamster.width, hamster.height) == (100, None)  # "80%" is not a plain integer
    assert (hamster.platform, hamster.platform_id) == (None, None)

    song = refs[5]
    assert song.link_text == "Play the hamster song"
    assert song.caption == "Play the hamster song or Sign my guestbook"

    tile = refs[2]
    assert (tile.width, tile.heading, tile.caption) == (150, None, None)
    assert refs[0].heading is None
    assert refs[8].heading == "Under construction"
    assert refs[10].heading == "Under construction"
    assert refs[10].alt == "Counter"


def test_frameset_reads_the_noframes_body_and_not_the_frames() -> None:
    refs = extract_media(_fixture("media_frameset.html"), FRAMES_URL)
    assert _summary(refs) == [
        ("image", "body@background", "http://www.example.org/retro/art/paper.jpg"),
        ("gif", "img", "http://www.example.org/retro/art/under_construction1.gif"),
        ("audio", "embed", "http://www.example.org/retro/music/intro.mid"),
    ]
    construction = refs[1]
    assert construction.heading == "The Retro Corner"
    assert construction.caption == "Still being built, come back soon."
    assert construction.file_tokens == "under construction 1"
    assert (construction.width, construction.height) == (40, 38)


def test_wayback_rewritten_page_gives_the_original_addresses() -> None:
    refs = extract_media(_fixture("media_wayback.html"), WAYBACK_URL)
    assert _summary(refs) == [
        ("image", "img", "http://www.example.org/clips/images/site_logo.png"),
        ("video", "iframe", "http://www.youtube.com/embed/AbCdEfGhIj0?rel=0"),
        ("video", "object", "http://vimeo.com/1234567"),
        ("video", "a", "http://www.example.org/clips/video/cat_keyboard.wmv"),
        ("image", "img", "http://www.example.org/clips/stills/cat-still-01.jpg"),
    ]
    iframe, movie = refs[1], refs[2]
    assert (iframe.platform, iframe.platform_id) == ("youtube", "AbCdEfGhIj0")
    assert (iframe.width, iframe.height) == (425, 344)
    assert iframe.heading == "The cat on the keyboard"
    assert iframe.caption == "This week's clip is a classic."
    assert (movie.platform, movie.platform_id) == ("vimeo", "1234567")
    assert refs[3].link_text == "full clip (WMV)"
    assert refs[3].caption == "Download the full clip (WMV)."
    assert refs[4].caption == "A still from the clip."  # the figcaption, not the block


def test_the_rewrite_timestamp_is_never_returned() -> None:
    refs = extract_media(_fixture("media_wayback.html"), WAYBACK_URL)
    assert refs
    for ref in refs:
        for value in ref.to_dict().values():
            assert WAYBACK_TS not in str(value)
        assert "/web/" not in ref.media_url
        assert "archive.org" not in ref.media_url
    assert not any(name in MediaRef.__dataclass_fields__ for name in ("capture_ts", "timestamp"))


def test_the_archive_toolbar_image_is_dropped() -> None:
    markup = _page(
        '<img src="https://web-static.archive.org/_static/images/toolbar/logo.png" width=90>'
        '<img src="https://web.archive.org/static/images/logo.gif" width=90>'
        '<img src="http://www.example.org/kept.gif">'
    )
    refs = extract_media(markup, "http://www.example.org/")
    assert [ref.media_url for ref in refs] == ["http://www.example.org/kept.gif"]


def test_a_rewritten_base_href_is_unwrapped_and_used() -> None:
    markup = _page(
        '<img src="a.gif"><img src="/root.gif">',
        head=f'<base href="/web/{WAYBACK_TS}/http://www.example.net/deep/dir/">',
    )
    refs = extract_media(markup, WAYBACK_URL)
    assert [ref.media_url for ref in refs] == [
        "http://www.example.net/deep/dir/a.gif",
        "http://www.example.net/root.gif",
    ]


# --------------------------------------------------------------------- spacers


@pytest.mark.parametrize(
    "img",
    [
        '<img src="spacer.gif">',
        '<img src="images/SPACER.GIF">',
        '<img src="blank2.gif">',
        '<img src="pixel_7.gif">',
        '<img src="dot.gif">',
        '<img src="clear.png">',
        '<img src="transparent.gif">',
        '<img src="1x1.gif">',
        '<img src="shim.gif">',
        '<img src="clearpixel.gif">',
        '<img src="photo.jpg" width="1" height="100">',
        '<img src="photo.jpg" width="200" height="2">',
        '<img src="photo.jpg" width="0">',
        '<td background="photo.jpg" width="2">x</td>',
    ],
)
def test_spacers_are_dropped(img: str) -> None:
    markup = _page(f"<table><tr><td>{img}</td></tr></table>" if "<td" not in img else img)
    if "<td" in img:
        markup = _page(f"<table><tr>{img}</tr></table>")
    assert extract_media(markup, "http://www.example.com/") == []


@pytest.mark.parametrize(
    "img",
    [
        '<img src="dotcom.gif">',
        '<img src="spacerbar.gif">',
        '<img src="photo.jpg" width="3" height="3">',
        '<img src="photo.jpg" width="1%">',
    ],
)
def test_near_spacers_are_kept(img: str) -> None:
    assert len(extract_media(_page(img), "http://www.example.com/")) == 1


def test_spacer_names_include_the_extended_set() -> None:
    assert {"spacer", "blank", "pixel", "dot", "clear", "transparent"} <= SPACER_NAMES
    assert {"1x1", "shim", "clearpixel"} <= SPACER_NAMES


# ----------------------------------------------------------------- use rules


def test_every_use_is_kept_and_positions_count_kept_uses() -> None:
    markup = _page('<img src="a.gif"><img src="spacer.gif"><img src="a.gif"><img src="b.png">')
    refs = extract_media(markup, "http://www.example.com/")
    assert [ref.media_url.rsplit("/", 1)[1] for ref in refs] == ["a.gif", "a.gif", "b.png"]
    assert [ref.position for ref in refs] == [0, 1, 2]


def test_links_count_only_for_media_extensions_and_video_platforms() -> None:
    markup = _page(
        '<a href="page.html">page</a><a href="/files/report.pdf">pdf</a>'
        '<a href="mailto:someone@example.com">mail</a><a href="javascript:void(0)">js</a>'
        '<a href="clip.MPG">clip</a><a href="https://youtu.be/AbCdEfGhIj0">yt</a>'
        '<a href="anim.swf">anim</a>'
    )
    refs = extract_media(markup, "http://www.example.com/")
    assert _summary(refs) == [
        ("video", "a", "http://www.example.com/clip.MPG"),
        ("video", "a", "https://youtu.be/AbCdEfGhIj0"),
        ("flash", "a", "http://www.example.com/anim.swf"),
    ]


def test_iframes_count_only_on_video_platforms() -> None:
    markup = _page(
        '<iframe src="http://www.example.com/frame.html"></iframe>'
        '<iframe src="//player.vimeo.com/video/987654"></iframe>'
    )
    refs = extract_media(markup, "https://www.example.com/")
    assert _summary(refs) == [("video", "iframe", "https://player.vimeo.com/video/987654")]
    assert (refs[0].platform, refs[0].platform_id) == ("vimeo", "987654")


def test_object_param_and_nested_embed_of_one_movie_are_one_use() -> None:
    movie = "http://www.youtube.com/v/AbCdEfGhIj0&hl=en&fs=1"
    markup = _page(
        f'<object width="425" height="344"><param name="movie" value="{movie}">'
        '<param name="allowFullScreen" value="true">'
        f'<embed src="{movie}" type="application/x-shockwave-flash" width="425"></embed>'
        "</object>"
    )
    refs = extract_media(markup, "http://www.example.com/")
    assert _summary(refs) == [("video", "object", movie)]
    assert (refs[0].platform, refs[0].platform_id) == ("youtube", "AbCdEfGhIj0")
    assert (refs[0].width, refs[0].height) == (425, 344)


def test_object_and_embed_kinds() -> None:
    markup = _page(
        '<object data="intro.swf" width="300" height="200"></object>'
        '<object type="application/x-shockwave-flash" data="/player?id=3" width="300" height="200">'
        '<param name="FileName" value="extra.wmv"></object>'
        '<embed src="tune.mid">'
        '<embed src="/stream?x=1" type="audio/x-pn-realaudio">'
        '<embed src="/unknown?x=1">'
        '<embed src="http://video.google.com/googleplayer.swf?docid=-1234567890123"'
        ' type="application/x-shockwave-flash">'
    )
    refs = extract_media(markup, "http://www.example.com/")
    assert _summary(refs) == [
        ("flash", "object", "http://www.example.com/intro.swf"),
        ("flash", "object", "http://www.example.com/player?id=3"),
        ("video", "object", "http://www.example.com/extra.wmv"),
        ("audio", "embed", "http://www.example.com/tune.mid"),
        ("audio", "embed", "http://www.example.com/stream?x=1"),
        ("flash", "embed", "http://video.google.com/googleplayer.swf?docid=-1234567890123"),
    ]
    assert refs[-1].platform == "googlevideo"
    assert refs[-1].platform_id == "-1234567890123"


def test_the_extension_decides_the_kind_before_the_platform() -> None:
    player = "http://video.google.com/googleplayer.swf?docid=42"
    markup = _page(
        f'<a href="{player}">player</a>'
        f'<object data="{player}" type="video/x-flv"></object>'
        '<a href="http://video.google.com/videoplay?docid=42">page</a>'
        '<embed src="https://www.youtube.com/v/AbCdEfGhIj0" type="application/x-shockwave-flash">'
        '<img src="https://www.youtube.com/watch?v=AbCdEfGhIj0" alt="not a video element">'
    )
    refs = extract_media(markup, "http://www.example.com/")
    assert [(ref.kind, ref.element) for ref in refs] == [
        ("flash", "a"),
        ("flash", "object"),
        ("video", "a"),
        ("video", "embed"),
        ("image", "img"),
    ]
    assert [ref.platform for ref in refs] == ["googlevideo"] * 3 + ["youtube"] * 2


def test_video_audio_source_and_input_elements() -> None:
    markup = _page(
        '<video src="clip.ogg" width="320" height="240"></video>'
        '<video><source src="movie.webm"><source src="movie.mp4"></video>'
        '<audio src="song.ogg"></audio><audio><source src="talk.mp3"></audio>'
        '<picture><source src="art.webp"></picture>'
        '<form><input type="IMAGE" src="go.gif" alt="Go"><input type="text" src="x.gif"></form>'
    )
    refs = extract_media(markup, "http://www.example.com/")
    assert _summary(refs) == [
        ("video", "video", "http://www.example.com/clip.ogg"),
        ("video", "source", "http://www.example.com/movie.webm"),
        ("video", "source", "http://www.example.com/movie.mp4"),
        ("audio", "audio", "http://www.example.com/song.ogg"),
        ("audio", "source", "http://www.example.com/talk.mp3"),
        ("image", "source", "http://www.example.com/art.webp"),
        ("gif", "input", "http://www.example.com/go.gif"),
    ]
    assert refs[-1].alt == "Go"


def test_background_attributes_on_any_element() -> None:
    markup = _page(
        '<table background="tables/wood.jpg"><tr><th background="hd.gif">Name</th>'
        '<td background="/bg/noext">Cell text</td></tr></table>'
    )
    refs = extract_media(markup, "http://www.example.com/site/")
    assert _summary(refs) == [
        ("image", "table@background", "http://www.example.com/site/tables/wood.jpg"),
        ("gif", "th@background", "http://www.example.com/site/hd.gif"),
        ("image", "td@background", "http://www.example.com/bg/noext"),
    ]
    assert refs[1].caption == "Name"
    assert refs[2].caption == "Cell text"


def test_non_http_and_broken_sources_are_skipped() -> None:
    markup = _page(
        '<img src="data:image/gif;base64,R0lGODlhAQABAAAAACw=">'
        '<img src="ftp://ftp.example.com/a.gif"><img src=""><img>'
        '<img src="http://[::1/a.gif"><img src="  ok.gif  ">'
        '<img src="frag.gif#part">'
    )
    refs = extract_media(markup, "http://www.example.com/")
    assert [ref.media_url for ref in refs] == [
        "http://www.example.com/ok.gif",
        "http://www.example.com/frag.gif",
    ]


def test_headings_link_text_and_figcaption() -> None:
    markup = _page(
        "<h1>Top</h1><h5>Too small</h5><p><img src='a.gif'></p>"
        "<h2><img src='title.gif' alt='Logo'> Section <i>two</i></h2>"
        "<h3>   </h3>"
        "<p><a href='big.jpg'>See the <b>big</b> one</a></p>"
        "<figure><a href='x.html'><img src='f.png' alt='F'></a>"
        "<figcaption>The <em>caption</em></figcaption></figure>"
    )
    refs = extract_media(markup, "http://www.example.com/")
    assert [ref.heading for ref in refs] == ["Top", "Section two", "Section two", "Section two"]
    assert refs[2].link_text == "See the big one"
    assert refs[3].caption == "The caption"
    assert refs[3].link_text is None  # the link wraps only an image


def test_caption_that_only_repeats_the_alt_is_dropped() -> None:
    markup = _page(
        '<p><img src="a.gif" alt="Nibbles"> nibbles </p><p><img src="b.gif" alt="B"> Big bear</p>'
    )
    refs = extract_media(markup, "http://www.example.com/")
    assert refs[0].caption is None
    assert refs[1].caption == "Big bear"


def test_caption_leaves_out_script_and_style() -> None:
    markup = _page(
        "<div><script>var hidden = 1;</script><style>p{}</style>"
        "<img src='a.gif'>Shown<br>text</div>"
    )
    refs = extract_media(markup, "http://www.example.com/")
    assert refs[0].caption == "Shown text"


def test_context_is_trimmed_to_the_limits() -> None:
    long_words = " ".join(f"word{i}" for i in range(200))
    unbroken = "x" * 1000
    markup = _page(
        f"<h2>{long_words}</h2>"
        f"<p><a href='a.gif'>{long_words}</a> {long_words}</p>"
        f"<p><img src='b.gif' alt='{long_words}' title='{unbroken}'> {unbroken}</p>"
    )
    refs = extract_media(markup, "http://www.example.com/")
    assert len(refs) == 2
    link, image = refs
    for ref in refs:
        assert len(ref.heading or "") <= TEXT_LIMITS["heading"]
        assert len(ref.caption or "") <= TEXT_LIMITS["caption"]
        assert len(ref.alt or "") <= TEXT_LIMITS["alt"]
        assert len(ref.title_attr or "") <= TEXT_LIMITS["title_attr"]
        assert len(ref.link_text or "") <= TEXT_LIMITS["link_text"]
    assert link.heading is not None and len(link.heading) > TEXT_LIMITS["heading"] - 10
    assert link.heading.startswith("word0 word1 ")
    assert long_words.startswith(link.heading)  # cut at a word boundary
    assert link.link_text is not None and long_words.startswith(link.link_text)
    assert len(link.link_text) > TEXT_LIMITS["link_text"] - 10
    assert image.alt is not None and long_words.startswith(image.alt)
    assert image.title_attr == "x" * TEXT_LIMITS["title_attr"]  # no space: a hard cut
    assert image.caption == "x" * TEXT_LIMITS["caption"]
    assert TEXT_LIMITS == {
        "alt": 300,
        "title_attr": 300,
        "caption": 300,
        "link_text": 300,
        "heading": 200,
    }


def test_width_and_height_only_from_plain_integers() -> None:
    markup = _page(
        '<img src="a.gif" width=" 120 " height="60px">'
        '<img src="b.gif" width="-5" height="1.5e3">'
        '<img src="c.gif" width="99999999999999999999">'
    )
    refs = extract_media(markup, "http://www.example.com/")
    assert [(ref.width, ref.height) for ref in refs] == [(120, None), (None, None), (None, None)]


# ------------------------------------------------------------------- inputs


def test_str_bytes_and_tree_inputs_agree_and_the_tree_is_not_changed() -> None:
    data = _fixture("media_table_1990s.html")
    from_bytes = extract_media(data, TABLE_URL)
    from_str = extract_media(data.decode("ascii"), TABLE_URL)
    tree = lxml_html.document_fromstring(data)
    before = etree.tostring(tree)
    from_tree = extract_media(tree, TABLE_URL)
    assert etree.tostring(tree) == before
    assert from_bytes == from_str == from_tree
    assert len(from_bytes) == 11


def test_str_input_with_an_encoding_declaration_parses() -> None:
    markup = '<?xml version="1.0" encoding="iso-8859-1"?>' + _page('<img src="café.gif">')
    refs = extract_media(markup, "http://www.example.com/")
    assert [ref.file_tokens for ref in refs] == ["café"]


@pytest.mark.parametrize("empty", ["", "   \n", b"", b"  "])
def test_empty_input_gives_no_refs(empty: str | bytes) -> None:
    assert extract_media(empty, "http://www.example.com/") == []


@pytest.mark.parametrize("bad", [None, 42, ["<img src=a.gif>"], object()])
def test_bad_root_raises(bad: object) -> None:
    with pytest.raises(ValueError):
        extract_media(bad, "http://www.example.com/")


@pytest.mark.parametrize(
    "bad", [None, "", "relative/page.html", "ftp://example.com/", "mailto:x@example.com", 7]
)
def test_bad_page_url_raises(bad: object) -> None:
    with pytest.raises(ValueError):
        extract_media(_page('<img src="a.gif">'), bad)  # type: ignore[arg-type]


def test_media_ref_validates_and_serialises() -> None:
    fields = dict(
        kind="gif",
        media_url="http://www.example.com/a.gif",
        element="img",
        alt=None,
        title_attr=None,
        caption=None,
        link_text=None,
        file_tokens="a",
        heading=None,
        width=None,
        height=None,
        position=0,
        platform=None,
        platform_id=None,
    )
    ref = MediaRef(**fields)
    assert ref.to_dict() == fields
    for override in (
        {"kind": "movie"},
        {"position": -1},
        {"platform": "youtube"},
        {"platform": "myspace", "platform_id": "1"},
    ):
        with pytest.raises(ValueError):
            MediaRef(**{**fields, **override})


def test_constants() -> None:
    assert MEDIA_KINDS == ("image", "gif", "video", "audio", "flash")
    assert VIDEO_PLATFORMS == ("youtube", "vimeo", "dailymotion", "googlevideo")
    assert MEDIA_EXTENSIONS[".gif"] == "gif"
    assert MEDIA_EXTENSIONS[".swf"] == "flash"
    assert MEDIA_EXTENSIONS[".tiff"] == "image"
    assert MEDIA_EXTENSIONS[".asf"] == "video"
    assert MEDIA_EXTENSIONS[".flac"] == "audio"
    assert set(MEDIA_EXTENSIONS.values()) == set(MEDIA_KINDS)
    assert all(ext.startswith(".") and ext == ext.lower() for ext in MEDIA_EXTENSIONS)
    kinds = list(MEDIA_EXTENSIONS.values())
    counts = {kind: kinds.count(kind) for kind in MEDIA_KINDS}
    assert counts == {"image": 9, "gif": 1, "video": 14, "audio": 14, "flash": 1}
    assert len(MEDIA_EXTENSIONS) == 39
    with pytest.raises(TypeError):
        MEDIA_EXTENSIONS[".txt"] = "image"  # type: ignore[index]
    for name in (
        "MEDIA_KINDS",
        "MEDIA_EXTENSIONS",
        "SPACER_NAMES",
        "TEXT_LIMITS",
        "VIDEO_PLATFORMS",
        "MediaRef",
        "extract_media",
        "parse_video_id",
        "file_tokens",
        "gif_frames",
    ):
        assert name in media_extract.__all__


# --------------------------------------------------------------- file tokens


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("dancing_baby2.gif", "dancing baby 2"),
        ("http://www.example.com/pics/dancing_baby2.gif", "dancing baby 2"),
        ("http://www.example.com/Under-Construction.GIF?x=1#y", "under construction"),
        ("http://www.example.com/a/my%20cat+dog.v2.jpg", "my cat dog v 2"),
        ("http://www.example.com/mp3s/track01b.mp3", "track 01 b"),
        ("http://www.example.com/dir/", ""),
        ("http://www.example.com", ""),
        ("http://www.example.com/.hidden", ".hidden"[1:]),
        ("http://www.example.com/caf%C3%A9_2.png", "café 2"),
        ("http://www.example.com/noext", "noext"),
    ],
)
def test_file_tokens(url: str, expected: str) -> None:
    assert file_tokens(url) == expected


def test_file_tokens_rejects_non_text() -> None:
    with pytest.raises(ValueError):
        file_tokens(b"a.gif")  # type: ignore[arg-type]


# ------------------------------------------------------------------ video ids


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.youtube.com/watch?v=AbCdEfGhIj0", ("youtube", "AbCdEfGhIj0")),
        ("http://youtube.com/watch?feature=x&v=a_b-c_d-e_f", ("youtube", "a_b-c_d-e_f")),
        ("https://m.youtube.com/watch?v=AbCdEfGhIj0", ("youtube", "AbCdEfGhIj0")),
        ("http://www.youtube.com/embed/AbCdEfGhIj0?rel=0", ("youtube", "AbCdEfGhIj0")),
        ("http://www.youtube.com/v/AbCdEfGhIj0&hl=en&fs=1", ("youtube", "AbCdEfGhIj0")),
        ("https://www.youtube-nocookie.com/embed/AbCdEfGhIj0", ("youtube", "AbCdEfGhIj0")),
        ("https://youtube-nocookie.com/embed/AbCdEfGhIj0", ("youtube", "AbCdEfGhIj0")),
        ("https://youtu.be/AbCdEfGhIj0", ("youtube", "AbCdEfGhIj0")),
        ("//WWW.YOUTUBE.COM/embed/AbCdEfGhIj0", ("youtube", "AbCdEfGhIj0")),
        ("http://vimeo.com/1234567", ("vimeo", "1234567")),
        ("https://www.vimeo.com/7/", ("vimeo", "7")),
        ("https://player.vimeo.com/video/123456789012", ("vimeo", "123456789012")),
        ("http://www.dailymotion.com/video/x7tgad_funny-cat_fun", ("dailymotion", "x7tgad")),
        ("https://www.dailymotion.com/video/x7tgad", ("dailymotion", "x7tgad")),
        ("https://www.dailymotion.com/embed/video/k3b4c5d6", ("dailymotion", "k3b4c5d6")),
        ("https://dai.ly/x7tgad", ("dailymotion", "x7tgad")),
        ("http://video.google.com/videoplay?docid=-8240916340186425", ("googlevideo", "-8240916340186425")),
        ("http://video.google.com/googleplayer.swf?docid=12345&hl=en", ("googlevideo", "12345")),
    ],
)  # fmt: skip
def test_parse_video_id_known_forms(url: str, expected: tuple[str, str]) -> None:
    assert parse_video_id(url) == expected
    assert expected[0] in VIDEO_PLATFORMS


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=short",
        "https://www.youtube.com/watch?v=AbCdEfGhIj0X",
        "https://www.youtube.com/watch?v=AbCdEfGh!j0",
        "https://www.youtube.com/watch",
        "https://www.youtube.com/user/somebody",
        "https://www.youtube.com/embed/",
        "https://youtu.be/",
        "https://youtu.be/AbCdEfGhIj0/extra",
        "https://notyoutube.com/watch?v=AbCdEfGhIj0",
        "https://www.youtube.com.example.com/watch?v=AbCdEfGhIj0",
        "ftp://www.youtube.com/watch?v=AbCdEfGhIj0",
        "www.youtube.com/watch?v=AbCdEfGhIj0",
        "http://vimeo.com/channels/staffpicks",
        "http://vimeo.com/1234567890123",
        "https://player.vimeo.com/video/abc",
        "http://www.dailymotion.com/video/X7TGAD",
        "http://www.dailymotion.com/video/x7t",
        "http://www.dailymotion.com/video/x7tgad0123456",
        "https://dai.ly/",
        "http://video.google.com/videoplay?docid=abc",
        "http://video.google.com/videoplay?docid=123456789012345678901",
        "http://video.google.com/videoplay",
        "http://video.google.com/other?docid=123",
        "http://www.example.com/watch?v=AbCdEfGhIj0",
        "http://[::1/watch",
        "",
        "not a url",
    ],
)
def test_parse_video_id_rejects_junk(url: str) -> None:
    assert parse_video_id(url) is None


def test_parse_video_id_rejects_non_text() -> None:
    with pytest.raises(ValueError):
        parse_video_id(None)  # type: ignore[arg-type]


# ---------------------------------------------------------------------- GIFs


def _gif(
    frames: int,
    *,
    version: bytes = b"GIF89a",
    global_table: bool = True,
    local_table: bool = False,
    loop: bool = True,
) -> bytes:
    """A tiny 1x1 GIF with the given number of frames, built byte by byte."""
    packed = 0x80 if global_table else 0x00  # a two-entry table: 6 bytes
    out = bytearray(version + b"\x01\x00\x01\x00" + bytes([packed, 0, 0]))
    if global_table:
        out += b"\x00\x00\x00\xff\xff\xff"
    if loop and frames > 1:
        out += b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00"
    out += b"\x21\xfe\x05hello\x00"  # a comment extension
    for _ in range(frames):
        out += b"\x21\xf9\x04\x00\x0a\x00\x00\x00"  # graphic control: 10/100 s delay
        out += b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00"
        if local_table:
            out += b"\x80\x00\x00\x00\x00\x00\x00"
        else:
            out += b"\x00"
        out += b"\x02\x02\x4c\x01\x00"  # LZW code size, one data sub-block, terminator
    out += b"\x3b"
    return bytes(out)


def test_gif_frames_static_and_animated() -> None:
    assert gif_frames(_gif(1)) == 1
    assert gif_frames(_gif(3)) == 3
    assert gif_frames(_gif(2, version=b"GIF87a", global_table=False, loop=False)) == 2
    assert gif_frames(_gif(4, local_table=True)) == 4
    assert gif_frames(_gif(0)) == 0
    assert gif_frames(bytearray(_gif(2))) == 2
    assert gif_frames(memoryview(_gif(2))) == 2


def test_gif_frames_ignores_bytes_after_the_trailer() -> None:
    assert gif_frames(_gif(2) + b"\x2c junk") == 2


def test_gif_frames_refuses_what_is_not_a_whole_gif() -> None:
    whole = _gif(3)
    assert gif_frames(b"") is None
    assert gif_frames(b"\x89PNG\r\n\x1a\n" + whole[6:]) is None
    assert gif_frames(b"GIF90a" + whole[6:]) is None
    assert gif_frames(whole[:-1]) is None  # no trailer
    for cut in range(6, len(whole) - 1):
        assert gif_frames(whole[:cut]) is None, cut
    bad_block = whole[:-1] + b"\x99\x3b"
    assert gif_frames(bad_block) is None


def test_gif_frames_rejects_non_bytes() -> None:
    with pytest.raises(ValueError):
        gif_frames("GIF89a")  # type: ignore[arg-type]


# ------------------------------------------------------------ network and imports


class _NoSocket:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise OSError("sockets are refused in this test")


def test_no_socket_is_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", _NoSocket)
    with pytest.raises(OSError):
        socket.socket()
    total = 0
    for name, url in (
        ("media_table_1990s.html", TABLE_URL),
        ("media_frameset.html", FRAMES_URL),
        ("media_wayback.html", WAYBACK_URL),
    ):
        total += len(extract_media(_fixture(name), url))
    assert total == 19
    assert gif_frames(_gif(3)) == 3
    assert parse_video_id("https://youtu.be/AbCdEfGhIj0") == ("youtube", "AbCdEfGhIj0")


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            base = node.module or ""
            names.add(base)
            if base == "pastsearch":
                names.update(f"pastsearch.{alias.name}" for alias in node.names)
    return names


def test_media_extract_imports_nothing_from_net() -> None:
    names = _imports(MODULE_PATH)
    assert not any(name == "pastsearch.net" or name.startswith("pastsearch.net.") for name in names)
    allowed = {"lxml", "lxml.etree", "lxml.html", "pastsearch.util"}
    for name in names:
        top = name.split(".")[0]
        assert top == "__future__" or top in sys.stdlib_module_names or name in allowed, name
    assert "pastsearch.util" in names


def test_the_import_check_sees_a_net_import(tmp_path: Path) -> None:
    fake = tmp_path / "fake.py"
    fake.write_text("from pastsearch.net import Net\nimport pastsearch.net\n", encoding="utf-8")
    assert {"pastsearch.net"} <= _imports(fake)
