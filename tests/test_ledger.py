"""The exclusion ledger: append-only entries and lifts, boundary matching, ranges, the HMAC feed."""

from __future__ import annotations

import json
import random
import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from pastsearch import ledger as ledger_module
from pastsearch.ledger import (
    MIN_KEY_BYTES,
    ORIGIN_CLASSES,
    REASONS,
    ExclusionLedger,
    hmac_key_from_env,
    hmac_prefix,
    origin_class,
)
from pastsearch.models import Page
from pastsearch.util import url_key
from tests.helpers import DAY, T0, FakeClock

ROOT = Path(__file__).resolve().parent.parent
KEY = b"0123456789abcdef-test-ledger-key"


def boundary_match(prefix: str, key: str) -> bool:
    """Stand-in for surt.surt_prefix_matches: a prefix matches at the SURT host or a path boundary.

    ``com,example)/foo/`` covers ``com,example)/foo`` (the folder itself),
    ``com,example)/foo/bar`` but never ``com,example)/foobar``; ``com,example,``
    covers every subdomain of example.com.
    """
    if key == prefix or key == prefix.rstrip("/"):
        return True
    if prefix.endswith((")", "/", ",")):
        return key.startswith(prefix)
    return key.startswith((prefix + "/", prefix + "?"))


@pytest.fixture
def make_ledger(tmp_path: Path, clock: FakeClock) -> Iterator[Callable[..., ExclusionLedger]]:
    """A factory of ledgers on tmp_path/ledger.db with the stand-in key and matcher; all closed after."""
    made: list[ExclusionLedger] = []

    def make(**kwargs: Any) -> ExclusionLedger:
        kwargs.setdefault("clock", clock)
        kwargs.setdefault("key_fn", url_key)
        kwargs.setdefault("prefix_fn", boundary_match)
        path = kwargs.pop("path", tmp_path / "ledger.db")
        led = ExclusionLedger(path, **kwargs)
        made.append(led)
        return led

    yield make
    for led in made:
        led.close()


@pytest.fixture
def led(make_ledger: Callable[..., ExclusionLedger]) -> ExclusionLedger:
    return make_ledger()


def count_rows(path: Path, table: str) -> int:
    with closing(sqlite3.connect(path)) as conn:
        return int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])


# ---------------------------------------------------------------- boundary rule


def test_a_folder_prefix_never_matches_a_sibling_that_shares_its_letters(
    led: ExclusionLedger,
) -> None:
    led.add("com,example)/foo/", reason="owner_request")
    assert led.is_excluded("com,example)/foo/bar")
    assert led.is_excluded("com,example)/foo")  # the folder page itself
    assert not led.is_excluded("com,example)/foobar")
    assert led.is_excluded("http://example.com/foo/bar.html")
    assert led.is_excluded("https://www.example.com/foo/")
    assert not led.is_excluded("http://example.com/foobar")
    assert not led.is_excluded("http://example.org/foo/bar")


def test_a_host_prefix_covers_the_host_and_a_comma_prefix_its_subdomains(
    led: ExclusionLedger,
) -> None:
    led.add("com,example)")
    assert led.is_excluded("http://example.com/any/page")
    assert not led.is_excluded("http://blog.example.com/")
    assert not led.is_excluded("http://example.community/")
    led.add("org,example,")
    assert led.is_excluded("http://blog.example.org/post/1")
    assert led.is_excluded("http://a.b.example.org/")
    assert not led.is_excluded("http://example.org.example.net/")


def test_the_real_canonicaliser_keeps_the_boundary_rule(tmp_path: Path, clock: FakeClock) -> None:
    with ExclusionLedger(tmp_path / "real.db", clock=clock) as real:
        real.add("com,example)/foo/")
        assert real.is_excluded("com,example)/foo/bar")
        assert not real.is_excluded("com,example)/foobar")
        assert real.is_excluded("http://example.com/foo/bar")
        assert real.is_excluded("https://www.example.com/foo/")
        assert not real.is_excluded("http://example.com/foobar")
        real.add("org,example,")
        assert real.is_excluded("http://blog.example.org/x")
        assert real.is_excluded("http://example.org/")
        assert not real.is_excluded("http://examples.org/")
        with pytest.raises(ValueError, match="refuses"):
            real.add("com,example)foo")
        with pytest.raises(ValueError, match="host"):
            real.add("mailto:someone@example.com")
        assert len(real.entries()) == 2


def test_a_prefix_the_matcher_cannot_read_is_refused(
    make_ledger: Callable[..., ExclusionLedger],
) -> None:
    def strict(prefix: str, key: str) -> bool:
        if prefix.endswith(")x"):
            raise ValueError("not a prefix form I know")
        return boundary_match(prefix, key)

    led = make_ledger(prefix_fn=strict)
    with pytest.raises(ValueError, match="refuses"):
        led.add("com,example)x")
    assert led.entries() == []
    assert not led.is_excluded("com,example)x")


def test_the_index_never_loses_a_match_that_a_full_scan_finds(
    make_ledger: Callable[..., ExclusionLedger],
) -> None:
    rng = random.Random(20261215)
    hosts = ["com,example", "com,example,blog", "org,example", "net,example:8080", "192.0.2.1"]
    paths = ["/", "/a", "/a/", "/a/b", "/ab", "/a/b/c", "/b/"]
    prefixes = {"com,", "com,example,", "org,example)"}
    for _ in range(30):
        prefixes.add(rng.choice(hosts) + ")" + rng.choice(paths))
    led = make_ledger()
    for prefix in sorted(prefixes):
        led.add(prefix)
    keys = [h + ")" + p for h in hosts for p in paths] + ["com,example,www)/a", "uk,co,example)/"]
    for key in keys:
        expected = any(boundary_match(prefix, key) for prefix in prefixes)
        assert led.is_excluded(key) is expected, key


def test_prefixes_and_keys_are_compared_in_lower_case(led: ExclusionLedger) -> None:
    led.add("  COM,Example)/Foo/  ")
    assert led.entries()[0].prefix == "com,example)/foo/"
    assert led.is_excluded("com,example)/foo/x")
    assert led.is_excluded("COM,EXAMPLE)/FOO/X")


