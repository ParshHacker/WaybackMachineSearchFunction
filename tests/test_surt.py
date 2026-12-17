"""Tests for pastsearch.surt: the clean-room urlkey guess, CDX urlkeys, prefix boundaries."""

from __future__ import annotations

import re
import sqlite3
from collections import namedtuple
from pathlib import Path

import pytest

from pastsearch import surt
from pastsearch.surt import (
    CANONICALISER_VERSION,
    join_keys,
    load_fixture_pairs,
    surt_prefix_matches,
    urlkey_from_cdx,
    urlkey_guess,
)
from pastsearch.util import url_key

FIXTURE = Path(__file__).parent / "fixtures" / "surt_pairs.txt"
PAIRS = load_fixture_pairs(FIXTURE)

# Every rule the canonicaliser applies; the fixture holds a "# rule: NAME" group for each.
RULES = {
    "scheme",
    "host-case",
    "host-reversal",
    "www",
    "ports",
    "userinfo",
    "empty-path",
    "path-case",
    "trailing-slash",
    "dot-segments",
    "slashes",
    "query-order",
    "query-empty",
    "fragment",
    "percent-decoding",
    "percent-case",
    "session-ids",
    "ip-hosts",
    "idna",
    "host-dots",
}


# ------------------------------------------------------------------ the fixture


def test_the_fixture_is_marked_as_derived_not_recorded() -> None:
    head = FIXTURE.read_text(encoding="utf-8")[:2000]
    assert "DERIVED FROM DOCUMENTED BEHAVIOUR, NOT RECORDED FROM THE LIVE SERVICE" in head
    assert CANONICALISER_VERSION in head


def test_the_fixture_has_a_group_for_every_rule() -> None:
    text = FIXTURE.read_text(encoding="utf-8")
    groups = set(re.findall(r"^# rule: ([a-z-]+)", text, flags=re.MULTILINE))
    assert groups == RULES


def _is_reserved(key: str) -> bool:
    host = key.partition(")")[0]
    if host.startswith("[2001:db8:"):
        return True
    name = host.split(":", 1)[0]
    if re.fullmatch(r"192\.0\.2\.[0-9]{1,3}", name):
        return True
    return name.split(",")[:2] in (["com", "example"], ["org", "example"], ["net", "example"])


def test_the_fixture_uses_reserved_names_only() -> None:
    assert PAIRS
    for url, key in PAIRS:
        assert _is_reserved(key), (url, key)


@pytest.mark.parametrize(("url", "key"), PAIRS, ids=[pair[0] for pair in PAIRS])
def test_fixture_pair(url: str, key: str) -> None:
    assert urlkey_guess(url) == key


def _url_from_key(key: str) -> str:
    """Spell a key back as a URL: the reversed host, then the path and query as they are."""
    host, _, rest = key.partition(")")
    port = ""
    if host.startswith("["):
        name, _, tail = host.partition("]")
        name += "]"
        port = tail.lstrip(":")
    else:
        name, _, port = host.partition(":")
        if not re.fullmatch(r"[0-9.]+", name):
            name = ".".join(reversed(name.split(",")))
    scheme = "https" if port == "80" else "http"  # so that the port is never the default
    return f"{scheme}://{name}{':' + port if port else ''}{rest}"


@pytest.mark.parametrize(("url", "key"), PAIRS, ids=[pair[0] for pair in PAIRS])
def test_a_key_spelled_back_as_a_url_gives_the_same_key(url: str, key: str) -> None:
    # Idempotence: the canonical spelling of a URL is a fixed point.
    assert urlkey_guess(_url_from_key(key)) == key


# ------------------------------------------------------------- the main rules


@pytest.mark.parametrize(
    "spelling",
    [
        "http://example.com/a/b?x=1&y=2",
        "https://example.com/a/b?y=2&x=1",
        "HTTP://WWW.EXAMPLE.COM:80/a/b/?x=1&y=2#top",
        "https://www2.example.com:443/a/./b?y=2&x=1",
        "http://example.com/a/c/../b?x=1&y=2",
        "http://example.com//a//b?x=1&&y=2",
        "http://example.com/%61/%62?%78=1&y=%32",
        "  http://example.com/a/b?x=1&y=2\n",
        "http://exam\tple.com/a/b?x=1&y=2",
        "example.com/a/b?y=2&x=1",
        "//example.com/a/b/?x=1&y=2",
        "http://reader@example.com/a/b?x=1&y=2",
    ],
)
def test_equivalent_spellings_give_one_key(spelling: str) -> None:
    assert urlkey_guess(spelling) == "com,example)/a/b?x=1&y=2"


