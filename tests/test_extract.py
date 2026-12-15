"""Tests for pastsearch.extract: text, title, dateline, links, blogroll, charsets, parked pages."""

from __future__ import annotations

import codecs
import socket
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from pastsearch import extract as extract_module
from pastsearch.extract import Extracted, decode_html, extract, looks_parked
from pastsearch.util import url_key

FIXTURES = Path(__file__).parent / "fixtures"
BLOG_2009_URL = "http://gadgetdiary.example/2009/05/six-weeks-with-netbook.html"
BLOG_2010_URL = "http://slowpixels.example/2010/03/08/the-ipad-five-weeks-after/"
PARKED_URL = "http://slowpixels.example/"


@pytest.fixture(autouse=True)
def network_attempts(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[object]]:
    """Refuse and record every attempt to reach the network: extraction must never fetch."""
    attempts: list[object] = []

    def refuse(*args: object, **kwargs: object) -> None:
        attempts.append(args)
        raise OSError("network disabled in tests")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    yield attempts
    assert attempts == [], "extraction tried to use the network"


def _raw(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


@pytest.fixture
def blog_2009() -> Extracted:
    return extract(_raw("blog_2009.html"), BLOG_2009_URL, "20090520083000")


@pytest.fixture
def blog_2010() -> Extracted:
    return extract(_raw("blog_2010_blogroll.html"), BLOG_2010_URL, "2010-03-15T12:00:00Z")


def _prose(sentences: int = 12) -> str:
    sentence = (
        "The harvest was late this year because the spring was cold and the rain came at "
        "the wrong time, so we picked the grapes in the second week of October. "
    )
    return sentence * sentences


# --------------------------------------------------------------------- title


def test_title_is_the_whole_title_element_when_the_h1_is_only_the_blog_name(
    blog_2009: Extracted, blog_2010: Extracted
) -> None:
    assert blog_2009.title == "Gadget Diary: Six weeks with a netbook"
    assert blog_2010.title == "The iPad, five weeks after the keynote \u00ab Slow Pixels"


def test_title_from_trafilatura_when_it_is_not_part_of_the_title_element() -> None:
    page = (
        "<html><head><title>Home</title></head><body><h1>Notes on the 2008 harvest</h1>"
        f"<p>{_prose()}</p></body></html>"
    )
    assert extract(page, "http://vineyard.example/notes.html").title == (
        "Notes on the 2008 harvest"
    )


# ---------------------------------------------------------------------- text


def test_text_has_the_post_but_not_its_comments(blog_2009: Extracted, blog_2010: Extracted) -> None:
    assert "The battery is the real story." in blog_2009.text
    assert "It is the computer I actually carry." in blog_2009.text
    assert "The screen is what I keep coming back to." in blog_2010.text
    # Comments can be written years after the post, and the text is dated by the
    # post's dateline, so they stay out of it.
    assert "Glad it works for you." not in blog_2009.text
    assert "Colour comics are the reason I am getting one." not in blog_2010.text


def test_a_comment_written_years_later_is_not_dated_by_the_post() -> None:
    page = (
        "<html><head><title>Netbooks</title>"
        '<meta property="article:published_time" content="2009-05-01T10:00:00Z"></head><body>'
        f'<div class="post"><h1>Netbooks</h1><p>{_prose(6)}</p></div>'
        '<div id="comments" class="comments"><ol class="commentlist"><li class="comment">'
        "<p>Bob said on March 3, 2014: Who still uses this? The iPhone 6 and Chrome made "
        "all of this obsolete years ago.</p></li></ol></div></body></html>"
    )
    result = extract(page, "http://oldblog.example/netbooks.html", "20150310000000")
    assert result.dateline == "2009-05-01"
    assert "iPhone 6" not in result.text and "obsolete" not in result.text
    assert "harvest" in result.text


@pytest.mark.parametrize(
    "fixture_name, markers",
    [
        (
            "blog_2009",
            ["scriptmarker", "stylemarker", "UA-0000000", "_trackerAccount", "font:", "{"],
        ),
        ("blog_2010", ["scriptmarker", "stylemarker", "jQuery", "kubrickbg", "{"]),
    ],
)
def test_text_has_no_script_or_style_content(
    fixture_name: str, markers: list[str], request: pytest.FixtureRequest
) -> None:
    text = request.getfixturevalue(fixture_name).text
    for marker in markers:
        assert marker not in text


def test_text_keeps_link_words_but_not_link_markup(blog_2010: Extracted) -> None:
    assert "I wrote live notes from the keynote on the day" in blog_2010.text
    assert "](" not in blog_2010.text
    assert "http" not in blog_2010.text


def test_text_lines_are_clean(blog_2009: Extracted, blog_2010: Extracted) -> None:
    for text in (blog_2009.text, blog_2010.text):
        for line in text.split("\n"):
            assert line == line.strip()
            assert "  " not in line
    # The source wraps lines inside paragraphs; the text does not.
    assert "with the wireless switched on and the screen turned down" in blog_2009.text


def test_stdlib_fallback_when_trafilatura_finds_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(extract_module.trafilatura, "extract", lambda *a, **k: None)
    result = extract(_raw("blog_2009.html"), BLOG_2009_URL, "20090520083000")
    assert "The battery is the real story." in result.text
    assert "scriptmarker" not in result.text
    assert "stylemarker" not in result.text
    assert result.title == "Gadget Diary: Six weeks with a netbook"
    assert result.dateline == "2009-05-12"
    assert result.n_words == len(result.text.split())


def test_a_failing_trafilatura_or_htmldate_is_not_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("library bug")

    monkeypatch.setattr(extract_module.trafilatura, "extract", boom)
    monkeypatch.setattr(extract_module.htmldate, "find_date", boom)
    result = extract(_raw("blog_2010_blogroll.html"), BLOG_2010_URL, "2010-03-15")
    assert "The screen is what I keep coming back to." in result.text
    assert result.dateline is None
    assert "http://inkandbattery.example/" in result.blogroll


# ------------------------------------------------------------------ dateline


def test_dateline_is_the_day_the_page_was_written(
    blog_2009: Extracted, blog_2010: Extracted
) -> None:
    assert blog_2009.dateline == "2009-05-12"
    assert blog_2010.dateline == "2010-03-08"


@pytest.mark.parametrize(
    "name, url, capture_ts",
    [
        ("blog_2009.html", BLOG_2009_URL, "20090510"),
        ("blog_2009.html", BLOG_2009_URL, "2009-05-11T23:59:59Z"),
        ("blog_2010_blogroll.html", BLOG_2010_URL, "2010-03-01T12:00:00Z"),
        ("blog_2010_blogroll.html", BLOG_2010_URL, "20100307120000"),
    ],
)
def test_a_dateline_later_than_the_capture_is_rejected(
    name: str, url: str, capture_ts: str
) -> None:
    dateline = extract(_raw(name), url, capture_ts).dateline
    capture_day = f"{capture_ts[:4]}-{capture_ts[4:6]}-{capture_ts[6:8]}"
    if "-" in capture_ts:
        capture_day = capture_ts[:10]
    assert dateline is None or dateline <= capture_day


def test_a_dateline_on_the_capture_day_is_kept() -> None:
    # Captured at 06:00 on the day the post went up at 09:15: day precision keeps it.
    result = extract(_raw("blog_2010_blogroll.html"), BLOG_2010_URL, "2010-03-08T06:00:00Z")
    assert result.dateline == "2010-03-08"


def test_a_page_with_no_date_has_no_dateline_and_never_today() -> None:
    page = (
        "<html><head><title>Tea notes</title></head><body><h1>Tea notes</h1>"
        "<p>Green tea wants cooler water than black tea, and it turns bitter when it steeps "
        "too long. Oolong sits between the two and forgives more mistakes than either.</p>"
        "</body></html>"
    )
    today = {datetime.now(UTC).strftime("%Y-%m-%d"), datetime.now().strftime("%Y-%m-%d")}
    for capture_ts in (None, "20090601000000"):
        dateline = extract(page, "http://teanotes.example/notes.html", capture_ts).dateline
        assert dateline is None
        assert dateline not in today


def test_an_unreadable_capture_ts_is_ignored() -> None:
    result = extract(_raw("blog_2009.html"), BLOG_2009_URL, "not a date")
    assert result.dateline == "2009-05-12"


# --------------------------------------------------------------------- links


def test_outlinks_are_absolute_deduplicated_and_in_page_order(blog_2009: Extracted) -> None:
    assert blog_2009.outlinks == [
        "http://gadgetdiary.example/",
        "http://gadgetdiary.example/search/label/netbooks",
        "http://www.batterytest.example/reviews/netbooks-2009.html",
        "http://gadgetdiary.example/2009/04/first-look-at-eee-pc.html",
        "https://secure.shop.example/netbook?model=1000HE&ref=diary",
        "http://forum.netbookusers.example/viewtopic.php?t=4411",
        "http://gadgetdiary.example/2009_05_01_archive.html",
        "http://gadgetdiary.example/2009_04_01_archive.html",
        "http://www.blogger.com/",
    ]


@pytest.mark.parametrize("fixture_name", ["blog_2009", "blog_2010"])
def test_outlinks_have_no_fragments_mailto_javascript_or_self_links(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    result = request.getfixturevalue(fixture_name)
    page_url = BLOG_2009_URL if fixture_name == "blog_2009" else BLOG_2010_URL
    assert result.outlinks
    for link in result.outlinks:
        assert link.startswith(("http://", "https://"))
        assert "#" not in link
        assert "mailto:" not in link and "javascript:" not in link
    keys = [url_key(link) for link in result.outlinks]
    assert len(keys) == len(set(keys))
    assert url_key(page_url) not in keys


def test_relative_links_resolve_against_the_page(blog_2010: Extracted) -> None:
    assert "http://slowpixels.example/2010/01/27/live-notes-from-the-keynote/" in (
        blog_2010.outlinks
    )
    assert "http://slowpixels.example/tag/ipad/" in blog_2010.outlinks
    assert "http://ebookblog.example/2010/02/kindle-price/" in blog_2010.outlinks


def test_links_resolve_against_base_href_and_include_areas_and_frames() -> None:
    page = (
        '<html><head><base href="http://mirror.example/docs/"></head><body>'
        '<a href="page.html">a page</a> <a href=" /top.html ">top</a>'
        '<map name="m"><area href="map-target.html" shape="rect" coords="0,0,1,1"></map>'
        '<a href="ftp://files.example/x.zip">ftp</a> <a href="data:text/html,hi">data</a>'
        '<a href="http://[::1">broken</a> <a>no href</a> <a href="">empty</a>'
        "</body></html>"
    )
    result = extract(page, "http://www.original.example/start.html")
    assert result.outlinks == [
        "http://mirror.example/docs/page.html",
        "http://mirror.example/top.html",
        "http://mirror.example/docs/map-target.html",
    ]
    frames = (
        "<html><head><title>Framed</title></head><frameset cols='20%,80%'>"
        "<frame src='nav.html'><frame src='http://other.example/main.html'></frameset></html>"
    )
    assert extract(frames, "http://framed.example/index.html").outlinks == [
        "http://framed.example/nav.html",
        "http://other.example/main.html",
    ]


# ------------------------------------------------------------------ blogroll


def test_blogroll_is_the_sidebars_links_to_other_sites(blog_2010: Extracted) -> None:
    assert blog_2010.blogroll == [
        "http://inkandbattery.example/",
        "http://www.tabletjournal.example/blog/",
        "http://quietscreens.example/",
        "http://wordpress.org/",
    ]
    assert set(blog_2010.blogroll) <= set(blog_2010.outlinks)
    # Same-site sidebar links, and other-site links in the post or the comments, are not blogroll.
    assert "http://slowpixels.example/about/" not in blog_2010.blogroll
    assert "http://www.readerforum.example/viewtopic.php?t=8812" not in blog_2010.blogroll
    assert "http://www.otherreader.example/" not in blog_2010.blogroll


def test_a_blog_without_a_link_list_has_no_blogroll(blog_2009: Extracted) -> None:
    assert blog_2009.blogroll == []


def test_blogroll_ignores_layout_flags_and_finds_widget_link_lists() -> None:
    page = (
        '<html><body class="right-sidebar"><div id="wrapper" class="has-sidebar">'
        f'<div class="entry"><p>{_prose(4)} See <a href="http://cited.example/post">this post</a>.</p></div>'
        '<div id="primary" class="widget-area"><ul><li class="widget_links"><h3>Friends</h3>'
        '<a href="http://friend-one.example/">One</a> <a href="http://friend-two.example/">Two</a>'
        "</li></ul></div></div></body></html>"
    )
    result = extract(page, "http://myblog.example/2008/10/harvest.html")
    assert result.blogroll == ["http://friend-one.example/", "http://friend-two.example/"]
    assert "http://cited.example/post" in result.outlinks


# ------------------------------------------------------------------- decoding


def test_decode_html_uses_a_latin1_header() -> None:
    raw = "<p>Caf\u00e9 cr\u00e8me</p>".encode("latin-1")
    assert "Caf\u00e9 cr\u00e8me" in decode_html(raw, "text/html; charset=ISO-8859-1")
    # As in browsers, a latin-1 label means windows-1252: curly quotes survive.
    curly = decode_html(b"\x93quoted\x94", 'text/html; charset="iso-8859-1"')
    assert curly == "\u201cquoted\u201d"


def test_decode_html_uses_a_meta_charset() -> None:
    page = (
        '<html><head><meta charset="windows-1251"><title>\u0411\u043b\u043e\u0433</title>'
        "</head><body><p>\u041f\u0440\u0438\u0432\u0435\u0442, \u043c\u0438\u0440</p></body></html>"
    )
    hello_world = "\u041f\u0440\u0438\u0432\u0435\u0442, \u043c\u0438\u0440"
    assert hello_world in decode_html(page.encode("cp1251"))
    equiv = (
        '<html><head><meta http-equiv="Content-Type" content="text/html; charset=koi8-r">'
        "</head><body><p>\u0414\u043e\u0431\u0440\u044b\u0439 \u0434\u0435\u043d\u044c</p>"
        "</body></html>"
    )
    assert "\u0414\u043e\u0431\u0440\u044b\u0439" in decode_html(equiv.encode("koi8-r"), None)


def test_decode_html_header_wins_over_meta_and_bom_wins_over_both() -> None:
    raw = '<meta charset="utf-8"><p>Caf\u00e9</p>'.encode("latin-1")
    assert "Caf\u00e9" in decode_html(raw, "text/html; charset=iso-8859-1")
    with_bom = codecs.BOM_UTF8 + "<p>caf\u00e9</p>".encode()
    decoded = decode_html(with_bom, "text/html; charset=iso-8859-1")
    assert decoded == "<p>caf\u00e9</p>"


def test_decode_html_survives_broken_bytes_and_bad_labels() -> None:
    broken = b"<p>ok \xff\xfe\xfd broken \xc3</p>"
    for content_type in (None, "text/html; charset=utf-8", "text/html; charset=no-such-thing"):
        text = decode_html(broken, content_type)
        assert text.startswith("<p>ok ") and "broken" in text and "\ufffd" in text
    # An unknown or refused label falls through to UTF-8.
    assert decode_html("caf\u00e9".encode(), "text/html; charset=x-bogus") == "caf\u00e9"
    assert decode_html(b"+ADw-p+AD4-", "text/html; charset=utf-7") == "+ADw-p+AD4-"
    assert decode_html(b"abc", "text/html; charset=hex") == "abc"
    assert decode_html(b"") == ""


def test_extract_reads_bytes_in_their_declared_charset() -> None:
    page = (
        '<html><head><meta charset="windows-1251"><title>\u0411\u043b\u043e\u0433</title></head>'
        "<body><p>\u041f\u0440\u0438\u0432\u0435\u0442, \u043c\u0438\u0440. "
        "\u042d\u0442\u043e \u043c\u043e\u0439 \u0431\u043b\u043e\u0433.</p></body></html>"
    )
    result = extract(page.encode("cp1251"), "http://blog.example/")
    assert "\u041f\u0440\u0438\u0432\u0435\u0442, \u043c\u0438\u0440" in result.text
    assert result.title == "\u0411\u043b\u043e\u0433"


# --------------------------------------------------------- input robustness


def test_bytes_and_str_input_give_the_same_result() -> None:
    raw = _raw("blog_2010_blogroll.html")
    from_bytes = extract(raw, BLOG_2010_URL, "2010-03-15")
    from_str = extract(raw.decode("utf-8"), BLOG_2010_URL, "2010-03-15")
    assert from_bytes == from_str
    assert from_bytes.text


@pytest.mark.parametrize("empty", [b"", "", "   \n\t  ", b"\x00\x00\x00"])
def test_empty_input_gives_an_empty_result(empty: bytes | str) -> None:
    assert extract(empty, "http://empty.example/") == Extracted()


@pytest.mark.parametrize(
    "junk",
    [
        bytes(range(256)) * 8,
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x01\x00",
        "<<<>>><a href=",
        "<title>never closed",
        "<script>var x = 1; // never closed",
        "<html>" + "<div>" * 3000 + "deep" + "</div>" * 10,
        "<?xml version='1.0' encoding='iso-8859-1'?><html><body><p>xml prolog</p></body></html>",
        "http://example.com/not-html-just-an-address",
        "lone surrogate \ud800 here",
        "<a href='http://[::1'>bad host</a><a href='javascript:alert(1)'>js</a>",
    ],
)
def test_garbage_input_does_not_raise(junk: bytes | str, network_attempts: list[object]) -> None:
    for url in ("http://junk.example/page.html", "", "not a url"):
        result = extract(junk, url, "20090101000000")
        assert isinstance(result, Extracted)
        assert isinstance(result.text, str)
        assert result.n_words == len(result.text.split())
        assert 0.0 <= result.link_density <= 1.0
        assert all(link.startswith(("http://", "https://")) for link in result.outlinks)
    assert network_attempts == []


# --------------------------------------------------------- language, counts


def test_language_is_declared_or_guessed(blog_2009: Extracted, blog_2010: Extracted) -> None:
    assert blog_2009.lang == "en"
    assert blog_2010.lang == "en"  # from lang="en-US"
    german = '<html lang="de-DE"><body><p>Die Ernte war in diesem Jahr sp\u00e4t.</p></body></html>'
    assert extract(german, "http://weinberg.example/").lang == "de"
    assert extract(f"<p>{_prose()}</p>", "http://vineyard.example/").lang == "en"
    undeclared_german = (
        "<p>" + "Die Ernte war in diesem Jahr sp\u00e4t, weil der Fr\u00fchling kalt war. " * 6
    )
    assert extract(undeclared_german + "</p>", "http://weinberg.example/").lang is None


def test_word_count_and_link_density_are_sane(blog_2009: Extracted, blog_2010: Extracted) -> None:
    for result in (blog_2009, blog_2010):
        assert result.n_words == len(result.text.split())
        assert 200 < result.n_words < 1000
        assert 0.0 < result.link_density < 0.5

    link_farm = "<html><body><ul>" + "".join(
        f'<li><a href="http://site{i}.example/">Some site number {i}</a></li>' for i in range(30)
    )
    farm = extract(link_farm + "</ul></body></html>", "http://farm.example/")
    assert farm.link_density > 0.9
    assert len(farm.outlinks) == 30

    plain = extract(f"<html><body><p>{_prose()}</p></body></html>", "http://vineyard.example/")
    assert plain.link_density == 0.0
    assert plain.n_words == len(_prose().split())


# ------------------------------------------------------------- parked pages


def test_the_parked_fixture_looks_parked() -> None:
    html = _raw("parked.html").decode("utf-8")
    assert looks_parked(html, PARKED_URL) is True
    assert looks_parked(extract(html, PARKED_URL).text, PARKED_URL) is True


@pytest.mark.parametrize(
    "name, url",
    [("blog_2009.html", BLOG_2009_URL), ("blog_2010_blogroll.html", BLOG_2010_URL)],
)
def test_the_blogs_do_not_look_parked(name: str, url: str) -> None:
    html = _raw(name).decode("utf-8")
    assert looks_parked(html, url) is False
    assert looks_parked(extract(html, url).text, url) is False


def test_parked_signals_add_up_and_one_is_not_enough() -> None:
    url = "http://lostblog.example/"
    assert looks_parked("This domain may be for sale. Buy this domain today.", url) is True
    service_only = (
        "<html><head><script src='http://www.sedoparking.com/frmpark/lostblog.example/park.js'>"
        "</script></head><body></body></html>"
    )
    assert looks_parked(service_only, url) is True
    # A real post that quotes the phrase once is not a parked page.
    post = (
        "<html><body><p>My old domain lapsed last spring, and now the page says this domain is "
        f"for sale, which stings a little. {_prose(3)}</p></body></html>"
    )
    assert looks_parked(post, url) is False
    # Nor is a long page, whatever it says.
    long_page = "This domain is for sale. Related searches. Sponsored listings. " + _prose(25)
    assert looks_parked(long_page, url) is False
    assert looks_parked("", url) is False
    assert looks_parked("   ", url) is False


# ------------------------------------------- fixes from the adversarial review


@pytest.mark.parametrize(
    "sentence",
    [
        "Back in 1998 I had a Nokia and it was the best phone I ever owned.",
        "My first phone arrived on May 1, 2004, and I still remember the box.",
        "Copyright 2003-2015 Small Phone Notes. All rights reserved.",
    ],
)
def test_a_date_only_in_the_running_text_is_not_a_dateline(sentence: str) -> None:
    page = (
        "<html><head><title>Phones</title></head><body>"
        f"<div><p>{_prose(3)}</p><p>{sentence}</p></div></body></html>"
    )
    assert extract(page, "http://phones.example/notes.html", "20150310000000").dateline is None


def test_archive_replay_links_lead_to_the_sites_they_replay() -> None:
    page = (
        "<html><body>"
        f'<div class="post"><p>{_prose(3)} <a href="http://news.example.org/story">news</a></p></div>'
        '<div id="blogroll"><ul>'
        '<li><a href="/web/20090101000000/http://friend.example.org/">Friend</a></li>'
        '<li><a href="https://web.archive.org/web/20090101000000/http://pal.example.net/">Pal</a></li>'
        '<li><a href="https://web.archive.org/">The Wayback Machine</a></li>'
        "</ul></div></body></html>"
    )
    result = extract(page, "http://blog.example.com/post.html")
    assert result.outlinks == [
        "http://news.example.org/story",
        "http://friend.example.org/",
        "http://pal.example.net/",
    ]
    assert result.blogroll == ["http://friend.example.org/", "http://pal.example.net/"]


def test_a_page_read_through_its_replay_link_resolves_against_the_original() -> None:
    page = (
        "<html><body>"
        f'<p>{_prose(3)} <a href="other.html">other</a> <a href="/about/">about</a></p>'
        "</body></html>"
    )
    replay = "https://web.archive.org/web/20090101000000/http://blog.example.com/2009/post.html"
    result = extract(page, replay)
    assert result.outlinks == [
        "http://blog.example.com/2009/other.html",
        "http://blog.example.com/about/",
    ]


@pytest.mark.parametrize(
    "wrapper",
    ["content-sidebar", "content-sidebar-wrap", "sidebar-right", "layout-with-sidebar",
     "page-links-wrapper"],
)  # fmt: skip
@pytest.mark.parametrize(
    "post",
    ['<div class="post">{}</div>', "<article>{}</article>", '<main class="content">{}</main>'],
)
def test_a_layout_wrapper_named_after_its_sidebar_is_not_a_blogroll(
    wrapper: str, post: str
) -> None:
    body = post.format(f'<p>{_prose(3)} <a href="http://news.example.org/story">a story</a></p>')
    page = (
        f'<html><body><div id="container" class="{wrapper}">{body}'
        '<div class="side"><ul class="xoxo blogroll">'
        '<li><a href="http://friend.example.net/">Friend</a></li></ul></div>'
        "</div></body></html>"
    )
    result = extract(page, "http://blog.example.com/post.html")
    assert result.blogroll == ["http://friend.example.net/"]
    assert "http://news.example.org/story" in result.outlinks
