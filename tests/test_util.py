from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from pastsearch.util import (
    end_of_day,
    host_matches,
    host_of,
    in_window,
    now_utc,
    parse_date,
    same_site,
    sha1_b32,
    to_iso,
    to_ts14,
    to_ymd,
    unwrap_archive_url,
    url_key,
)


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


# ----------------------------------------------------------------------- now_utc


def test_now_utc_is_aware_utc_and_current() -> None:
    now = now_utc()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)
    assert abs(now - datetime.now(UTC)) < timedelta(seconds=5)


# -------------------------------------------------------------------- parse_date


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2009", utc(2009, 1, 1)),
        ("2009-05", utc(2009, 5, 1)),
        ("2009-05-01", utc(2009, 5, 1)),
        ("2009-05-01T12:30:00Z", utc(2009, 5, 1, 12, 30)),
        ("2009-05-01T12:30Z", utc(2009, 5, 1, 12, 30)),
        ("2009-05-01T12:30:15", utc(2009, 5, 1, 12, 30, 15)),  # naive means UTC
        ("2009-05-01 12:30:15", utc(2009, 5, 1, 12, 30, 15)),  # space for the T
        ("2009-05-01t12:30:15z", utc(2009, 5, 1, 12, 30, 15)),  # case does not matter
        ("2009-05-01T12:30:00+02:00", utc(2009, 5, 1, 10, 30)),
        ("2009-05-01T12:30:00-0500", utc(2009, 5, 1, 17, 30)),
        ("2009-05-01T12:30:00+02", utc(2009, 5, 1, 10, 30)),
        ("2009-05-01T23:30:00-05:00", utc(2009, 5, 2, 4, 30)),  # crosses into the next UTC day
        ("2009-05-01T12:30:00.250Z", datetime(2009, 5, 1, 12, 30, 0, 250000, tzinfo=UTC)),
        ("2009-05-01T12:30:00,5Z", datetime(2009, 5, 1, 12, 30, 0, 500000, tzinfo=UTC)),
        ("20090501T123000Z", utc(2009, 5, 1, 12, 30)),  # ISO basic form
        ("20090501T123000+0200", utc(2009, 5, 1, 10, 30)),
        ("  2009-05-01  ", utc(2009, 5, 1)),  # surrounding blanks are ignored
        ("2008-02-29", utc(2008, 2, 29)),  # a leap day
        ("2009-05-01T23:59:60Z", utc(2009, 5, 1, 23, 59, 59)),  # a leap second is clamped
    ],
)
def test_parse_date_iso_forms(text: str, expected: datetime) -> None:
    assert parse_date(text) == expected


@pytest.mark.parametrize(
    ("digits", "expected"),
    [
        ("2009", utc(2009, 1, 1)),
        ("200905", utc(2009, 5, 1)),
        ("20090501", utc(2009, 5, 1)),
        ("2009050112", utc(2009, 5, 1, 12)),
        ("200905011230", utc(2009, 5, 1, 12, 30)),
        ("20090501123045", utc(2009, 5, 1, 12, 30, 45)),
        # The stray "00" in some year-2000 CDX rows is repaired as the wayback package does.
        ("20000008241731", utc(2000, 8, 24, 17, 31)),
        ("20000800241731", utc(2000, 8, 24, 17, 31)),
    ],
)
def test_parse_date_wayback_timestamps(digits: str, expected: datetime) -> None:
    assert parse_date(digits) == expected


def test_parse_date_whole_numbers_are_read_by_their_digits() -> None:
    assert parse_date(2009) == utc(2009, 1, 1)
    assert parse_date(20090501) == utc(2009, 5, 1)
    assert parse_date(20090501123045) == utc(2009, 5, 1, 12, 30, 45)
    # Never Unix seconds: 1241136000 has 10 digits but is not a valid YYYYMMDDhh.
    assert parse_date(1241136000) is None


def test_parse_date_datetime_and_date_objects() -> None:
    naive = datetime(2009, 5, 1, 12, 30)
    assert parse_date(naive) == utc(2009, 5, 1, 12, 30)
    assert parse_date(naive).tzinfo is not None

    plus_two = datetime(2009, 5, 1, 12, 30, tzinfo=timezone(timedelta(hours=2)))
    result = parse_date(plus_two)
    assert result == utc(2009, 5, 1, 10, 30)
    assert result.utcoffset() == timedelta(0)

    assert parse_date(date(2009, 5, 1)) == utc(2009, 5, 1)