def test_a_replay_link_is_checked_as_the_page_it_replays(led: ExclusionLedger) -> None:
    led.add("http://example.com/x")
    assert led.is_excluded("https://web.archive.org/web/20090101000000id_/http://example.com/x")
    assert led.entries()[0].prefix == "com,example)/x"
    led.add("https://web.archive.org/web/2010/http://example.net/y")
    assert led.entries()[1].prefix == "net,example)/y"
    assert led.is_excluded("http://example.net/y")


def test_add_rejects_bad_input(led: ExclusionLedger) -> None:
    with pytest.raises(ValueError, match="reason"):
        led.add("com,example)/", reason="because")
    with pytest.raises(ValueError, match="prefix"):
        led.add("")
    with pytest.raises(ValueError, match="prefix"):
        led.add(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="host"):
        led.add("mailto:someone@example.com")
    with pytest.raises(ValueError, match="prefix"):
        led.add("com,example)/a b")
    with pytest.raises(ValueError, match="origin"):
        led.add("com,example)/", origin=3)  # type: ignore[arg-type]
    assert led.entries() == []


def test_is_excluded_rejects_bad_input(led: ExclusionLedger) -> None:
    with pytest.raises(ValueError):
        led.is_excluded("")
    with pytest.raises(ValueError):
        led.is_excluded(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="host"):
        led.is_excluded("javascript:void(0)")


# ------------------------------------------------------------------ time ranges


def test_a_range_covers_its_whole_named_periods(led: ExclusionLedger) -> None:
    led.add("http://example.com/a", from_ts="2005", to_ts="2009", reason="legal")
    assert not led.is_excluded("http://example.com/a", "2004-12-31T23:59:59Z")
    assert led.is_excluded("http://example.com/a", "2005-01-01T00:00:00Z")
    assert led.is_excluded("http://example.com/a", "20091231235959")
    assert led.is_excluded("http://example.com/a", datetime(2007, 6, 1, tzinfo=UTC))
    assert not led.is_excluded("http://example.com/a", "2010-01-01T00:00:00Z")
    assert not led.is_excluded("http://example.com/a", 2010)
    entry = led.entries()[0]
    assert (entry.from_ts, entry.to_ts) == ("2005-01-01T00:00:00Z", "2009-12-31T23:59:59Z")


def test_an_unknown_or_unreadable_time_matches_any_range(led: ExclusionLedger) -> None:
    led.add("http://example.com/a", from_ts="2005", to_ts="2009")
    assert led.is_excluded("http://example.com/a")
    assert led.is_excluded("http://example.com/a", None)
    assert led.is_excluded("http://example.com/a", "sometime in the nineties")


def test_open_ended_ranges(led: ExclusionLedger) -> None:
    led.add("http://example.com/from", from_ts="2008-03-01")
    led.add("http://example.com/to", to_ts="2008-03-01")
    assert not led.is_excluded("http://example.com/from", "2008-02-29T23:59:59Z")
    assert led.is_excluded("http://example.com/from", "2030-01-01")
    assert led.is_excluded("http://example.com/to", "1996-01-01")
    assert led.is_excluded("http://example.com/to", "2008-03-01T23:59:59Z")  # the whole day
    assert not led.is_excluded("http://example.com/to", "2008-03-02T00:00:00Z")


def test_an_upper_bound_at_midnight_means_that_whole_day(led: ExclusionLedger) -> None:
    led.add("http://example.com/a", to_ts=datetime(2008, 3, 1, tzinfo=UTC))
    led.add("http://example.com/b", to_ts="2008-03-01T00:00:00Z")
    led.add("http://example.com/c", to_ts="2008-03-01T06:30:00Z")  # a time of day is exact
    for url in ("http://example.com/a", "http://example.com/b"):
        assert led.is_excluded(url, "2008-03-01T18:00:00Z")
        assert not led.is_excluded(url, "2008-03-02T00:00:00Z")
    assert not led.is_excluded("http://example.com/c", "2008-03-01T06:30:01Z")
    assert [e.to_ts for e in led.entries()] == [
        "2008-03-01T23:59:59Z",
        "2008-03-01T23:59:59Z",
        "2008-03-01T06:30:00Z",
    ]


def test_a_bad_range_is_refused(led: ExclusionLedger) -> None:
    with pytest.raises(ValueError, match="from_ts"):
        led.add("http://example.com/", from_ts="not a date")
    with pytest.raises(ValueError, match="to_ts"):
        led.add("http://example.com/", to_ts="2009-02-30")
    with pytest.raises(ValueError, match="after"):
        led.add("http://example.com/", from_ts="2010", to_ts="2009")
    assert led.entries() == []


def test_one_entry_of_several_is_enough(led: ExclusionLedger) -> None:
    led.add("com,example)/", from_ts="2001", to_ts="2002")
    led.add("com,example)/a/", from_ts="2005", to_ts="2006")
    assert led.is_excluded("http://example.com/a/b", "2001-06-01")
    assert led.is_excluded("http://example.com/a/b", "2005-06-01")
    assert not led.is_excluded("http://example.com/a/b", "2003-06-01")
    assert not led.is_excluded("http://example.com/c", "2005-06-01")


# ------------------------------------------------------------------------ lifts


def test_a_lift_restores_and_keeps_the_history(led: ExclusionLedger, tmp_path: Path) -> None:
    entry_id = led.add("http://example.com/a", reason="owner_request", origin="operator:cli")
    assert led.is_excluded("http://example.com/a")
    assert led.lift(entry_id, "the owner withdrew the request") is None
    assert not led.is_excluded("http://example.com/a")
    assert count_rows(tmp_path / "ledger.db", "entries") == 1
    assert count_rows(tmp_path / "ledger.db", "lifts") == 1
    assert [e.lifted for e in led.entries()] == [True]
    assert led.entries(include_lifted=False) == []
    again = led.add("http://example.com/a")  # excluded again by a new entry
    assert again != entry_id and led.is_excluded("http://example.com/a")


