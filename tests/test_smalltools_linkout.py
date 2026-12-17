"""linkout: link-outs are plain strings for a person to open; nothing is fetched."""

from __future__ import annotations

import socket

import pytest

from pastsearch import linkout
from pastsearch.linkout import KINDS, NOTES, LinkOut

URL = "https://www.example.com/page?a=1&b=2"


def _all_linkouts() -> list[LinkOut]:
    return [
        linkout.replay(URL, "20090501123000"),
        linkout.calendar(URL),
        linkout.save_page_form(URL),
        linkout.gifcities("dancing baby"),
        linkout.knowyourmeme("dancing baby"),
        linkout.archive_search("dancing baby"),
        linkout.timetravel(URL, "2009-05-01"),
        linkout.youtube_watch("dQw4w9WgXcQ"),
    ]


def test_every_kind_has_a_builder_and_a_note() -> None:
    made = _all_linkouts()
    assert sorted(lo.kind for lo in made) == sorted(KINDS)
    assert set(NOTES) == set(KINDS)
    for lo in made:
        assert lo.note == NOTES[lo.kind]
        assert lo.for_person is True
        assert "\n" not in lo.note and "—" not in lo.note


@pytest.mark.parametrize(
    ("made", "expected"),
    [
        (
            lambda: linkout.replay(URL, "20090501123000"),
            "https://web.archive.org/web/20090501123000/https://www.example.com/page?a=1&b=2",
        ),
        (
            lambda: linkout.replay(URL, "2009"),
            "https://web.archive.org/web/2009/https://www.example.com/page?a=1&b=2",
        ),
        (
            lambda: linkout.calendar(URL),
            "https://web.archive.org/web/*/https://www.example.com/page?a=1&b=2",
        ),
        (lambda: linkout.save_page_form(URL), "https://web.archive.org/save"),
        (
            lambda: linkout.gifcities("dancing baby"),
            "https://gifcities.org/search?q=dancing+baby",
        ),
        (
            lambda: linkout.knowyourmeme("dancing baby"),
            "https://knowyourmeme.com/search?q=dancing+baby",
        ),
        (
            lambda: linkout.archive_search("dancing baby"),
            "https://archive.org/search?query=dancing+baby",
        ),
        (
            lambda: linkout.timetravel(URL, "2009-05-01"),
            "https://timetravel.mementoweb.org/list/20090501000000/https://www.example.com/page?a=1&b=2",
        ),
        (
            lambda: linkout.timetravel(URL, "2009-05-01T12:30:00Z"),
            "https://timetravel.mementoweb.org/list/20090501123000/https://www.example.com/page?a=1&b=2",
        ),
        (
            lambda: linkout.youtube_watch("dQw4w9WgXcQ"),
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        ),
    ],
)
def test_the_shape_of_every_url(made: object, expected: str) -> None:
    assert made().url == expected  # type: ignore[operator]


def test_wayback_replay_url_matches_replay() -> None:
    assert linkout.wayback_replay_url(URL, "20090501") == linkout.replay(URL, "20090501").url


def test_no_linkout_url_is_a_save_request() -> None:
    for lo in _all_linkouts():
        assert not lo.url.startswith("https://web.archive.org/save/")
    form = linkout.save_page_form(URL)
    assert form.copy_text == URL
    assert "example.com" not in form.url


def test_spaces_and_quotes_are_quoted_in_urls() -> None:
    lo = linkout.calendar('http://example.com/a b"c')
    assert lo.url == "https://web.archive.org/web/*/http://example.com/a%20b%22c"
    replayed = linkout.wayback_replay_url("http://example.com/it's here", "20090501")
    assert replayed == "https://web.archive.org/web/20090501/http://example.com/it's%20here"
    assert linkout.save_page_form("http://example.com/a b").copy_text == (
        "http://example.com/a%20b"
    )


def test_an_already_escaped_url_is_not_escaped_twice() -> None:
    lo = linkout.calendar("http://example.com/a%20b?q=x+y")
    assert lo.url == "https://web.archive.org/web/*/http://example.com/a%20b?q=x+y"


def test_queries_are_stripped_and_quoted_with_quote_plus() -> None:
    lo = linkout.gifcities('  under "construction" & more  ')
    assert lo.url == "https://gifcities.org/search?q=under+%22construction%22+%26+more"
    assert linkout.archive_search("it's").url == "https://archive.org/search?query=it%27s"


@pytest.mark.parametrize("bad", ["", "   ", None, 7])
def test_empty_queries_are_refused(bad: object) -> None:
    for build in (linkout.gifcities, linkout.knowyourmeme, linkout.archive_search):
        with pytest.raises(ValueError):
            build(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad",
    [
        "ftp://example.com/file",
        "mailto:someone@example.com",
        "javascript:alert(1)",
        "example.com/page",
        "https://",
        "",
        None,
        "http://example.com/a\nb",
    ],
)
def test_non_http_urls_are_refused(bad: object) -> None:
    for build in (linkout.calendar, linkout.save_page_form):
        with pytest.raises(ValueError):
            build(bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        linkout.replay(bad, "20090501")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        linkout.timetravel(bad, "2009")  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", ["", "200", "200905011230001", "2009-05-01", "2009x", None, 2009])
def test_bad_timestamps_are_refused(bad: object) -> None:
    with pytest.raises(ValueError):
        linkout.wayback_replay_url(URL, bad)  # type: ignore[arg-type]


def test_an_unreadable_timetravel_date_is_refused() -> None:
    with pytest.raises(ValueError):
        linkout.timetravel(URL, "not a date")


@pytest.mark.parametrize(
    "bad", ["", "dQw4w9WgXc", "dQw4w9WgXcQQ", "dQw4w9WgX!Q", "dQw4w9WgXcQ\n", None, "../../etc/pa"]
)
def test_bad_video_ids_are_refused(bad: object) -> None:
    with pytest.raises(ValueError):
        linkout.youtube_watch(bad)  # type: ignore[arg-type]


def test_linkout_checks_its_fields_and_serialises() -> None:
    with pytest.raises(ValueError):
        LinkOut("not_a_kind", "https://example.com/", "note")
    with pytest.raises(ValueError):
        LinkOut("calendar", "", "note")
    lo = linkout.save_page_form(URL)
    assert lo.to_dict() == {
        "kind": "save_page_form",
        "url": "https://web.archive.org/save",
        "note": NOTES["save_page_form"],
        "for_person": True,
        "copy_text": URL,
    }


def test_the_save_form_note_says_pastsearch_never_submits() -> None:
    note = NOTES["save_page_form"]
    assert "paste" in note.lower()
    assert "never submits" in note


class _NoSocket:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("a socket was opened")


def test_no_socket_is_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", _NoSocket)
    with pytest.raises(AssertionError):
        socket.socket()  # the stand-in really refuses
    made = _all_linkouts()
    assert len(made) == len(KINDS)