def test_parse_date_results_are_always_utc() -> None:
    for value in ("2009", "2009-05-01T12:30:00+02:00", "20090501", datetime(2009, 5, 1)):
        parsed = parse_date(value)
        assert parsed is not None
        assert parsed.utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "",
        "   ",
        "yesterday",
        "not a date",
        "2009-13-01",  # no month 13
        "2009-02-29",  # 2009 is not a leap year
        "2009-04-31",
        "2009-05-01T25:00:00Z",
        "2009-05-01T12:60:00Z",
        "2009-05-01T12:30:00+25:00",  # not a real offset
        "2009-5-1",  # not ISO-8601
        "05/01/2009",
        "2009-05-01Z",  # a zone without a time of day
        "20090230",  # Wayback timestamp of an impossible day
        "20091301",
        "200",  # too short
        "20095",  # odd digit counts are not timestamps
        "2009050",
        "200905011",
        "200905011230451",  # too long
        "0000",  # there is no year 0
        "2009-05-01T12:30:00Zjunk",
        True,  # a bool is not a number here
        False,
        12.5,
        [],
        {},
        object(),
    ],
)
def test_parse_date_bad_input_gives_none(bad: object) -> None:
    assert parse_date(bad) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("value", "expected_end"),
    [
        ("2009", utc(2009, 12, 31, 23, 59, 59)),
        ("2008-02", utc(2008, 2, 29, 23, 59, 59)),  # leap February
        ("2009-02", utc(2009, 2, 28, 23, 59, 59)),
        ("2009-04", utc(2009, 4, 30, 23, 59, 59)),
        ("2009-05-01", utc(2009, 5, 1, 23, 59, 59)),
        ("2009050112", utc(2009, 5, 1, 12, 59, 59)),
        ("200905011230", utc(2009, 5, 1, 12, 30, 59)),
        ("2009-05-01T12:30:15Z", utc(2009, 5, 1, 12, 30, 15)),  # an instant stays as it is
    ],
)
def test_parse_date_end_gives_the_last_second_of_the_period(
    value: str, expected_end: datetime
) -> None:
    assert parse_date(value, end=True) == expected_end


# --------------------------------------------------------- to_iso / to_ts14 / to_ymd


def test_to_iso_forms() -> None:
    assert to_iso(utc(2009, 5, 1, 12, 30)) == "2009-05-01T12:30:00Z"
    assert to_iso("20090501123000") == "2009-05-01T12:30:00Z"
    assert to_iso("2009-05-01") == "2009-05-01T00:00:00Z"
    assert to_iso("2009-05-01T12:30:00+02:00") == "2009-05-01T10:30:00Z"
    assert to_iso(datetime(2009, 5, 1, 12, 30, 0, 999999, tzinfo=UTC)) == "2009-05-01T12:30:00Z"
    assert to_iso(datetime(999, 1, 2, tzinfo=UTC)) == "0999-01-02T00:00:00Z"  # zero-padded year


def test_to_ts14_forms() -> None:
    assert to_ts14("2009-05-01T12:30:00+02:00") == "20090501103000"
    assert to_ts14("2009-05-01") == "20090501000000"
    assert to_ts14("2009") == "20090101000000"
    assert to_ts14(utc(2009, 5, 1, 1, 2, 3)) == "20090501010203"
    assert to_ts14("20090501123045") == "20090501123045"


def test_to_ymd_uses_the_utc_day() -> None:
    assert to_ymd("2009-05-01") == "20090501"
    assert to_ymd("2009-05-01T23:30:00-05:00") == "20090502"
    assert to_ymd("20090501123045") == "20090501"


@pytest.mark.parametrize("bad", [None, "", "junk", "2009-02-30", "20095"])
def test_formatters_give_none_for_bad_input(bad: object) -> None:
    assert to_iso(bad) is None  # type: ignore[arg-type]
    assert to_ts14(bad) is None  # type: ignore[arg-type]
    assert to_ymd(bad) is None  # type: ignore[arg-type]