def test_lift_rejects_bad_input(led: ExclusionLedger) -> None:
    entry_id = led.add("http://example.com/a")
    with pytest.raises(ValueError, match="no entry"):
        led.lift(entry_id + 1, "typo")
    with pytest.raises(ValueError, match="reason"):
        led.lift(entry_id, "  ")
    with pytest.raises(ValueError, match="entry id"):
        led.lift(True, "bool is not an id")  # type: ignore[arg-type]
    led.lift(entry_id, "done")
    with pytest.raises(ValueError, match="already lifted"):
        led.lift(entry_id, "done twice")
    assert led.freshness()["lifted"] == 1


# ---------------------------------------------------------------------- version


def test_version_changes_on_every_write_and_is_stable_otherwise(
    led: ExclusionLedger, tmp_path: Path, clock: FakeClock
) -> None:
    seen = [led.version()]
    assert led.version() == seen[0]
    first = led.add("http://example.com/a")
    seen.append(led.version())
    led.add("http://example.com/b", from_ts="2001")
    seen.append(led.version())
    led.lift(first, "lifted")
    seen.append(led.version())
    assert len(set(seen)) == 4
    # Reading changes nothing.
    led.is_excluded("http://example.com/a")
    led.filter([{"url": "http://example.com/b"}])
    led.freshness()
    led.entries()
    led.needs_recheck({"checked_at": "2026-01-01"}, "shared")
    with ExclusionLedger(tmp_path / "ledger.db", hmac_key=KEY, clock=clock) as keyed:
        keyed.export_hmac(tmp_path / "feed.jsonl")
        assert keyed.version() == seen[-1]  # a second instance agrees on the version
    assert led.version() == seen[-1]


def test_a_failed_write_does_not_change_the_version(led: ExclusionLedger) -> None:
    before = led.version()
    with pytest.raises(ValueError):
        led.add("http://example.com/", reason="nope")
    with pytest.raises(ValueError):
        led.lift(99, "nothing there")
    assert led.version() == before


# ----------------------------------------------------------- several processes


def test_a_second_instance_sees_new_entries_and_lifts(
    make_ledger: Callable[..., ExclusionLedger],
) -> None:
    reader = make_ledger()
    writer = make_ledger()
    assert not reader.is_excluded("http://example.com/a")  # the reader has loaded its cache
    entry_id = writer.add("http://example.com/a")
    assert reader.is_excluded("http://example.com/a")
    assert reader.version() == writer.version()
    writer.lift(entry_id, "lifted elsewhere")
    assert not reader.is_excluded("http://example.com/a")


def test_a_second_process_sees_new_entries(led: ExclusionLedger, tmp_path: Path) -> None:
    assert not led.is_excluded("http://example.org/private/page")
    code = (
        "import sys\n"
        "from pastsearch.ledger import ExclusionLedger\n"
        "from pastsearch.util import url_key\n"
        "with ExclusionLedger(sys.argv[1], key_fn=url_key, prefix_fn=lambda p, k: k.startswith(p)) as led:\n"
        "    print(led.add('org,example)/private/', reason='legal', origin='operator:test'))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path / "ledger.db")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert int(done.stdout.strip()) == 1
    assert led.is_excluded("http://example.org/private/page")
    assert led.freshness()["by_reason"]["legal"] == 1


# ------------------------------------------------------------------ append-only


_ALLOWED_SQL = re.compile(
    r"^(SELECT|PRAGMA|BEGIN|COMMIT|ROLLBACK|CREATE (TABLE|TRIGGER|INDEX) IF NOT EXISTS"
    r"|INSERT INTO (entries|lifts)\b)",
    re.IGNORECASE,
)


def test_no_method_updates_or_deletes_a_row(
    make_ledger: Callable[..., ExclusionLedger], tmp_path: Path
) -> None:
    statements: list[str] = []
    led = make_ledger(trace=statements.append, hmac_key=KEY)
    first = led.add("http://example.com/a", from_ts="2001", to_ts="2002", origin="operator:x")
    led.add("com,example,")
    led.lift(first, "lifted")
    led.is_excluded("http://example.com/a", "2001-05-01")
    led.filter([{"url": "http://example.com/a"}, Page(url="http://example.net/", host="")])
    led.observe_cdx("http://example.net/gone", 403, [])
    led.observe_cdx("http://example.net/gone", 403, [])
    led.observe_cdx("http://example.net/vanished", 200, [], held=["20090101000000"])
    led.needs_recheck({"added_at": "2026-01-01"}, "shared")
    led.version()
    led.freshness()
    led.entries()
    led.export_hmac(tmp_path / "feed.jsonl")
    led.purge(FakeStore([("http://example.com/a", None)]))
    with pytest.raises(ValueError):
        led.lift(first, "again")
    assert statements, "the trace saw nothing"
    offending = [s for s in statements if not _ALLOWED_SQL.match(s.strip())]
    assert offending == []
    written = [s for s in statements if s.strip().upper().startswith("INSERT")]
    assert all("OR REPLACE" not in s.upper() for s in written)


def test_the_database_itself_refuses_updates_and_deletes(
    led: ExclusionLedger, tmp_path: Path
) -> None:
    entry_id = led.add("http://example.com/a")
    led.lift(entry_id, "lifted")
    with closing(sqlite3.connect(tmp_path / "ledger.db")) as raw:
        for sql in (
            "UPDATE entries SET prefix = 'x'",
            "DELETE FROM entries",
            "UPDATE lifts SET reason = 'x'",
            "DELETE FROM lifts",
        ):
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                raw.execute(sql)
    assert count_rows(tmp_path / "ledger.db", "entries") == 1


def test_the_file_is_created_on_first_use_in_wal_mode(tmp_path: Path, clock: FakeClock) -> None:
    path = tmp_path / "sub" / "ledger.db"
    led = ExclusionLedger(path, clock=clock, key_fn=url_key, prefix_fn=boundary_match)
    try:
        assert not path.exists()
        assert not led.is_excluded("http://example.com/")
        assert path.exists()
        with closing(sqlite3.connect(path)) as raw:
            assert raw.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        led.close()


def test_a_closed_ledger_refuses_work(tmp_path: Path, clock: FakeClock) -> None:
    led = ExclusionLedger(tmp_path / "l.db", clock=clock, key_fn=url_key, prefix_fn=boundary_match)
    led.add("com,example)/")
    led.close()
    led.close()  # twice is fine
    with pytest.raises(RuntimeError, match="closed"):
        led.is_excluded("com,example)/")


def test_constructor_rejects_bad_arguments(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="path"):
        ExclusionLedger(3)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="clock"):
        ExclusionLedger(tmp_path / "l.db", clock=5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="key_fn"):
        ExclusionLedger(tmp_path / "l.db", key_fn="url_key")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="prefix_fn"):
        ExclusionLedger(tmp_path / "l.db", prefix_fn=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="trace"):
        ExclusionLedger(tmp_path / "l.db", trace="yes")  # type: ignore[arg-type]


