"""Senior review of the contract modules (research/trackb_fable_code_findings.json).

One test (or a few) per finding in the eight contract modules and the packaged
manifest. Each failed on the code at the start of the Track B integration
stage and passes with the fix; the finding id is in the test name. Findings in
other existing files are recorded in research/fable_findings_deferred.json, and
the default half of truth-17 (which side two rules marked uncertain take)
could not be confirmed offline. truth-15 is tested against the sort rule of the
Archive's published canonicaliser, and the code carries an [M] note until a
held CDX row confirms it.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pastsearch import licences
from pastsearch.coverage import ABSENCE_SENTENCE, Coverage, render_coverage
from pastsearch.dating import period_label
from pastsearch.keys import KeyStore
from pastsearch.ledger import ExclusionLedger
from pastsearch.mode import LOCAL, SHARED, request_mode
from pastsearch.models import Page
from pastsearch.net import CapExceeded, RateLimited
from pastsearch.store import Store
from pastsearch.surt import join_keys, surt_prefix_matches, urlkey_from_cdx, urlkey_guess
from pastsearch.voice import WITHDRAWN_REASON, visibility, voice_key, voice_kind
from tests.helpers import T0, FakeClock

# ----------------------------------------------------------------------- ledger


@pytest.fixture
def real(tmp_path: Path, clock: FakeClock) -> Iterator[ExclusionLedger]:
    """A ledger with the real canonicaliser and boundary matcher."""
    with ExclusionLedger(tmp_path / "ledger.db", clock=clock) as led:
        yield led


def _page(url: str, ts: str = "2005-03-01T00:00:00Z") -> Page:
    return Page(url=url, host="", source="wayback", capture_ts=ts)


@pytest.mark.parametrize("control", ["\t", "\r", "\n"])
def test_gates_01_a_control_character_in_the_host_never_crashes_the_ledger(
    real: ExclusionLedger, control: str
) -> None:
    odd = f"http://exa{control}mple.net/x"
    assert real.is_excluded(odd) is False
    rows = [{"url": "http://ok.example.org/"}, {"url": odd}]
    assert real.filter(rows) == rows
    real.add("http://example.net/x", reason="legal")
    assert real.is_excluded(odd) is True  # read as browsers read it: example.net/x
    assert real.filter(rows) == rows[:1]
    assert real.is_excluded(f"http://user{control}@example.net/x") is True


def test_gates_01_a_queued_url_with_a_tab_does_not_stop_a_purge(
    real: ExclusionLedger, store: Store
) -> None:
    gone, _ = store.add_page(_page("http://excluded.example.com/private/a"), "zzlonelyword text")
    store.enqueue("http://exa\tmple.net/x", reason="test", score=1.0, depth=0)
    real.add("http://excluded.example.com/", reason="legal")
    report = real.purge(store)
    assert report["pages"] == 1
    assert store.get_page(gone) is None
    assert store.search_fts("zzlonelyword") == []


@pytest.mark.parametrize(
    "written",
    [
        "example.com/private/*",
        "http://example.com/private/*",
        "com,example)/private/*",
        "https://www.example.com/private/*",
    ],
)
def test_gates_02_a_trailing_star_prefix_excludes_what_it_was_written_for(
    real: ExclusionLedger, written: str
) -> None:
    real.add(written, reason="legal")
    assert real.is_excluded("http://example.com/private/a")
    assert real.is_excluded("http://example.com/private/")
    assert not real.is_excluded("http://example.com/privateer")
    assert "*" not in real.entries()[0].prefix


@pytest.mark.parametrize(
    "written", ["http://example.com/private*", "*.example.com", "com,example)/pri*vate/"]
)
def test_gates_02_any_other_star_is_refused_instead_of_matching_nothing(
    real: ExclusionLedger, written: str
) -> None:
    with pytest.raises(ValueError, match=r"\*"):
        real.add(written, reason="legal")
    assert real.entries() == []


@pytest.mark.parametrize(
    "spelling",
    [
        "http://forum.example.com/viewtopic.php?t=123&start=15",
        "http://forum.example.com/viewtopic.php?f=4&t=123",
        "http://forum.example.com/viewtopic.php?t=123&highlight=name",
        "http://forum.example.com/viewtopic.php?p=999&t=123",
        "http://forum.example.com/viewtopic.php?t=123",
    ],
)
def test_gates_03_a_query_entry_covers_every_order_of_its_parameters(
    real: ExclusionLedger, spelling: str
) -> None:
    real.add("http://forum.example.com/viewtopic.php?t=123", reason="owner_request")
    assert real.is_excluded(spelling)
    assert not real.is_excluded("http://forum.example.com/viewtopic.php?t=1234")
    assert not real.is_excluded("http://forum.example.com/viewforum.php?t=123")


REPLAY_FORMS = [
    "https://web.archive.org/web/http://example.com/private/a",
    "https://web.archive.org/web/2/http://example.com/private/a",
    "https://web.archive.org/web/0/http://example.com/private/a",
    "https://web.archive.org/web/2009*/http://example.com/private/a",
    "https://web.archive.org/web/*/http://example.com/private/a",
    "https://web.archive.org/web/20090101000000if_/http%3A%2F%2Fexample.com%2Fprivate%2Fa",
    "https://web.archive.org/save/http://example.com/private/a",
    "https://web.archive.org//web/20090101000000/http://example.com/private/a",
    "https://web.archive.org/web/2009/example.com/private/a",
    "https://web.archive.org/web/2009/" * 5 + "http://example.com/private/a",
]


@pytest.mark.parametrize("link", REPLAY_FORMS)
def test_gates_04_every_replay_form_is_checked_as_the_page_it_replays(
    real: ExclusionLedger, link: str
) -> None:
    real.add("http://example.com/private/", reason="personal_withdrawn")
    assert real.is_excluded(link)
    assert real.filter([{"url": link}]) == []


def test_gates_04_a_replay_nested_too_deep_counts_as_excluded(real: ExclusionLedger) -> None:
    deep = "https://web.archive.org/web/2009/" * 200 + "http://example.org/a"
    assert real.is_excluded(deep) is False  # nothing is in force yet
    real.add("http://example.net/unrelated", reason="legal")
    assert real.is_excluded(deep) is True
    assert real.is_excluded("https://web.archive.org/web/2009/http://example.org/a") is False


@pytest.mark.parametrize(
    "spelling",
    [
        "http:/example.com/private/a",
        "https:/example.com/private/a",
        "hTTp:/example.com/private/a",
        "http:///example.com/private/a",
        "http:////example.com/private/a",
    ],
)
def test_gates_05_a_url_with_one_or_three_slashes_is_the_same_address(
    real: ExclusionLedger, spelling: str
) -> None:
    real.add("http://example.com/private/", reason="legal")
    assert real.is_excluded(spelling)
    assert real.filter([{"url": spelling}]) == []


def test_gates_08_one_403_for_a_home_page_does_not_exclude_or_purge_the_host(
    real: ExclusionLedger, store: Store
) -> None:
    home, _ = store.add_page(_page("http://example.org/"), "home page text")
    other, _ = store.add_page(_page("http://example.org/some/page"), "another page text")
    real.observe_cdx("http://example.org/", 403, None)
    assert real.is_excluded("http://example.org/")
    assert not real.is_excluded("http://example.org/some/page", "20120101000000")
    report = real.purge(store)
    assert report["pages"] == 1
    assert store.get_page(home) is None
    assert store.get_page(other) is not None


@pytest.mark.parametrize(
    "key",
    [
        "com,example,www)/private/a",
        "com,example:80)/private/a",
        "com,example)//private/a",
        "com,example)/x/../private/a",
        "com,example)/private/a?u=http://other.example.net/",
    ],
)
def test_gates_14_a_urlkey_in_another_spelling_still_meets_its_entry(
    real: ExclusionLedger, key: str
) -> None:
    real.add("http://example.com/private/", reason="legal")
    assert real.is_excluded(key)


def test_gates_14_a_urlkey_whose_query_holds_a_url_is_a_urlkey(real: ExclusionLedger) -> None:
    entry = real.add("com,example)/redirect?u=http://other.example.net/x", reason="legal")
    assert entry == 1
    assert real.is_excluded("http://example.com/redirect?u=http://other.example.net/x")
    assert real.is_excluded("com,example)/redirect?u=http://other.example.net/x&a=1")


# ------------------------------------------------------------------------- surt


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("com,example)/view?id=7", True),
        ("com,example)/view?id=7&utm_source=x", True),
        ("com,example)/view?action=print&id=7", True),
        ("com,example)/view?a=1&id=7&z=2", True),
        ("com,example)/view?id=77", False),
        ("com,example)/view?action=print", False),
        ("com,example)/view2?id=7", False),
        ("com,example)/view/sub?id=7", False),
    ],
)
def test_truth_13_a_query_prefix_is_read_as_a_set_of_parameters(key: str, expected: bool) -> None:
    assert surt_prefix_matches("com,example)/view?id=7", key) is expected


def test_truth_13_two_parameters_must_both_be_present() -> None:
    prefix = "com,example)/p?a=1&b=2"
    assert surt_prefix_matches(prefix, "com,example)/p?a=1&b=2&c=3")
    assert surt_prefix_matches(prefix, "com,example)/p?a=1&aa=0&b=2")
    assert not surt_prefix_matches(prefix, "com,example)/p?a=1&c=3")


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("http:/example.com/private/a", "com,example)/private/a"),
        ("HTTP:/Example.com", "com,example)/"),
        ("https:/example.com/a", "com,example)/a"),
        ("http:///example.com/a", "com,example)/a"),
    ],
)
def test_truth_14_one_slash_after_the_scheme_is_read_as_two(url: str, key: str) -> None:
    assert urlkey_guess(url) == key


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("http://example.com/?a2=2&a=1", "com,example)/?a=1&a2=2"),
        ("http://example.com/p?page.size=10&page=2", "com,example)/p?page=2&page.size=10"),
        ("http://example.com/?id2=7&id-x=1&id=5", "com,example)/?id=5&id-x=1&id2=7"),
        ("http://example.com/p?b=1&a", "com,example)/p?a&b=1"),
        ("http://example.com/p?a=1&a", "com,example)/p?a&a=1"),
    ],
)
def test_truth_15_query_parameters_sort_by_name_then_value(url: str, key: str) -> None:
    # The published canonicaliser splits each parameter at its first "=" and
    # sorts the (name, value) pairs; a whole-string sort puts "a2=2" before "a=1".
    assert urlkey_guess(url) == key


@pytest.mark.parametrize(
    "row",
    [
        ["20090501120000", "http://example.com/", "ABCDEF"],
        {"urlkey": "http://example.com/"},
        ["original", "timestamp"],
        ("timestamp", "original"),
        {"urlkey": "com,example"},
        {"urlkey": "com,example)x"},
    ],
)
def test_truth_16_a_value_not_shaped_like_a_urlkey_is_never_resolved(row: Any) -> None:
    with pytest.raises(ValueError):
        urlkey_from_cdx(row)
    with pytest.raises(ValueError):
        join_keys("http://example.com/", row)


def test_truth_16_a_real_urlkey_with_a_url_in_its_query_is_kept_verbatim() -> None:
    key = "com,example)/redirect?u=http://other.example.net/x"
    assert urlkey_from_cdx([key, "20090501120000"]) == key
    assert urlkey_from_cdx({"urlkey": "192.0.2.1:8080)/"}) == "192.0.2.1:8080)/"
    assert join_keys("http://example.com/", {"urlkey": "com,example)/"})["resolved"] is True


def test_truth_17_one_address_with_and_without_www_gets_one_key() -> None:
    # The internal half of the finding; the Archive's defaults (reversed IP
    # hosts, empty parameters) could not be checked offline and are unchanged.
    assert urlkey_guess("http://www.192.0.2.1/") == urlkey_guess("http://192.0.2.1/")
    assert urlkey_guess("http://www2.192.0.2.1/x") == urlkey_guess("http://192.0.2.1/x")


# ----------------------------------------------------------------------- dating


def test_truth_18_a_zoned_dateline_later_than_the_capture_is_u() -> None:
    window = ("2009-06-01", "2009-06-30")
    # Written 12 hours after the copy was made, on the same UTC day.
    assert period_label("2009-06-15T20:00:00Z", "20090615080000", *window) == "U"
    # The same 12-hour gap across midnight was already U: now both agree.
    assert period_label("2009-06-16T08:00:00Z", "20090615200000", *window) == "U"
    # With a mid-day upper bound the dateline is placed by its own instant.
    assert period_label("2009-06-15T20:00:00Z", "20090615080000", "2009-06-01", "2009-06-15T12:00:00Z") == "U"  # fmt: skip
    # Written before the copy on the same day: still P1.
    assert period_label("2009-06-15T07:00:00Z", "20090615080000", *window) == "P1"
    # A date-only dateline keeps the whole-day reading.
    assert period_label("2009-06-15", "20090615080000", *window) == "P1"


# --------------------------------------------------------------------- coverage


def test_truth_07_nothing_searched_never_reads_as_no_evidence_found(clock: FakeClock) -> None:
    cov = Coverage(clock=clock)
    cov.window("2009", "2009")
    cov.lane("wayback").skipped("skipped_offline", "nothing was sent")
    cov.lane("delicious").skipped("not_enabled", "licence")
    text = render_coverage(cov.to_dict())
    assert ABSENCE_SENTENCE not in text
    assert "No source was searched." in text
    assert "Period covered" not in text
    assert "Period asked about: 2009 to 2009." in text


def test_truth_07_the_asked_period_is_not_claimed_as_covered(clock: FakeClock) -> None:
    cov = Coverage(clock=clock)
    cov.window("1998", "2012")
    cov.lane("delicious").searched(0, window=("2003-09", "2011-03"))
    cov.lane("wayback").skipped("skipped_offline", "nothing was sent")
    text = render_coverage(cov.to_dict())
    assert "Period covered: 1998 to 2012." not in text
    assert "delicious (0 hits, 2003-09 to 2011-03)" in text
    assert ABSENCE_SENTENCE in text  # one lane was searched and found nothing


ABSENCE_CLAIMS = [
    "No such pages existed before 2005.",
    "None existed.",
    "Nothing like this existed then.",
    "No blogs existed on this topic.",
    "It never really truly existed.",
    "It did not actually ever exist.",
    "The site doesnt exist.",
    "It is a non existent page.",
    "It had no existence.",
    "Nobody wrote about this in 2009.",
    "There was no page about it.",
    "The topic was absent from the web.",
]


@pytest.mark.parametrize("text", ABSENCE_CLAIMS)
def test_truth_08_other_ways_of_stating_non_existence_are_refused(
    clock: FakeClock, text: str
) -> None:
    cov = Coverage(clock=clock)
    with pytest.raises(ValueError):
        cov.note("population", text)
    with pytest.raises(ValueError):
        cov.lane("local").skipped("error", text)
    with pytest.raises(ValueError):
        cov.remote(1, [text])
    with pytest.raises(ValueError):
        render_coverage({"lanes": {}, "notes": [{"kind": "population", "text": text}]})


def test_truth_08_a_hand_made_exclusions_version_is_checked_too() -> None:
    with pytest.raises(ValueError):
        render_coverage({"exclusions": {"version": "v did not exist", "freshness": None}})


def test_truth_09_hits_gathered_before_an_error_are_counted(clock: FakeClock) -> None:
    cov = Coverage(clock=clock)
    results: list[str] = []
    with cov.timed("wayback") as timer:
        results += ["h1", "h2", "h3"]
        timer.hits = len(results)
        raise RateLimited("x", retry_after=60, host="web.archive.org")
    record = cov.to_dict()
    assert record["lanes"]["wayback"]["status"] == "upstream_cooldown"
    assert record["lanes"]["wayback"]["hits"] == 3
    assert record["hits"] == 3
    text = render_coverage(record)
    assert "Partly searched: wayback (3 hits, then cooling down" in text
    assert ABSENCE_SENTENCE not in text


@pytest.mark.parametrize("host", ["nonexistent.example.org", "a" * 300 + ".example.org"])
def test_truth_10_a_host_the_text_checks_refuse_never_loses_the_skip(
    clock: FakeClock, host: str
) -> None:
    cov = Coverage(clock=clock)
    with cov.timed("wayback"):
        raise RateLimited("x", retry_after=30, host=host)
    lane = cov.to_dict()["lanes"]["wayback"]
    assert lane["status"] == "upstream_cooldown"
    assert lane["retry_after_s"] == 30
    assert lane["reason"] == "the source asked for a pause; about 30 s left"
    with cov.timed("cdx"):
        raise CapExceeded("cap", cap=10**400, used=1)  # a reason over 300 characters
    assert cov.to_dict()["lanes"]["cdx"]["status"] == "skipped_cap"


# ------------------------------------------------------------------------- mode


def _local(**extra: Any) -> SimpleNamespace:
    fields: dict[str, Any] = {"mode": "local", "bind_is_loopback": True, "require_token": False}
    return SimpleNamespace(**{**fields, **extra})


@pytest.mark.parametrize(
    "headers",
    [
        {
            "host": "localhost:8000",
            "sec-fetch-site": "cross-site",
            "sec-fetch-mode": "navigate",
            "sec-fetch-dest": "document",
            "referer": "https://other.example.net/",
        },
        {"host": "localhost:8000", "sec-fetch-site": "cross-site", "sec-fetch-dest": "image"},
        {"host": "localhost:8000", "sec-fetch-site": "same-site"},
        {"host": "127.0.0.1:8000", "referer": "https://other.example.net/page"},
        {"host": "127.0.0.1:8000", "referer": "not a url"},
    ],
)
def test_gates_06_a_cross_site_get_without_origin_is_shared(headers: dict[str, str]) -> None:
    assert request_mode(_local(), headers, "127.0.0.1", False) == SHARED


@pytest.mark.parametrize(
    "headers",
    [
        {"host": "localhost:8000", "sec-fetch-site": "same-origin"},
        {"host": "localhost:8000", "sec-fetch-site": "none"},
        {"host": "127.0.0.1:8000", "referer": "http://127.0.0.1:8000/search?q=x"},
        {"host": "localhost:8000", "referer": "http://localhost:8000/"},
    ],
)
def test_gates_06_the_operators_own_browser_stays_local(headers: dict[str, str]) -> None:
    assert request_mode(_local(), headers, "127.0.0.1", False) == LOCAL


def test_gates_07_with_a_token_configured_a_loopback_caller_needs_the_operator_token() -> None:
    headers = {"host": "127.0.0.1:8000", "connection": "close", "authorization": "Bearer x"}
    assert request_mode(_local(require_token=True), headers, "127.0.0.1", False) == SHARED
    assert request_mode(_local(), headers, "127.0.0.1", False, tokens_configured=True) == SHARED
    assert request_mode(_local(require_token=True), headers, "127.0.0.1", True) == LOCAL
    assert request_mode(_local(), headers, "127.0.0.1", False) == LOCAL  # no token at all
    with pytest.raises(ValueError):
        request_mode(_local(), headers, "127.0.0.1", False, tokens_configured="yes")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "name",
    [
        "X-Forwarded",
        "Forwarded-For",
        "X-Envoy-External-Address",
        "X-Original-Host",
        "CDN-Loop",
        "X-Azure-ClientIP",
    ],
)
def test_gates_07_more_proxy_markers_take_local_away(name: str) -> None:
    headers = {"host": "127.0.0.1:8000", name: "x"}
    assert request_mode(_local(), headers, "127.0.0.1", True) == SHARED


def test_gates_13_a_refused_value_is_never_echoed() -> None:
    with pytest.raises(ValueError) as caught:
        request_mode(_local(), {"host": "localhost"}, ("203.0.113.77", 51234), False)  # type: ignore[arg-type]
    assert "203.0.113.77" not in str(caught.value)
    with pytest.raises(ValueError) as caught:
        request_mode(_local(), [("authorization", "Bearer SECRETTOKEN123", "x")], "::1", False)
    assert "SECRETTOKEN123" not in str(caught.value)
    with pytest.raises(ValueError) as caught:
        request_mode(_local(), "authorization: Bearer SECRETTOKEN123", "::1", False)  # type: ignore[arg-type]
    assert "SECRETTOKEN123" not in str(caught.value)
    with pytest.raises(ValueError) as caught:
        request_mode(_local(), [(7, "Bearer SECRETTOKEN123")], "::1", False)
    assert "SECRETTOKEN123" not in str(caught.value)


# --------------------------------------------------------------------- licences


def _entry(**changes: Any) -> dict[str, Any]:
    item = {
        "name": "A test source",
        "licence": "CC-BY-4.0",
        "licence_url": None,
        "redistributable": "yes",
        "commercial_ok": "unknown",
        "serve_shared": True,
        "terms_checked_on": None,
        "notes": "",
    }
    item.update(changes)
    return item


def _manifest(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "sources.json"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "licence", ["Unknown", "UNKNOWN", "unknown.", "unknown\n", "NOASSERTION", "none", "TBD"]
)
def test_gates_11_no_spelling_of_an_unknown_licence_opens_the_export_gate(
    tmp_path: Path, licence: str
) -> None:
    document = {"schema_version": 1, "sources": {"x": _entry(licence=licence)}}
    with pytest.raises(ValueError):
        licences.load_sources(_manifest(tmp_path, json.dumps(document)))
    unchecked = {"x": _entry(licence=licence)}
    assert licences.redistributable("x", unchecked) is False
    assert (
        licences.gate([{"source_id": "x", "url": "http://example.com/"}], "export", unchecked) == []
    )


def test_gates_11_a_trailing_newline_never_passes_a_pattern(tmp_path: Path) -> None:
    bad_date = {"schema_version": 1, "sources": {"x": _entry(terms_checked_on="2026-03-01\n")}}
    bad_id = {"schema_version": 1, "sources": {"x\n": _entry()}}
    for document in (bad_date, bad_id):
        with pytest.raises(ValueError):
            licences.load_sources(_manifest(tmp_path, json.dumps(document)))


def test_gates_11_a_key_written_twice_is_refused(tmp_path: Path) -> None:
    first = json.dumps(_entry(serve_shared=False, redistributable="no"))
    second = json.dumps(_entry())
    twice = '{"schema_version": 1, "sources": {"x": ' + first + ', "x": ' + second + "}}"
    with pytest.raises(ValueError, match="twice"):
        licences.load_sources(_manifest(tmp_path, twice))
    field_twice = json.dumps(_entry())[:-1] + ', "serve_shared": false}'
    document = '{"schema_version": 1, "sources": {"x": ' + field_twice + "}}"
    with pytest.raises(ValueError, match="twice"):
        licences.load_sources(_manifest(tmp_path, document))


def test_gates_15_every_source_a_row_names_must_be_allowed() -> None:
    assert licences.gate([{"source": "wayback", "source_id": "delicious"}], "serve_shared") == []
    assert licences.gate([{"source": "delicious", "source_id": "wayback"}], "serve_shared") == []
    both_fine = {"source": "wayback", "source_id": "dmoz"}
    assert licences.gate([both_fine], "serve_shared") == [both_fine]
    hit_like = SimpleNamespace(page=SimpleNamespace(source="wayback"), source="delicious")
    assert licences.gate([hit_like], "serve_shared") == []
    plain = SimpleNamespace(page=SimpleNamespace(source="wayback"))
    assert licences.gate([plain], "serve_shared") == [plain]


def test_gates_12_the_packaged_manifest_claims_only_what_the_research_supports() -> None:
    sources = licences.load_sources()
    wikipedia = sources["wikipedia"]
    # The research gives no licence and no commercial terms for the link tables.
    assert wikipedia["commercial_ok"] == "unknown"
    assert "link tables" in wikipedia["notes"] and "article text" in wikipedia["notes"]
    assert "not the current wording" in sources["wayback"]["notes"]
    document = json.loads(
        (Path(licences.__file__).parent / "data" / "sources.json").read_text(encoding="utf-8")
    )
    assert "commercial_ok is recorded for people; no gate reads it yet" in document["about"]


# ------------------------------------------------------------------------- keys

STEP_PLANS = {
    "anonymous": {"per_minute": 5, "per_day": 0},
    "daily": {"per_minute": 0, "per_day": 3},
    "operator": {"per_minute": 0, "per_day": 0},
}


def test_gates_17_a_clock_step_back_within_the_minute_never_refills_it(
    tmp_path: Path, clock: FakeClock
) -> None:
    with KeyStore(tmp_path / "keys.db", STEP_PLANS, clock=clock) as ks:
        assert all(ks.check_limits(None, "192.0.2.1", "/v1/search_past")[0] for _ in range(5))
        clock.now -= 100
        allowed, wait = ks.check_limits(None, "192.0.2.1", "/v1/search_past")
        assert allowed is False and 1 <= wait <= 60


def test_gates_17_a_clock_step_back_across_midnight_never_reopens_the_day(
    tmp_path: Path, clock: FakeClock
) -> None:
    midnight = T0 + 12 * 3600  # T0 is 12:00 UTC
    with KeyStore(tmp_path / "keys.db", STEP_PLANS, clock=clock) as ks:
        info = ks.authenticate(ks.create_token("example lab", "daily"))
        clock.now = midnight + 10
        allowed = [ks.check_limits(info, None, "/v1/search_past")[0] for _ in range(3)]
        clock.now = midnight - 20  # back into the previous UTC day
        allowed += [ks.check_limits(info, None, "/v1/search_past")[0] for _ in range(3)]
        clock.now = midnight + 30
        allowed += [ks.check_limits(info, None, "/v1/search_past")[0] for _ in range(3)]
        assert allowed.count(True) == 3


# ------------------------------------------------------------------------ voice


def test_truth_01_an_explicit_withdrawal_of_unknown_kind_is_hidden() -> None:
    diary = {"url": "http://alice.example.org/diary/", "withdrawn": True}
    assert visibility({**diary, "withdrawal_source": "explicit"}, "shared") == (
        "hidden",
        WITHDRAWN_REASON,
    )
    member = {"url": "http://www.geocities.com/Athens/1234/", "withdrawn": True}
    assert visibility({**member, "voice_kind": "unknown"}, "shared")[0] == "hidden"
    assert visibility({"withdrawn": True}, "shared")[0] == "hidden"
    # Inferred from absence on a voice of unknown kind: a dead link is not a withdrawal.
    assert visibility({**diary, "withdrawal_source": "inferred"}, "shared") == ("visible", "")
    # Known to be an organisation: visible.
    assert visibility({**diary, "voice_kind": "organisation"}, "shared") == ("visible", "")


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("http://example.edu/~j.smith", "example.edu/~j.smith"),
        ("http://example.edu/~j.smith/", "example.edu/~j.smith"),
        ("http://example.edu/~k.jones", "example.edu/~k.jones"),
        ("http://members.example.net/alice.smith", "members.example.net/alice.smith"),
        ("http://www.geocities.com/john.doe", "geocities.com/john.doe"),
        ("http://members.example.net/alice.smith/index.html", "members.example.net/alice.smith"),
    ],
)
def test_truth_02_a_dotted_member_name_is_a_folder(url: str, key: str) -> None:
    assert voice_key(url) == key


def test_truth_02_a_withdrawn_dotted_member_page_is_hidden() -> None:
    assert voice_kind("http://example.edu/~j.smith") == "personal"
    record = {
        "url": "http://example.edu/~j.smith",
        "withdrawn": True,
        "withdrawal_source": "inferred",
    }
    assert visibility(record, "shared")[0] == "hidden"


@pytest.mark.parametrize(
    ("url", "paths"),
    [
        ("http://www.geocities.com/Area51/1234/", ["Top/Arts/Movies/Titles/S/Star_Wars/News_and_Media"]),
        ("http://example.edu/~alice/", ["Top/Arts/Music/Business"]),
    ],
)  # fmt: skip
def test_truth_03_a_directory_hint_never_lifts_a_personal_address(
    url: str, paths: list[str]
) -> None:
    card = {"dir_paths": paths}
    assert voice_kind(url, card) == "personal"
    record = {"url": url, "withdrawn": True, "card": card, "withdrawal_source": "inferred"}
    assert visibility(record, "shared")[0] == "hidden"


@pytest.mark.parametrize(
    "url",
    [
        "http://www.geocities.com/alice/",
        "http://www.geocities.com/alice/2004/",
        "http://www.geocities.com/alice/2005/trip.html",
        "http://www.geocities.com/alice/photos/2004/",
        "http://www.geocities.com/~alice/",
    ],
)
def test_truth_04_one_geocities_vanity_member_is_one_voice(url: str) -> None:
    assert voice_key(url) == "geocities.com/alice"


def test_truth_04_neighbourhood_addresses_and_mirrors() -> None:
    assert voice_key("http://www.oocities.org/Athens/1234/") == "geocities.com/athens/1234"
    assert voice_key("http://www.reocities.com/Athens/1234/") == "geocities.com/athens/1234"
    assert voice_key("http://www.geocities.com/RodeoDrive/1234/") == "geocities.com/rodeodrive/1234"
    assert voice_key("http://www.geocities.com/PicketFence/Porch/5678/") == (
        "geocities.com/picketfence/porch/5678"
    )


def test_truth_05_routing_and_service_folders_on_member_hosts() -> None:
    alice = voice_key("http://members.example.net/_ht_a/alice/")
    bob = voice_key("http://members.example.net/_ht_a/bob/")
    assert alice == "members.example.net/alice" and bob == "members.example.net/bob"
    assert voice_key("http://users.example.net/a/alice/") == "users.example.net/alice"
    assert voice_key("http://members.example.org/login") == "members.example.org"
    assert voice_kind("http://members.example.org/login") == "unknown"
    assert voice_key("http://members.example.org/cgi-bin/x") == "members.example.org"


def test_truth_06_a_journal_named_in_the_query_is_that_journal() -> None:
    url = "http://www.livejournal.com/talkread.bml?journal=alice&itemid=123"
    assert voice_key(url) == "alice.livejournal.com"
    assert voice_kind(url) == "personal"
    assert voice_key("http://www.livejournal.com/userinfo.bml?user=bob") == "bob.livejournal.com"
    assert voice_key("http://www.livejournal.com/support/faq.bml") == "livejournal.com"