def test_round_trips_between_forms() -> None:
    moment = utc(2009, 5, 1, 12, 30, 45)
    assert parse_date(to_ts14(moment)) == moment
    assert parse_date(to_iso(moment)) == moment
    assert to_ts14(to_iso("20090501123045")) == "20090501123045"


# -------------------------------------------------------------------- end_of_day


def test_end_of_day() -> None:
    assert end_of_day("2009-05-01") == utc(2009, 5, 1, 23, 59, 59)
    assert end_of_day(utc(2009, 5, 1, 8, 15)) == utc(2009, 5, 1, 23, 59, 59)
    assert end_of_day(date(2009, 5, 1)) == utc(2009, 5, 1, 23, 59, 59)
    # The UTC day of the value, not the local one.
    assert end_of_day("2009-05-01T23:00:00-05:00") == utc(2009, 5, 2, 23, 59, 59)
    result = end_of_day(datetime(2009, 5, 1, 1, 2, 3, 456789, tzinfo=UTC))
    assert result is not None and result.microsecond == 0
    assert end_of_day(None) is None
    assert end_of_day("junk") is None


# --------------------------------------------------------------------- in_window


def test_in_window_bounds_are_inclusive() -> None:
    assert in_window("2009-05-01T00:00:00Z", "2009-05-01", "2009-05-31")
    assert in_window("2009-05-31T23:59:59Z", "2009-05-01", "2009-05-31")
    assert in_window("2009-05-15", "2009-05-01", "2009-05-31")


def test_in_window_date_only_upper_bound_covers_the_whole_day() -> None:
    assert in_window("2009-05-31T18:00:00Z", "2009-05-01", "2009-05-31")
    assert in_window("20090531235959", None, "20090531")
    assert not in_window("2009-06-01T00:00:00Z", "2009-05-01", "2009-05-31")
    # A bound that has been parsed already (midnight) still means the whole day.
    assert in_window("2009-05-31T12:00:00Z", None, utc(2009, 5, 31))
    assert in_window("2009-05-31T12:00:00Z", None, date(2009, 5, 31))


def test_in_window_outside() -> None:
    assert not in_window("2009-04-30T23:59:59Z", "2009-05-01", "2009-05-31")
    assert not in_window("2010-01-01", "2009-01-01", "2009-12-31")


def test_in_window_partial_bounds_cover_their_whole_period() -> None:
    assert in_window("2009-12-31T23:59:59Z", "2009", "2009")
    assert in_window("2009-01-01T00:00:00Z", "2009", "2009")
    assert not in_window("2010-01-01T00:00:00Z", "2009", "2009")
    assert in_window("2008-02-29T12:00:00Z", "2008-02", "2008-02")
    assert not in_window("2008-03-01T00:00:00Z", "2008-02", "2008-02")


def test_in_window_upper_bound_with_a_time_is_an_instant() -> None:
    assert in_window("2009-05-01T12:00:00Z", None, "2009-05-01T12:00:00Z")
    assert not in_window("2009-05-01T12:00:01Z", None, "2009-05-01T12:00:00Z")


def test_in_window_open_bounds() -> None:
    assert in_window("2009-05-01", None, None)
    assert in_window("2009-05-01", "", "  ")
    assert in_window("1996-05-01", None, "2009-05-01")
    assert in_window("2030-05-01", "2009-05-01", None)


def test_in_window_mixed_forms() -> None:
    assert in_window("20090515093000", "2009-05-01", "2009-05-31")
    assert in_window(utc(2009, 5, 15), "200905", "200905")
    # The offset is applied before comparing: 2009-05-31T22:00-05:00 is June 1 in UTC.
    assert not in_window("2009-05-31T22:00:00-05:00", "2009-05-01", "2009-05-31")


def test_in_window_unreadable_value_or_bound_is_never_inside() -> None:
    assert not in_window(None, None, None)
    assert not in_window("junk", None, None)
    assert not in_window("2009-05-01", "junk", None)
    assert not in_window("2009-05-01", None, "2009-02-30")