def test_the_defaults_are_imported_only_when_used(tmp_path: Path) -> None:
    # Building a ledger with the default canonicaliser and reading its version never calls it.
    with ExclusionLedger(tmp_path / "l.db") as led:
        assert led.version()


# ------------------------------------------------------------------ filter rows


def test_filter_drops_excluded_rows_and_keeps_the_order(led: ExclusionLedger) -> None:
    led.add("com,example)/private/", from_ts="2005", to_ts="2006")
    rows = [
        {"url": "http://example.com/public", "capture_ts": "2005-03-01T00:00:00Z"},
        {"url": "http://example.com/private/a", "capture_ts": "2005-03-01T00:00:00Z"},
        {"url": "http://example.com/private/b", "capture_ts": "2009-03-01T00:00:00Z"},
        {"url": "http://example.com/private/c"},
        {"url": "not a url at all"},
        {"capture_ts": "2005-03-01"},
        Page(url="http://example.com/private/d", host="", capture_ts="2005-07-01T00:00:00Z"),
        Page(url="http://example.com/other", host="", capture_ts="2005-07-01T00:00:00Z"),
        {"original": "http://example.com/private/e", "timestamp": "20050101000000"},
    ]
    kept = led.filter(rows)
    assert kept == [rows[0], rows[2], rows[7]]


def test_filter_takes_a_key_function(led: ExclusionLedger) -> None:
    led.add("http://example.com/x")
    rows = [("http://example.com/x", None), ("http://example.com/y", None)]
    assert led.filter(rows, key=lambda row: row) == [rows[1]]
    with pytest.raises(ValueError, match="key"):
        led.filter(rows, key=lambda row: row[0])  # type: ignore[arg-type,return-value]
    with pytest.raises(ValueError, match="rows"):
        led.filter({"url": "http://example.com/x"})  # type: ignore[arg-type]


# ------------------------------------------------------------------ observe_cdx


def test_a_cdx_403_adds_one_observed_entry(led: ExclusionLedger) -> None:
    first = led.observe_cdx("http://example.com/blocked", 403, [])
    assert isinstance(first, int)
    assert led.is_excluded("http://example.com/blocked", "2003-01-01")
    again = led.observe_cdx("https://www.example.com/blocked", 403, [{"ignored": True}])
    assert again == first  # no duplicate while the first is in force
    entries = led.entries()
    assert len(entries) == 1
    assert (entries[0].reason, origin_class(entries[0].origin)) == ("observed_403", "observed")
    led.lift(first, "checked by hand: the site is back")
    third = led.observe_cdx("http://example.com/blocked", 403, [])
    assert third not in (None, first)


def test_a_capture_held_before_and_now_gone_adds_a_vanished_entry(led: ExclusionLedger) -> None:
    assert led.observe_cdx("http://example.com/a", 200, [], held=[]) is None
    assert (
        led.observe_cdx("http://example.com/a", 200, [{"timestamp": "20090101"}], held=["20090101"])
        is None
    )
    assert not led.is_excluded("http://example.com/a")
    vanished = led.observe_cdx("http://example.com/a", 200, [], held=["20090101000000"])
    assert isinstance(vanished, int)
    assert led.entries()[0].reason == "observed_vanished"
    assert led.is_excluded("http://example.com/a", "2009-01-01")
    assert led.observe_cdx("http://example.com/a", 200, None, held=["20090101000000"]) == vanished


def test_other_cdx_answers_add_nothing(led: ExclusionLedger) -> None:
    for status in (200, 404, 429, 500, 503):
        assert led.observe_cdx("http://example.com/a", status, [{"timestamp": "2009"}]) is None
    assert led.observe_cdx("http://example.com/a", 404, [], held=["2009"]) is None
    assert led.entries() == []


def test_observe_cdx_rejects_bad_input(led: ExclusionLedger) -> None:
    with pytest.raises(ValueError, match="status"):
        led.observe_cdx("http://example.com/a", "403", [])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="status"):
        led.observe_cdx("http://example.com/a", True, [])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="status"):
        led.observe_cdx("http://example.com/a", 1000, [])
    with pytest.raises(ValueError):
        led.observe_cdx("", 403, [])


# ---------------------------------------------------------------- needs_recheck


def test_shared_mode_rechecks_a_quote_last_confirmed_too_long_ago(led: ExclusionLedger) -> None:
    def iso(seconds: float) -> str:
        return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    old = {"checked_at": iso(T0 - 31 * DAY)}
    fresh = {"checked_at": iso(T0 - 29 * DAY)}
    edge = {"checked_at": iso(T0 - 30 * DAY)}
    assert led.needs_recheck(old, "shared") is True
    assert led.needs_recheck(fresh, "shared") is False
    assert led.needs_recheck(edge, "shared") is False
    assert led.needs_recheck(fresh, "shared", recheck_days=7) is True
    # The stored-at time stands in when there was never a check.
    assert led.needs_recheck({"added_at": iso(T0 - 40 * DAY)}, "shared") is True
    assert led.needs_recheck({"added_at": iso(T0 - DAY)}, "shared") is False
    # A later check wins over the stored-at time.
    both = {"checked_at": iso(T0 - DAY), "added_at": iso(T0 - 400 * DAY)}
    assert led.needs_recheck(both, "shared") is False
    # Objects with attributes work too.
    page = Page(url="http://example.com/", host="")
    page.checked_at = iso(T0 - 90 * DAY)  # type: ignore[attr-defined]
    assert led.needs_recheck(page, "shared") is True