def test_www_and_numbered_www_prefixes_are_dropped_only_at_the_front() -> None:
    assert urlkey_guess("http://www.example.com/") == "com,example)/"
    assert urlkey_guess("http://www3.example.com/") == "com,example)/"
    assert urlkey_guess("http://www.www.example.com/") == "com,example,www)/"
    assert urlkey_guess("http://shop.example.com/") == "com,example,shop)/"


def test_default_ports_depend_on_the_scheme() -> None:
    assert urlkey_guess("http://example.com:80/") == "com,example)/"
    assert urlkey_guess("https://example.com:443/") == "com,example)/"
    assert urlkey_guess("https://example.com:80/") == "com,example:80)/"
    assert urlkey_guess("http://example.com:443/") == "com,example:443)/"
    assert urlkey_guess("http://example.com:0080/") == "com,example)/"
    assert urlkey_guess("http://example.com:08080/") == "com,example:8080)/"


def test_query_order_never_matters() -> None:
    a = urlkey_guess("http://example.com/s?q=x&page=2&lang=en")
    b = urlkey_guess("http://example.com/s?lang=en&q=x&page=2")
    assert a == b == "com,example)/s?lang=en&page=2&q=x"


def test_whitespace_and_controls_are_escaped_never_left_bare() -> None:
    key = urlkey_guess("http://example.com/a b\x7f/c\x01")
    assert key == "com,example)/a%20b%7f/c%01"
    assert key.isascii() and " " not in key


def test_the_scheme_is_not_part_of_the_key() -> None:
    assert "http" not in urlkey_guess("https://example.com/")
    assert urlkey_guess("http://example.com/x") == urlkey_guess("https://example.com/x")


def test_a_replay_link_is_keyed_as_itself_not_unwrapped() -> None:
    # Callers unwrap first (util.unwrap_archive_url); the guess does not guess intent.
    key = urlkey_guess("http://replay.example.org/web/2009/http://example.com/")
    assert key.startswith("org,example,replay)/web/2009/")


@pytest.mark.parametrize(
    "bad",
    [
        None,
        42,
        b"http://example.com/",
        "",
        "   ",
        "http://",
        "http:///",  # three slashes are read as two (Fable review truth-14), so: no host
        "mailto:someone@example.com",
        "ftp://example.com/file",
        "javascript:void(0)",
        "http:example.com",
        "http://exa mple.com/",
        "http://example.com:99999/",
        "http://example.com:8o/",
        "http://[2001:db8::1/",
        "http://[not-an-address]/",
        "http://%ff.example.com/",
        "http://ex*ample.com/",
    ],
)
def test_bad_input_raises_value_error(bad: object) -> None:
    with pytest.raises(ValueError):
        urlkey_guess(bad)  # type: ignore[arg-type]


def test_a_long_chain_of_escapes_is_decoded_all_the_way() -> None:
    # "%252525...25" loses one "25" per round of decoding until a lone "%" is left,
    # which is escaped again; the decoder does this in one linear pass.
    assert urlkey_guess("http://example.com/%" + "25" * 5000) == "com,example)/%25"
    assert urlkey_guess("http://example.com/%%34%31") == "com,example)/a"
    assert urlkey_guess("http://example.com/%4%41") == "com,example)/j"


# ------------------------------------------------- uncertain rules, one place each


def test_path_case_is_one_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "http://example.com/Path/Caf%C3%A9?Q=A"
    assert urlkey_guess(url) == "com,example)/path/caf%c3%a9?q=a"
    monkeypatch.setattr(surt, "LOWERCASE_PATH_AND_QUERY", False)
    assert urlkey_guess(url) == "com,example)/Path/Caf%c3%a9?Q=A"
    monkeypatch.setattr(surt, "PERCENT_ESCAPE_HEX_CASE", "upper")
    assert urlkey_guess(url) == "com,example)/Path/Caf%C3%A9?Q=A"


def test_percent_escape_case_is_one_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(surt, "PERCENT_ESCAPE_HEX_CASE", "upper")
    assert urlkey_guess("http://example.com/caf%c3%a9") == "com,example)/caf%C3%A9"
    monkeypatch.setattr(surt, "PERCENT_ESCAPE_HEX_CASE", "sideways")
    with pytest.raises(ValueError):
        urlkey_guess("http://example.com/")