# ------------------------------------------------------------------------ host_of


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("http://www.Example.com:8080/Path", "example.com"),
        ("https://user:secret@Sub.Example.COM./x", "sub.example.com"),
        ("example.com/page", "example.com"),
        ("example.com:8080/x", "example.com"),
        ("example.com", "example.com"),
        ("//cdn.example.com/lib.js", "cdn.example.com"),
        ("HTTP://WWW.EXAMPLE.COM", "example.com"),
        ("http://www.com/", "www.com"),  # "www.com" is a site of its own
        ("http://www2.example.com/", "www2.example.com"),  # only a literal "www." is dropped
        ("http://example.com?q=1", "example.com"),
        ("http://example.com#top", "example.com"),
        ("http://bücher.de/", "xn--bcher-kva.de"),  # IDN to punycode
        ("http://192.168.0.1:8000/", "192.168.0.1"),
        ("http://[::1]:8000/", "::1"),
        (" \thttp://example.com/a\n", "example.com"),
    ],
)
def test_host_of(url: str, host: str) -> None:
    assert host_of(url) == host


@pytest.mark.parametrize(
    "url",
    [
        "",
        "/relative/path",
        "?q=1",
        "mailto:someone@example.com",
        "javascript:void(0)",
        "tel:+15555550100",
        "urn:isbn:0451450523",
        "http://",
        "http://exa mple.com/",
        "http://[::1/",
        None,
    ],
)
def test_host_of_without_a_host(url: object) -> None:
    assert host_of(url) == ""  # type: ignore[arg-type]


# ------------------------------------------------------------------------ url_key


def test_url_key_contract_example() -> None:
    assert url_key("http://www.example.com/path?query") == "com,example)/path?query"


def test_url_key_reverses_host_labels() -> None:
    assert url_key("http://blog.example.co.uk/") == "uk,co,example,blog)/"
    assert url_key("http://example.com") == "com,example)/"


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("https://Example.com/Path/", "http://www.example.com/path"),
        ("example.com/path#fragment", "http://example.com/path"),
        ("http://example.com/?b=2&a=1", "http://example.com/?a=1&b=2"),
        ("http://example.com:80/x", "https://example.com:443/x"),
        ("http://example.com/x", "http://example.com:80/x"),
        ("http://example.com/%7Euser", "http://example.com/~user"),
        ("http://example.com/a b", "http://example.com/a%20b"),
        ("http://example.com/Über", "http://example.com/%C3%9Cber"),
        ("http://example.com/x?a=1&&b=2", "http://example.com/x?b=2&a=1"),
        ("http://example.com/x?", "http://example.com/x"),
    ],
)
def test_url_key_same_page_same_key(a: str, b: str) -> None:
    assert url_key(a) == url_key(b)
    assert url_key(a) != ""


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("http://example.com/a", "http://example.com/b"),
        ("http://example.com/x?a=1", "http://example.com/x?a=2"),
        ("http://example.com/x", "http://example.com:8080/x"),
        ("http://a.example.com/", "http://b.example.com/"),
        ("http://example.com/", "http://example.org/"),
    ],
)
def test_url_key_different_pages_differ(a: str, b: str) -> None:
    assert url_key(a) != url_key(b)


def test_url_key_ports_and_addresses() -> None:
    assert url_key("http://example.com:8080/x") == "com,example:8080)/x"
    assert url_key("http://192.168.0.1/x") == "192.168.0.1)/x"
    assert url_key("http://[::1]:8000/x") == "[::1]:8000)/x"


def test_url_key_without_a_host_is_empty() -> None:
    assert url_key("") == ""
    assert url_key("/just/a/path") == ""
    assert url_key("mailto:someone@example.com") == ""


def test_url_keys_of_one_site_sort_together() -> None:
    keys = sorted(
        url_key(u)
        for u in (
            "http://example.com/b",
            "http://other.org/",
            "http://example.com/a",
            "http://blog.example.com/",
        )
    )
    assert keys == [
        "com,example)/a",
        "com,example)/b",
        "com,example,blog)/",
        "org,other)/",
    ]