def test_shared_mode_rechecks_when_the_last_check_is_unknown_or_in_the_future(
    led: ExclusionLedger,
) -> None:
    assert led.needs_recheck({}, "shared") is True
    assert led.needs_recheck({"checked_at": "garbled"}, "shared") is True
    soon = datetime.fromtimestamp(T0 + 3600, UTC)
    assert led.needs_recheck({"checked_at": soon}, "shared") is True
    nearly_now = datetime.fromtimestamp(T0 + 30, UTC)  # inside the clock-skew allowance
    assert led.needs_recheck({"checked_at": nearly_now}, "shared") is False


def test_local_mode_never_rechecks(led: ExclusionLedger) -> None:
    assert led.needs_recheck({}, "local") is False
    assert led.needs_recheck({"checked_at": "1999-01-01"}, "local") is False


def test_needs_recheck_rejects_bad_input(led: ExclusionLedger) -> None:
    with pytest.raises(ValueError, match="mode"):
        led.needs_recheck({}, "public")
    for days in (0, -1, True, 1.5):
        with pytest.raises(ValueError, match="recheck_days"):
            led.needs_recheck({}, "shared", recheck_days=days)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="record"):
        led.needs_recheck(None, "shared")


def test_needs_recheck_follows_the_injected_clock(led: ExclusionLedger, clock: FakeClock) -> None:
    record = {"checked_at": datetime.fromtimestamp(T0, UTC)}
    assert led.needs_recheck(record, "shared") is False
    clock.advance(30 * DAY + 1)
    assert led.needs_recheck(record, "shared") is True


# ------------------------------------------------------------------- freshness


def test_freshness_reports_newest_time_and_counts(led: ExclusionLedger, clock: FakeClock) -> None:
    empty = led.freshness()
    assert empty["newest_added_at"] is None and empty["entries"] == 0
    assert set(empty["by_reason"]) == set(REASONS)
    assert set(empty["by_origin"]) == set(ORIGIN_CLASSES)
    a = led.add("http://example.com/a", reason="legal", origin="archive:letter of 2026-02")
    clock.advance(DAY)
    led.add("http://example.com/b", reason="legal", origin="operator:cli")
    led.add("http://example.com/c", reason="robots", origin="free text with no class")
    led.observe_cdx("http://example.com/d", 403, [])
    clock.advance(DAY)
    led.lift(a, "superseded")
    fresh = led.freshness()
    assert fresh["newest_added_at"] == "2026-03-03T12:00:00Z"  # the lift is the last update
    assert (fresh["entries"], fresh["active"], fresh["lifted"]) == (4, 3, 1)
    assert fresh["by_reason"]["legal"] == 1 and fresh["by_reason"]["robots"] == 1
    assert fresh["by_reason"]["observed_403"] == 1 and fresh["by_reason"]["operator"] == 0
    assert fresh["by_origin"] == {
        "operator": 1,
        "observed": 1,
        "archive": 0,
        "partner": 0,
        "other": 1,
    }
    assert fresh["version"] == led.version()
    assert "free text" not in json.dumps(fresh)  # origin details stay in the ledger


def test_origin_class_reads_the_text_before_the_colon() -> None:
    assert origin_class("observed:cdx") == "observed"
    assert origin_class(" Operator : cli") == "operator"
    assert origin_class("archive") == "archive"
    assert origin_class("") == "other"
    assert origin_class("someone at example.org") == "other"


# ---------------------------------------------------------------- the HMAC feed


def test_export_is_refused_without_a_key(led: ExclusionLedger, tmp_path: Path) -> None:
    led.add("http://example.com/a")
    with pytest.raises(ValueError, match="key"):
        led.export_hmac(tmp_path / "feed.jsonl")
    assert not (tmp_path / "feed.jsonl").exists()


def test_the_feed_holds_only_keyed_hashes_and_ranges(
    make_ledger: Callable[..., ExclusionLedger], tmp_path: Path
) -> None:
    led = make_ledger(hmac_key=KEY)
    led.add("http://example.com/private/", from_ts="2005", to_ts="2006", origin="operator:x")
    led.add("http://example.com/private/", from_ts="2005", to_ts="2006")  # the same line twice
    led.add("com,example,secret,")
    lifted = led.add("http://example.org/lifted")
    led.lift(lifted, "back")
    feed = tmp_path / "out" / "feed.jsonl"
    assert led.export_hmac(feed) == 2
    text = feed.read_text(encoding="utf-8")
    lines = [json.loads(line) for line in text.splitlines()]
    assert len(lines) == 2
    assert all(set(line) == {"prefix_hmac", "from_ts", "to_ts"} for line in lines)
    for needle in ("example", "com,", "private", "secret", "lifted", KEY.decode()):
        assert needle not in text
    digests = {line["prefix_hmac"] for line in lines}
    # A partner holding the key can test membership ...
    assert hmac_prefix(KEY, "com,example)/private") in digests
    assert hmac_prefix(KEY, "com,example,secret,") in digests
    ranged = next(line for line in lines if line["from_ts"])
    assert (ranged["from_ts"], ranged["to_ts"]) == ("2005-01-01T00:00:00Z", "2006-12-31T23:59:59Z")
    # ... and without it cannot: another key gives other digests.
    other = b"another-key-of-16-bytes-or-more"
    assert hmac_prefix(other, "com,example)/private") not in digests
    assert hmac_prefix(KEY, "org,example)/lifted") not in digests


def test_the_key_never_shows_in_repr_or_errors(tmp_path: Path) -> None:
    with ExclusionLedger(tmp_path / "l.db", hmac_key=KEY) as led:
        assert KEY.decode() not in repr(led)
        assert KEY.decode() not in str(vars(led))
    with pytest.raises(ValueError, match="short") as short:
        ExclusionLedger(tmp_path / "l.db", hmac_key="tooshort")
    assert "tooshort" not in str(short.value)
    with pytest.raises(ValueError, match="key"):
        ExclusionLedger(tmp_path / "l.db", hmac_key=12345678901234567890)  # type: ignore[arg-type]