def test_trailing_slash_is_one_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(surt, "STRIP_TRAILING_SLASH", False)
    assert urlkey_guess("http://example.com/foo/") == "com,example)/foo/"
    assert urlkey_guess("http://example.com/") == "com,example)/"


def test_session_ids_are_one_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(surt, "STRIP_SESSION_IDS", False)
    assert urlkey_guess("http://example.com/p?jsessionid=abc&id=7") == (
        "com,example)/p?id=7&jsessionid=abc"
    )
    assert (
        urlkey_guess("http://example.com/shop;jsessionid=AB") == "com,example)/shop;jsessionid=ab"
    )


def test_percent_decoding_is_one_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(surt, "DECODE_PERCENT_ESCAPES", False)
    assert urlkey_guess("http://example.com/a%2Fb") == "com,example)/a%2fb"
    assert urlkey_guess("http://example.com/p?q=a%26b") == "com,example)/p?q=a%26b"
    assert urlkey_guess("http://example.com/café") == "com,example)/caf%c3%a9"


def test_slashes_and_dot_segments_are_constants(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(surt, "COLLAPSE_SLASHES", False)
    assert urlkey_guess("http://example.com//a//b") == "com,example)//a//b"
    monkeypatch.setattr(surt, "RESOLVE_DOT_SEGMENTS", False)
    assert urlkey_guess("http://example.com/a/../b") == "com,example)/a/../b"


def test_empty_query_parameters_are_one_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(surt, "DROP_EMPTY_QUERY_PARAMS", False)
    assert urlkey_guess("http://example.com/p?b=2&&a=1") == "com,example)/p?&a=1&b=2"


def test_www_pattern_is_one_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(surt, "WWW_PREFIX_RE", re.compile(r"^www\."))
    assert urlkey_guess("http://www2.example.com/") == "com,example,www2)/"
    assert urlkey_guess("http://www.example.com/") == "com,example)/"


def test_default_ports_are_one_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(surt, "DEFAULT_PORTS", {"http": 80})
    assert urlkey_guess("https://example.com:443/") == "com,example:443)/"


def test_ip_rules_are_constants(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(surt, "NORMALISE_NUMERIC_IPV4", False)
    assert urlkey_guess("http://3221225985/") == "3221225985)/"
    monkeypatch.setattr(surt, "REVERSE_IP_HOSTS", True)
    assert urlkey_guess("http://192.0.2.1/") == "1,2,0,192)/"


def test_numeric_hosts_that_are_not_addresses_stay_names() -> None:
    assert urlkey_guess("http://256.0.2.1/") == "1,2,0,256)/"
    assert urlkey_guess("http://08.0.2.1/") == "1,2,0,08)/"
    assert urlkey_guess("http://1.2.3.4.5/") == "5,4,3,2,1)/"
    assert urlkey_guess("http://0x.example.com/") == "com,example,0x)/"


def test_idna_and_host_dots_are_constants(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(surt, "CLEAN_HOST_DOTS", False)
    with pytest.raises(ValueError):
        urlkey_guess("http://example..com/")
    monkeypatch.setattr(surt, "IDNA_HOSTS", False)
    with pytest.raises(ValueError):
        urlkey_guess("http://bücher.example.com/")


def test_every_uncertain_rule_is_named_in_the_module_docstring() -> None:
    doc = surt.__doc__ or ""
    for name in (
        "LOWERCASE_PATH_AND_QUERY",
        "PERCENT_ESCAPE_HEX_CASE",
        "DECODE_PERCENT_ESCAPES",
        "STRIP_TRAILING_SLASH",
        "RESOLVE_DOT_SEGMENTS",
        "COLLAPSE_SLASHES",
        "STRIP_SESSION_IDS",
        "DROP_EMPTY_QUERY_PARAMS",
        "WWW_PREFIX_RE",
        "DEFAULT_PORTS",
        "NORMALISE_NUMERIC_IPV4",
        "REVERSE_IP_HOSTS",
        "IDNA_HOSTS",
        "CLEAN_HOST_DOTS",
    ):
        assert name in doc, name
        assert hasattr(surt, name), name


# ---------------------------------------------------- how it differs from url_key


def test_the_guess_and_the_store_key_are_different_functions() -> None:
    # The docstring says when to use which; these are the cases where they part.
    assert urlkey_guess("http://www2.example.com/") == "com,example)/"
    assert url_key("http://www2.example.com/") == "com,example,www2)/"
    assert urlkey_guess("http://example.com:443/") == "com,example:443)/"
    assert url_key("http://example.com:443/") == "com,example)/"
    assert urlkey_guess("http://example.com/p?jsessionid=abc") == "com,example)/p"
    assert url_key("not a url") == ""
    with pytest.raises(ValueError):
        urlkey_guess("not a url")


def test_the_version_is_a_plain_string() -> None:
    assert isinstance(CANONICALISER_VERSION, str) and CANONICALISER_VERSION


# ------------------------------------------------------------- urlkey_from_cdx

CdxRecord = namedtuple("CdxRecord", "urlkey timestamp original mimetype statuscode digest length")


def test_urlkey_from_a_mapping_is_verbatim() -> None:
    key = "com,example)/Odd%2FCase"  # not what urlkey_guess would say: never recomputed
    row = {"urlkey": key, "timestamp": "20090501000000", "original": "http://example.com/x"}
    assert urlkey_from_cdx(row) is key


def test_urlkey_from_a_sequence_is_its_first_field() -> None:
    line = "com,example)/ 20090501000000 http://example.com/ text/html 200 ABC 123"
    assert urlkey_from_cdx(line.split(" ")) == "com,example)/"
    assert urlkey_from_cdx(("org,example)/a", "20090501000000")) == "org,example)/a"


def test_urlkey_from_a_cdx_record_namedtuple() -> None:
    record = CdxRecord("net,example)/x", "2009", "http://example.net/x", "text/html", 200, "D", 1)
    assert urlkey_from_cdx(record) == "net,example)/x"


def test_urlkey_from_a_sqlite_row() -> None:
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    row = db.execute("SELECT 'com,example)/y' AS urlkey, '2009' AS timestamp").fetchone()
    assert urlkey_from_cdx(row) == "com,example)/y"
    db.close()


@pytest.mark.parametrize(
    "bad",
    [
        None,
        42,
        "com,example)/ 20090501000000 http://example.com/",
        b"com,example)/",
        {},
        {"original": "http://example.com/"},
        {"urlkey": None},
        {"urlkey": ""},
        {"urlkey": "com,example)/ x"},
        {"urlkey": "com,example)/\n"},
        [],
        [None, "2009"],
        ["urlkey", "timestamp", "original"],  # the header row of output=json
    ],
)
def test_urlkey_from_cdx_refuses_what_is_not_a_cdx_row(bad: object) -> None:
    with pytest.raises(ValueError):
        urlkey_from_cdx(bad)  # type: ignore[arg-type]


# ------------------------------------------------------------- prefix boundaries


@pytest.mark.parametrize(
    ("prefix", "urlkey", "expected"),
    [
        # path prefixes match at "/" (and "?") boundaries only
        ("com,example)/foo/", "com,example)/foo/bar", True),
        ("com,example)/foo/", "com,example)/foo/bar/baz?x=1", True),
        ("com,example)/foo/", "com,example)/foo", True),  # the folder's own page
        ("com,example)/foo/", "com,example)/foo?x=1", True),
        ("com,example)/foo/", "com,example)/foobar", False),
        ("com,example)/foo/", "com,example)/fo", False),
        ("com,example)/foo", "com,example)/foobar", False),
        ("com,example)/foo", "com,example)/foo", True),
        ("com,example)/foo", "com,example)/foo/bar", True),
        ("com,example)/foo", "com,example)/foo?x=1", True),
        ("com,example)/foo", "com,example)/foo.html", False),
        ("com,example)/foo", "org,example)/foo", False),
        # a query prefix matches at "&" boundaries
        ("com,example)/p?id=5", "com,example)/p?id=5", True),
        ("com,example)/p?id=5", "com,example)/p?id=5&x=1", True),
        ("com,example)/p?id=5", "com,example)/p?id=50", False),
        # host level: exactly that host (and port)
        ("com,example)", "com,example)/", True),
        ("com,example)", "com,example)/any/thing?x=1", True),
        ("com,example)/", "com,example)/any", True),
        ("com,example)", "com,example,blog)/", False),
        ("com,example)", "com,examples)/", False),
        ("com,example)", "com,example:8080)/", False),
        ("com,example:8080)", "com,example:8080)/x", True),
        # domain level: the host and every subdomain, any port
        ("com,example,", "com,example)/", True),
        ("com,example,", "com,example,blog)/post", True),
        ("com,example,", "com,example,a,b)/", True),
        ("com,example,", "com,example:8080)/", True),
        ("com,example,", "com,examples)/", False),
        ("com,example,", "com,exampl)/", False),
        ("com,example,", "org,example)/", False),
        ("com,", "com,example)/", True),
        # a path may hold ")" after the host
        ("com,example)/wiki/a_(b)/", "com,example)/wiki/a_(b)/c", True),
    ],
)
def test_prefix_boundaries(prefix: str, urlkey: str, expected: bool) -> None:
    assert surt_prefix_matches(prefix, urlkey) is expected


def test_a_guessed_key_is_itself_a_prefix_for_everything_below_it() -> None:
    folder = urlkey_guess("http://example.com/foo/")
    assert surt_prefix_matches(folder, urlkey_guess("http://www.example.com/foo/bar.html"))
    assert not surt_prefix_matches(folder, urlkey_guess("http://example.com/foobar"))


@pytest.mark.parametrize(
    ("prefix", "urlkey"),
    [
        ("", "com,example)/"),
        ("com,example", "com,example)/"),  # neither "host)" nor "domain,"
        ("http://example.com/", "com,example)/"),
        (",", "com,example)/"),
        ("com,example)foo", "com,example)/foo"),
        ("com,example)/", ""),
        ("com,example)/", "no-paren-here"),
        (None, "com,example)/"),
        ("com,example)/", None),
    ],
)
def test_prefix_bad_input_raises_value_error(prefix: object, urlkey: object) -> None:
    with pytest.raises(ValueError):
        surt_prefix_matches(prefix, urlkey)  # type: ignore[arg-type]


# ------------------------------------------------------------- load_fixture_pairs


def test_load_fixture_pairs_skips_comments_and_blank_lines(tmp_path: Path) -> None:
    path = tmp_path / "surt_mini.txt"
    path.write_text(
        "# a comment\n\nhttp://example.com/  com,example)/\r\n  # indented comment\n"
        "http://example.org/a\torg,example)/a\n",
        encoding="utf-8",
    )
    assert load_fixture_pairs(path) == [
        ("http://example.com/", "com,example)/"),
        ("http://example.org/a", "org,example)/a"),
    ]
    assert load_fixture_pairs(str(path)) == load_fixture_pairs(path)


@pytest.mark.parametrize("line", ["http://example.com/", "a b c"])
def test_load_fixture_pairs_names_the_bad_line(tmp_path: Path, line: str) -> None:
    path = tmp_path / "surt_bad.txt"
    path.write_text(f"# header\nhttp://example.com/ com,example)/\n{line}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=":3:"):
        load_fixture_pairs(path)


def test_load_fixture_pairs_refuses_what_is_not_a_path() -> None:
    with pytest.raises(ValueError):
        load_fixture_pairs(42)  # type: ignore[arg-type]
    with pytest.raises(FileNotFoundError):
        load_fixture_pairs(Path("does-not-exist-surt.txt"))


# --------------------------------------------------------------------- join_keys


def test_join_keys_unresolved_carries_the_guess_and_the_url() -> None:
    keys = join_keys("http://www.example.com/a/")
    assert keys == {
        "url": "http://www.example.com/a/",
        "urlkey_guess": "com,example)/a",
        "urlkey": None,
        "resolved": False,
        "canonicaliser": CANONICALISER_VERSION,
    }


def test_join_keys_resolved_copies_the_cdx_urlkey_byte_for_byte() -> None:
    row = {"urlkey": "com,example)/A", "timestamp": "20090501000000"}
    keys = join_keys("http://example.com/A", row)
    assert keys["urlkey"] == "com,example)/A"  # the row's own, not the guess
    assert keys["urlkey_guess"] == "com,example)/a"
    assert keys["resolved"] is True
    assert keys["url"] == "http://example.com/A"


def test_join_keys_refuses_a_bad_url_or_row() -> None:
    with pytest.raises(ValueError):
        join_keys("")
    with pytest.raises(ValueError):
        join_keys("http://example.com/", {"timestamp": "2009"})