# ---------------------------------------------------------------------- same_site


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("http://example.com/a", "https://www.example.com/b"),
        ("http://blog.example.com/", "http://example.com/"),
        ("http://example.com/", "http://deep.blog.example.com/"),
        ("news.bbc.co.uk", "bbc.co.uk"),
        ("alice.blogspot.com", "http://alice.blogspot.com/2009/05/post.html"),
    ],
)
def test_same_site_true(a: str, b: str) -> None:
    assert same_site(a, b)
    assert same_site(b, a)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("http://example.com/", "http://example.org/"),
        ("http://notexample.com/", "http://example.com/"),
        ("http://a.example.com/", "http://b.example.com/"),  # siblings are two voices
        ("http://alice.blogspot.com/", "http://bob.blogspot.com/"),
        ("http://alice.blogspot.com/", "http://blogspot.com/"),  # a platform is not its blogs
        ("http://bbc.co.uk/", "http://co.uk/"),
        ("http://example.com/", ""),
        ("", ""),
        ("mailto:a@example.com", "example.com"),
    ],
)
def test_same_site_false(a: str, b: str) -> None:
    assert not same_site(a, b)
    assert not same_site(b, a)


# -------------------------------------------------------------------- host_matches


@pytest.mark.parametrize(
    "host",
    ["reddit.com", "old.reddit.com", "www.reddit.com", "Reddit.COM", "https://old.reddit.com/r/x"],
)
def test_host_matches_plain_pattern_covers_host_and_subdomains(host: str) -> None:
    assert host_matches(host, ["reddit.com"])


@pytest.mark.parametrize("host", ["notreddit.com", "reddit.com.evil.net", "reddit.org", "com"])
def test_host_matches_plain_pattern_is_not_a_substring_match(host: str) -> None:
    assert not host_matches(host, ["reddit.com"])


@pytest.mark.parametrize(
    "host",
    ["pinterest.com", "pinterest.co.uk", "de.pinterest.com", "www.pinterest.fr", "PINTEREST.ca"],
)
def test_host_matches_glob_on_host_and_parent_domains(host: str) -> None:
    assert host_matches(host, ["pinterest.*"])


@pytest.mark.parametrize("host", ["notpinterest.com", "pinterestfan.com", "example.com"])
def test_host_matches_glob_does_not_overreach(host: str) -> None:
    assert not host_matches(host, ["pinterest.*"])


def test_host_matches_leading_wildcard_glob() -> None:
    assert host_matches("alice.blogspot.com", ["*.blogspot.com"])
    assert host_matches("www.alice.blogspot.com", ["*.blogspot.com"])
    assert not host_matches("blogspot.com", ["*.blogspot.com"])


def test_host_matches_pattern_case_and_www_do_not_matter() -> None:
    assert host_matches("old.reddit.com", ["REDDIT.com"])
    assert host_matches("reddit.com", ["www.reddit.com"])
    assert host_matches("de.pinterest.com", ["WWW.Pinterest.*"])


def test_host_matches_the_default_deny_list() -> None:
    deny = [
        "reddit.com",
        "fanfiction.net",
        "archiveofourown.org",
        "pinterest.*",
        "facebook.com",
        "twitter.com",
        "x.com",
    ]
    assert host_matches("m.facebook.com", deny)
    assert host_matches("x.com", deny)
    assert host_matches("mobile.twitter.com", deny)
    assert host_matches("www.fanfiction.net", deny)
    assert not host_matches("box.com", deny)  # ends in "x.com" but is not x.com
    assert not host_matches("example.com", deny)


def test_host_matches_edge_inputs() -> None:
    assert not host_matches("reddit.com", [])
    assert not host_matches("", ["reddit.com"])
    assert not host_matches("example.com", ["", "   "])
    assert host_matches("old.reddit.com", "reddit.com")  # a single pattern as text
    assert host_matches("old.reddit.com", iter(["example.org", "reddit.com"]))


# ------------------------------------------------------------------------ sha1_b32


def test_sha1_b32_known_vectors() -> None:
    # SHA-1("") = da39a3ee...; its base32 is the digest the Wayback CDX shows for empty bodies.
    assert sha1_b32(b"") == "3I42H3S6NNFQ2MSVX7XZKYAYSCX5QBYJ"
    # SHA-1("abc") = a9993e364706816aba3e25717850c26c9cd0d89d (FIPS 180 test vector).
    assert sha1_b32(b"abc") == "VGMT4NSHA2AWVOR6EVYXQUGCNSONBWE5"