def test_hmac_prefix_matches_the_stored_spelling_and_validates_the_key() -> None:
    assert hmac_prefix(KEY, " COM,Example)/A ") == hmac_prefix(KEY, "com,example)/a")
    assert hmac_prefix(KEY.decode(), "com,example)/a") == hmac_prefix(KEY, "com,example)/a")
    assert len(hmac_prefix(KEY, "com,example)/a")) == 64
    with pytest.raises(ValueError, match="short"):
        hmac_prefix(b"x" * (MIN_KEY_BYTES - 1), "com,example)/a")
    with pytest.raises(ValueError, match="prefix"):
        hmac_prefix(KEY, "")


def test_the_key_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    assert hmac_key_from_env({}) is None
    assert hmac_key_from_env({"PASTSEARCH_LEDGER_KEY": ""}) is None
    assert hmac_key_from_env({"PASTSEARCH_LEDGER_KEY": KEY.decode()}) == KEY
    monkeypatch.setenv("PASTSEARCH_LEDGER_KEY", KEY.decode())
    assert hmac_key_from_env() == KEY


# ----------------------------------------------------------------------- purge


class FakeStore:
    """Stand-in for Store.purge(match): asks the matcher about every row it holds."""

    def __init__(self, rows: list[tuple[str, Any]]) -> None:
        self.rows = list(rows)
        self.asked: list[tuple[str, Any, bool]] = []

    def purge(self, match: Callable[[str, Any], bool]) -> dict[str, Any]:
        kept: list[tuple[str, Any]] = []
        removed = 0
        for url, ts in self.rows:
            verdict = match(url, ts)
            self.asked.append((url, ts, verdict))
            if verdict:
                removed += 1
            else:
                kept.append((url, ts))
        self.rows = kept
        return {"pages": removed, "warc_records_orphaned": removed}


def test_purge_hands_the_store_a_matcher_that_agrees_with_is_excluded(
    led: ExclusionLedger,
) -> None:
    led.add("com,example)/private/", from_ts="2005", to_ts="2006")
    led.add("org,example,")
    urls = [
        "http://example.com/private/a",
        "http://example.com/privateer",
        "http://example.com/",
        "http://blog.example.org/x",
        "http://example.org/x",
        "https://web.archive.org/web/2005/http://example.com/private/b",
    ]
    times = [None, "2005-06-01T00:00:00Z", "2007-01-01T00:00:00Z", "20060101000000"]
    store = FakeStore([(url, ts) for url in urls for ts in times])
    report = led.purge(store)
    assert store.asked, "the store was never asked"
    for url, ts, verdict in store.asked:
        assert verdict is led.is_excluded(url, ts), (url, ts)
    removed = sum(1 for _, _, verdict in store.asked if verdict)
    assert report == {
        "pages": removed,
        "warc_records_orphaned": removed,
        "ledger_version": led.version(),
    }
    # private/a and the replay of private/b, 3 of 4 times each; blog.example.org, all 4.
    assert removed == 2 * 3 + 4
    assert all(not led.is_excluded(url, ts) for url, ts in store.rows)


def test_purge_removes_excluded_pages_from_the_real_store(led: ExclusionLedger, store: Any) -> None:
    kept_id, _ = store.add_page(
        Page(
            url="http://example.com/public",
            host="",
            source="wayback",
            capture_ts="2005-03-01T00:00:00Z",
        ),
        "zebra public text",
    )
    gone_id, _ = store.add_page(
        Page(
            url="http://example.com/private/a",
            host="",
            source="wayback",
            capture_ts="2005-03-01T00:00:00Z",
        ),
        "zebra private text",
    )
    later_id, _ = store.add_page(
        Page(
            url="http://example.com/private/b",
            host="",
            source="wayback",
            capture_ts="2009-03-01T00:00:00Z",
        ),
        "zebra later text",
    )
    led.add("com,example)/private/", from_ts="2005", to_ts="2006")
    report = led.purge(store)
    assert report["pages"] == 1 and report["ledger_version"] == led.version()
    assert store.get_page(gone_id) is None
    assert store.get_page(kept_id) is not None and store.get_page(later_id) is not None


def test_end_to_end_with_the_real_canonicaliser_matcher_and_store(
    tmp_path: Path, clock: FakeClock, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No stand-ins: the lazy defaults, surt.urlkey_guess, surt.surt_prefix_matches, a real Store."""
    from pastsearch import surt

    calls = {"urlkey_guess": 0, "surt_prefix_matches": 0}
    real_key, real_match = surt.urlkey_guess, surt.surt_prefix_matches

    def counted_key(url: str) -> str:
        calls["urlkey_guess"] += 1
        return real_key(url)

    def counted_match(prefix: str, urlkey: str) -> bool:
        calls["surt_prefix_matches"] += 1
        return real_match(prefix, urlkey)

    # The defaults look the surt functions up when called, so these spies see every call.
    monkeypatch.setattr(surt, "urlkey_guess", counted_key)
    monkeypatch.setattr(surt, "surt_prefix_matches", counted_match)

    def wayback(url: str, when: str) -> Page:
        return Page(url=url, host="", source="wayback", capture_ts=when)

    early, late = "2005-03-01T00:00:00Z", "2009-03-01T00:00:00Z"
    private_id, _ = store.add_page(
        wayback("http://Example.com:80/Private/a.html", early),
        "zebra private text",
        raw=b"<html>zebra private</html>",
        outlinks=["http://example.net/one", "http://example.net/two"],
    )
    neighbour_raw = b"<html>zebra privateer</html>"
    neighbour_id, _ = store.add_page(
        wayback("http://example.com/privateer", early), "zebra privateer text", raw=neighbour_raw
    )
    # The same bytes seen again under the excluded folder: a sighting of the neighbour.
    assert store.add_page(
        wayback("http://example.com/private/copy", "2005-06-01T00:00:00Z"),
        "zebra privateer text",
        raw=neighbour_raw,
    ) == (neighbour_id, False)
    later_id, _ = store.add_page(
        wayback("http://example.com/private/b", late), "zebra later text", raw=b"<html>b</html>"
    )
    blog_id, _ = store.add_page(
        wayback("http://blog.example.org/post;jsessionid=ABC123", early),
        "zebra blog text",
        raw=b"<html>zebra blog</html>",
    )

    with ExclusionLedger(tmp_path / "ledger.db", clock=clock) as real:
        # A URL is stored as its real urlkey: scheme, www., port and case do not matter.
        entry = real.add("https://www.example.com/private/", from_ts="2005", to_ts="2006")
        assert [e.prefix for e in real.entries()] == ["com,example)/private"]
        # A CDX 403 for the blog post, with the session id the canonicaliser strips.
        assert real.observe_cdx("http://blog.example.org/post", 403, []) == entry + 1
        assert real.is_excluded("com,example)/private/a.html", "2005-06-01")
        assert not real.is_excluded("com,example)/privateer", "2005-06-01")  # never a sibling
        assert not real.is_excluded("http://example.com/private/b", late)  # outside the range
        assert real.is_excluded("https://web.archive.org/web/2005id_/http://example.com/private/b")

        rows = [
            {"original": "http://example.com/private/x", "timestamp": "20050601000000"},
            {"original": "http://example.com/privateer", "timestamp": "20050601000000"},
            {"original": "http://blog.example.org/post", "timestamp": "20120101000000"},
        ]
        assert real.filter(rows) == [rows[1]]

        before = calls.copy()
        report = real.purge(store)
        assert calls["urlkey_guess"] > before["urlkey_guess"]
        assert calls["surt_prefix_matches"] > before["surt_prefix_matches"]
        assert report == {
            "pages": 2,  # the private page and the blog post
            "captures": 1,  # the sighting under the excluded folder
            "links": 2,  # the private page's outlinks
            "warc_records_orphaned": 2,
            "queue": 0,
            "cache_rows": 0,
            "ledger_version": real.version(),
        }

    assert store.get_page(private_id) is None and store.get_page(blog_id) is None
    assert store.get_page(neighbour_id) is not None and store.get_page(later_id) is not None
    assert sorted(hit.url for hit in store.search_fts("zebra")) == [
        "http://example.com/private/b",
        "http://example.com/privateer",
    ]
    assert store.find_capture("http://example.com/private/copy") is None
    assert store.links_for(private_id) == []


def test_purge_matcher_says_no_for_an_unusable_url(led: ExclusionLedger) -> None:
    led.add("com,example)/")
    store = FakeStore([("not a url", None), ("http://example.com/", None)])
    led.purge(store)
    assert [verdict for _, _, verdict in store.asked] == [False, True]


def test_purge_rejects_something_that_is_not_a_store(led: ExclusionLedger) -> None:
    with pytest.raises(ValueError, match="purge"):
        led.purge(object())

    class Odd:
        def purge(self, match: Callable[[str, Any], bool]) -> list[str]:
            return ["not a report"]

    with pytest.raises(ValueError, match="report"):
        led.purge(Odd())


def test_module_constants() -> None:
    assert REASONS == (
        "owner_request",
        "legal",
        "robots",
        "observed_403",
        "observed_vanished",
        "personal_withdrawn",
        "operator",
    )
    for name in ledger_module.__all__:
        assert hasattr(ledger_module, name), name


# ------------------------------------------------------- fixes from the M1a review


@pytest.mark.parametrize(
    ("prefix", "url"),
    [
        ("com,example,www)/private", "http://www.example.com/private"),  # Heritrix keeps www
        ("com,example,www,)/private/", "https://www.example.com/private/a"),
        ("com,example,www2)/", "http://www2.example.com/x"),
        ("com,example:80)/", "http://example.com/"),
        ("com,example)/p?b=1&a=2", "http://example.com/p?b=1&a=2"),
        ("com,example)/a//b", "http://example.com/a//b"),
        ("COM,Example)/Folder/", "http://example.com/folder/page"),
        ("com,example)", "http://example.com/any"),
        ("192.0.2.1)/x", "http://192.0.2.1/x/y"),
        ("com,example,blog,", "http://www.blog.example.com/"),
    ],
)
def test_every_accepted_prefix_matches_the_url_it_was_written_for(
    tmp_path: Path, clock: FakeClock, prefix: str, url: str
) -> None:
    with ExclusionLedger(tmp_path / "real.db", clock=clock) as real:
        real.add(prefix)
        stored = real.entries()[0].prefix
        assert real.is_excluded(url), (prefix, stored)


def test_a_surt_prefix_is_stored_in_the_canonical_form_of_the_keys(
    tmp_path: Path, clock: FakeClock
) -> None:
    with ExclusionLedger(tmp_path / "real.db", clock=clock) as real:
        for prefix in ("com,example,www)/private", "com,example:80)/private/", "com,example)/p"):
            real.add(prefix)
        assert [e.prefix for e in real.entries()] == [
            "com,example)/private",
            "com,example)/private/",  # the trailing / as written: the matcher reads both alike
            "com,example)/p",
        ]
        # A domain prefix ending in a www label would never match: every key drops it.
        with pytest.raises(ValueError, match="www"):
            real.add("com,example,www,")
        # A host written with dots is not a SURT host (an IPv4 address is).
        with pytest.raises(ValueError, match="dots"):
            real.add("example.com)/private")
        assert len(real.entries()) == 3
        real.add("192.0.2.1)/x")
        assert real.entries()[3].prefix == "192.0.2.1)/x"


def test_a_vanished_capture_excludes_only_that_url(led: ExclusionLedger) -> None:
    entry = led.observe_cdx("http://example.org/", 200, [], held=["20050101000000"])
    assert isinstance(entry, int)
    assert led.entries()[0].exact is True
    assert led.is_excluded("http://example.org/", "2012-01-01")
    assert led.is_excluded("https://www.example.org", "2012-01-01")  # the same key
    assert not led.is_excluded("http://example.org/some/other/page.html", "20120101000000")
    assert not led.is_excluded("http://example.org/?page=2")
    page = led.observe_cdx("http://example.org/foo", 200, [], held=["20050101000000"])
    assert led.is_excluded("http://example.org/foo")
    assert not led.is_excluded("http://example.org/foo/bar")
    assert not led.is_excluded("http://example.org/foo?x=1")
    assert led.observe_cdx("http://example.org/foo", 200, [], held=["2005"]) == page
    # A 403 is exact too (Fable review gates-08): a firewall or a rate limiter
    # answers 403 as well, so it never covers what lies under the URL.
    led.observe_cdx("http://example.net/blocked", 403, [])
    assert led.is_excluded("http://example.net/blocked")
    assert not led.is_excluded("http://example.net/blocked/page")
    assert [e.exact for e in led.entries()] == [True, True, True]


def test_a_vanished_entry_is_exact_with_the_real_canonicaliser(
    tmp_path: Path, clock: FakeClock
) -> None:
    with ExclusionLedger(tmp_path / "real.db", clock=clock) as real:
        real.observe_cdx("http://example.org/", 200, [], held=["20050101000000"])
        assert real.is_excluded("http://www.example.org/")
        assert not real.is_excluded("http://example.org/some/other/page.html")
        assert real.filter([{"url": "http://example.org/a"}]) == [{"url": "http://example.org/a"}]


def test_a_schema_1_ledger_is_upgraded_and_keeps_its_entries(
    tmp_path: Path, clock: FakeClock
) -> None:
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as raw:
        raw.executescript(
            "CREATE TABLE entries (id INTEGER PRIMARY KEY AUTOINCREMENT, prefix TEXT NOT NULL,"
            " from_ts TEXT, to_ts TEXT, reason TEXT NOT NULL, origin TEXT NOT NULL DEFAULT '',"
            " added_at TEXT NOT NULL);"
            "CREATE TABLE lifts (id INTEGER PRIMARY KEY AUTOINCREMENT, entry_id INTEGER NOT NULL,"
            " reason TEXT NOT NULL, added_at TEXT NOT NULL);"
            "INSERT INTO entries(prefix, reason, origin, added_at)"
            " VALUES ('org,example)/', 'observed_vanished', 'observed:cdx', '2026-01-01T00:00:00Z');"
            "PRAGMA user_version=1;"
        )
    with ExclusionLedger(path, clock=clock, key_fn=url_key, prefix_fn=boundary_match) as led:
        (old,) = led.entries()
        assert old.exact is False  # an old entry keeps the reach it had (fail closed)
        assert led.is_excluded("http://example.org/any/page")
        led.observe_cdx("http://example.net/", 200, [], held=["2005"])
        assert led.entries()[1].exact is True
    with closing(sqlite3.connect(path)) as raw:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 2


@pytest.mark.parametrize("when", ["2009", "200912", 2009, "2009-12"])
def test_a_partly_known_capture_time_inside_a_range_is_covered(
    led: ExclusionLedger, when: object
) -> None:
    led.add("com,example)/ranged", from_ts="2009-06-01", to_ts="2009-12-31")
    assert led.is_excluded("http://example.com/ranged", when)  # type: ignore[arg-type]
    assert led.filter([{"url": "http://example.com/ranged", "capture_ts": when}]) == []


def test_a_partly_known_capture_time_outside_a_range_is_not_covered(led: ExclusionLedger) -> None:
    led.add("com,example)/ranged", from_ts="2009-06-01", to_ts="2009-12-31")
    assert not led.is_excluded("http://example.com/ranged", "2008")
    assert not led.is_excluded("http://example.com/ranged", "2009-05")
    assert not led.is_excluded("http://example.com/ranged", "2010")
    assert led.is_excluded("http://example.com/ranged", "2009-06")


@pytest.mark.parametrize(
    "link",
    [
        "https://web.archive.org/web/2009/example.com/private/a",
        "https://web.archive.org/web/20090101000000/example.com/private/a",
        "http://web.archive.org/web/20090101000000id_/example.com/private/a",
        "https://web.archive.org/web/20090101000000id_/www.example.com/private/a?x=1",
    ],
)
def test_a_replay_link_without_a_scheme_is_checked_as_the_page_it_replays(
    tmp_path: Path, clock: FakeClock, link: str
) -> None:
    with ExclusionLedger(tmp_path / "real.db", clock=clock) as real:
        real.add("http://example.com/private/", reason="personal_withdrawn")
        assert real.is_excluded(link)
        assert real.filter([{"url": link}]) == []
        real.add(link.replace("/private/a", "/other/b"))
        assert real.entries()[1].prefix.startswith("com,example)/other/b")


def test_a_ledger_with_fewer_entries_than_recorded_refuses_to_open(
    tmp_path: Path, clock: FakeClock
) -> None:
    path = tmp_path / "ledger.db"
    counts: list[int] = []
    with ExclusionLedger(path, clock=clock, on_count=counts.append) as led:
        led.add("http://example.com/private/", reason="personal_withdrawn")
        led.add("http://example.com/also/", reason="legal")
        assert led.is_excluded("http://example.com/private/a")
    assert counts and counts[-1] == 2
    for file in tmp_path.glob("ledger.db*"):
        file.unlink()
    path.write_bytes(b"")  # a copy cut short, a bad restore
    with ExclusionLedger(path, clock=clock, min_entries=2) as empty:
        with pytest.raises(RuntimeError, match="fewer"):
            empty.is_excluded("http://example.com/private/a")
    with ExclusionLedger(tmp_path / "new.db", clock=clock, min_entries=0) as fresh:
        assert not fresh.is_excluded("http://example.com/private/a")  # a new install is fine
    for bad in (-1, 1.5, True, "2"):
        with pytest.raises(ValueError, match="min_entries"):
            ExclusionLedger(tmp_path / "x.db", min_entries=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="on_count"):
        ExclusionLedger(tmp_path / "x.db", on_count="yes")  # type: ignore[arg-type]


def test_the_ledger_freshness_feeds_the_coverage_record(led: ExclusionLedger) -> None:
    from pastsearch.coverage import Coverage, render_coverage

    led.add("com,example)/private", reason="personal_withdrawn", origin="operator:cli")
    led.observe_cdx("http://example.net/gone", 403, [])
    cov = Coverage()
    cov.exclusions(led.version(), led.freshness())
    record = cov.to_dict()
    assert record["exclusions"]["freshness"]["by_origin"]["operator"] == 1
    text = render_coverage(record)
    line = next(line for line in text.splitlines() if line.startswith("Exclusion ledger"))
    assert led.version() in line
    assert "operator 1" in line and "observed 1" in line and "personal_withdrawn 1" in line
    assert render_coverage(json.loads(json.dumps(record))) == text