def test_sha1_b32_shape() -> None:
    digest = sha1_b32(b"<html>hello</html>")
    assert len(digest) == 32
    assert set(digest) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567")
    assert digest != sha1_b32(b"<html>hello</html> ")


# ------------------------------------------- fixes from the adversarial review


def test_international_hosts_use_idna_2008_like_browsers() -> None:
    assert url_key("http://faß.de/") == url_key("http://xn--fa-hia.de/") == "de,xn--fa-hia)/"
    assert url_key("http://faß.de/") != url_key("http://fass.de/")  # two different domains
    assert host_of("http://faß.de/") == "xn--fa-hia.de"
    assert host_of("http://BÜCHER.example/") == "xn--bcher-kva.example"
    assert same_site("http://faß.de/a", "http://www.xn--fa-hia.de/b")


@pytest.mark.parametrize(
    "url, key",
    [
        ("http://example.com/a/../b", "com,example)/b"),
        ("http://example.com/a/./b", "com,example)/a/b"),
        ("http://example.com/a/b/../../c", "com,example)/c"),
        ("http://example.com/a/b/..", "com,example)/a"),
        ("http://example.com/../a", "com,example)/a"),
        ("http://example.com/a/%2E%2E/b", "com,example)/b"),
        ("http://example.com/a.b/c..d/", "com,example)/a.b/c..d"),
    ],
)
def test_url_key_removes_dot_segments(url: str, key: str) -> None:
    assert url_key(url) == key


@pytest.mark.parametrize(
    "replay, original",
    [
        ("https://web.archive.org/web/20090101000000id_/http://example.com/a?b=1",
         "http://example.com/a?b=1"),
        ("http://web.archive.org/web/2009/https://example.com/", "https://example.com/"),
        ("http://blog.example.com/web/20090101000000/http://friend.example.org/",
         "http://friend.example.org/"),
        ("https://arquivo.pt/wayback/20090101000000/http://site.example.pt/",
         "http://site.example.pt/"),
        ("https://arquivo.pt/noFrame/replay/20090101000000im_/http://site.example.pt/i.png",
         "http://site.example.pt/i.png"),
        ("http://pywb:8080/wayback/20090101000000/http:/example.com/x", "http://example.com/x"),
        ("https://web.archive.org/web/2010/https://web.archive.org/web/2009/http://deep.example/",
         "http://deep.example/"),
    ],
)  # fmt: skip
def test_unwrap_archive_url(replay: str, original: str) -> None:
    assert unwrap_archive_url(replay) == original


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/2009/05/post.html",
        "https://web.archive.org/",
        "http://example.com/web/20090101000000/not-a-url",
        "mailto:someone@example.invalid",
        "",
    ],
)
def test_unwrap_archive_url_leaves_other_urls_alone(url: str) -> None:
    assert unwrap_archive_url(url) == url


# ------------------------------- deferred review findings (parts of gates-01, truth-14)


@pytest.mark.parametrize("control", ["\t", "\r", "\n"])
def test_unwrap_never_raises_on_a_control_character_in_the_host(control: str) -> None:
    assert unwrap_archive_url(f"http://exa{control}mple.net/x") == f"http://exa{control}mple.net/x"


@pytest.mark.parametrize("control", ["\t", "\r", "\n"])
def test_unwrap_still_unwraps_a_replay_link_with_a_control_character(control: str) -> None:
    wrapped = f"https://web.archive.org/web/2005{control}0301000000/http://example.net/x"
    assert unwrap_archive_url(wrapped) == "http://example.net/x"
    inner = f"https://web.archive.org/web/20050301000000/http://exa{control}mple.net/x"
    assert unwrap_archive_url(inner) == "http://example.net/x"


def test_one_slash_after_the_scheme_is_read_as_two() -> None:
    assert host_of("http:/example.com/a") == "example.com"
    assert host_of("https:///example.com/a") == "example.com"
    assert host_of("HTTP:/Example.COM/a") == "example.com"
    assert url_key("http:/example.com/a") == url_key("http://example.com/a")
    # Only http and https are repaired; a path that merely holds a colon is left alone.
    assert host_of("example.com/a:/b") == "example.com"
