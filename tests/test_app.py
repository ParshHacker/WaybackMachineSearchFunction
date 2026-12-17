"""App: the container, and the M0 modules working together through it.

All HTTP goes to an httpx.MockTransport and the clocks are fake: nothing here
touches the network or really sleeps.
"""

from __future__ import annotations

import gzip
import json
import logging
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

import pastsearch.app as app_module
from pastsearch import licences
from pastsearch.app import (
    LANE_REQUESTS_KEY,
    NET_STATE_KEY,
    App,
    StoreDailyCounter,
    StoreNetState,
)
from pastsearch.config import Config, load_config
from pastsearch.extract import decode_html, extract
from pastsearch.ledger import ExclusionLedger, hmac_prefix
from pastsearch.licences import load_sources
from pastsearch.models import Page
from pastsearch.net import (
    ArchiveBusy,
    BudgetExhausted,
    CapExceeded,
    Net,
    NetError,
    Offline,
    RateLimited,
    answer_budget,
)
from pastsearch.store import Store
from pastsearch.util import sha1_b32, to_iso
from tests.helpers import FakeClock, FakeServer, Responder, fail_with

FIXTURES = Path(__file__).parent / "fixtures"
BLOG_URL = "http://slowpixels.example/2010/03/08/the-ipad-five-weeks-after/"
CAPTURE = "20100315120000"
RAW_URL = f"https://web.archive.org/web/{CAPTURE}id_/{BLOG_URL}"
REPLAY_URL = f"https://web.archive.org/web/{CAPTURE}/{BLOG_URL}"
CDX_URL = "https://web.archive.org/cdx/search/cdx?url=slowpixels.example&output=json"
REAL_CONTACT = "archive-contact@operator.test"


def make_app(
    cfg: Config, clock: FakeClock, respond: Responder | None = None
) -> tuple[App, FakeServer]:
    server = FakeServer(clock, respond)
    app = App(cfg, httpx.MockTransport(server), clock=clock, sleep=clock.sleep, wall_clock=clock)
    return app, server


# ------------------------------------------------------------------ container


def test_app_holds_one_config_store_and_net(cfg: Config, clock: FakeClock) -> None:
    app, server = make_app(cfg, clock)
    with app:
        assert app.cfg is cfg
        assert isinstance(app.store, Store) and app.store.cfg is cfg
        assert isinstance(app.net, Net) and app.net.cfg is cfg
        assert cfg.db_path.is_file()  # the store made its folders and its database
        assert cfg.warc_root.is_dir()
        assert app.net.get("http://live.example.com/", kind="live").status_code == 200
    assert server.calls == 1  # the given transport is the one the Net sends through
    assert server.requests[0].headers["User-Agent"] == cfg.user_agent


def test_app_without_a_config_loads_it_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PASTSEARCH_ARCHIVE_ROOT", str(tmp_path / "from-env"))
    monkeypatch.setenv("PASTSEARCH_CONTACT", REAL_CONTACT)
    monkeypatch.setenv("PASTSEARCH_PER_ANSWER_CAP", "4")
    with App() as app:
        assert app.cfg.archive_root == tmp_path / "from-env"
        assert app.cfg.per_answer_cap == 4
        assert app.cfg.db_path == tmp_path / "from-env" / "pastsearch" / "pastsearch.db"
        assert app.cfg.db_path.is_file()
        assert REAL_CONTACT in app.net.client.headers["User-Agent"]


def test_close_closes_lanes_newest_first_then_net_and_store(cfg: Config, clock: FakeClock) -> None:
    app, _ = make_app(cfg, clock)
    order: list[str] = []
    app.on_close(lambda: order.append("first lane"))
    app.on_close(lambda: order.append("second lane"))
    assert not app.closed
    app.close()
    assert order == ["second lane", "first lane"]
    assert app.closed
    assert app.net.client.is_closed
    with pytest.raises(sqlite3.ProgrammingError):
        app.store.get_page(1)
    app.close()  # a second close does nothing
    assert order == ["second lane", "first lane"]
    with pytest.raises(RuntimeError):
        app.on_close(lambda: None)


def test_a_failing_clean_up_does_not_stop_the_others(cfg: Config, clock: FakeClock) -> None:
    app, _ = make_app(cfg, clock)
    ran: list[str] = []

    def broken() -> None:
        ran.append("broken")
        raise OSError("disk went away")

    app.on_close(lambda: ran.append("older lane"))
    app.on_close(broken)
    with pytest.raises(OSError, match="disk went away"):
        app.close()
    assert ran == ["broken", "older lane"]
    assert app.net.client.is_closed
    with pytest.raises(sqlite3.ProgrammingError):
        app.store.get_page(1)


def test_the_store_is_closed_when_the_net_cannot_be_built(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[Store] = []

    class RecordingStore(Store):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            built.append(self)

    def no_net(*args: object, **kwargs: object) -> Net:
        raise RuntimeError("no net today")

    monkeypatch.setattr(app_module, "Store", RecordingStore)
    monkeypatch.setattr(app_module, "Net", no_net)
    with pytest.raises(RuntimeError, match="no net today"):
        App(cfg)
    assert len(built) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        built[0].get_page(1)


# ------------------------------------------- the exclusion ledger and the manifest

LEDGER_KEY = "an-operator-ledger-key-of-40-characters!"


def test_app_holds_the_exclusion_ledger_and_the_licence_manifest(
    cfg: Config, clock: FakeClock
) -> None:
    app, _ = make_app(cfg, clock)
    with app:
        led = app.exclusions
        assert isinstance(led, ExclusionLedger) and led.path == cfg.ledger_path
        assert not cfg.ledger_path.exists()  # created on first use, not by building the App
        assert not led.has_key  # PASTSEARCH_LEDGER_KEY is unset in tests
        assert app.sources == load_sources()  # sources_path None: the packaged manifest
        assert licences.lane_allowed("delicious", "shared", app.sources) == (False, "licence")
        assert licences.lane_allowed("wayback", "shared", app.sources) == (True, "")

        # The ledger and the store work together through the App, stamped by its wall clock.
        page_id, _ = app.store.add_page(
            Page(url="http://example.com/withdrawn/a", host="", capture_ts="2006-05-01"),
            "zebra withdrawn",
        )
        led.add("http://example.com/withdrawn/", reason="owner_request", origin="operator:test")
        assert cfg.ledger_path.is_file()
        assert led.entries()[0].added_at == "2026-03-01T12:00:00Z"  # helpers.T0
        assert led.purge(app.store)["pages"] == 1
        assert app.store.get_page(page_id) is None
    with pytest.raises(RuntimeError, match="closed"):
        app.exclusions.is_excluded("http://example.com/")


def test_a_ledger_file_that_lost_its_entries_refuses_to_serve(
    cfg: Config, clock: FakeClock
) -> None:
    """A deleted or emptied ledger.db must not look like a new ledger that excludes nothing."""
    app, _ = make_app(cfg, clock)
    with app:
        app.exclusions.add("http://example.com/private/", reason="personal_withdrawn")
        app.exclusions.add("http://example.com/legal/", reason="legal")
        assert app.exclusions.is_excluded("http://example.com/private/a")
        assert app.store.meta_get(app_module.LEDGER_FLOOR_KEY) == 2
    for file in cfg.ledger_path.parent.glob(cfg.ledger_path.name + "*"):
        file.unlink()
    cfg.ledger_path.write_bytes(b"")  # a copy cut short, a bad restore
    app, _ = make_app(cfg, clock)
    with app:
        with pytest.raises(RuntimeError, match="fewer entries"):
            app.exclusions.is_excluded("http://example.com/private/a")
        with pytest.raises(RuntimeError, match="fewer entries"):
            app.exclusions.filter([{"url": "http://example.com/other"}])
    cfg.ledger_path.unlink()
    app, _ = make_app(cfg, clock)  # deleted outright: the same
    with app, pytest.raises(RuntimeError, match="fewer entries"):
        app.exclusions.entries()


def test_a_new_install_starts_with_an_empty_ledger(cfg: Config, clock: FakeClock) -> None:
    app, _ = make_app(cfg, clock)
    with app:
        assert not app.exclusions.is_excluded("http://example.com/")
        assert app.store.meta_get(app_module.LEDGER_FLOOR_KEY, 0) == 0


def test_the_manifest_is_read_only(cfg: Config, clock: FakeClock) -> None:
    app, _ = make_app(cfg, clock)
    with app:
        with pytest.raises(TypeError):
            app.sources["wayback"] = {}  # type: ignore[index]
        with pytest.raises(TypeError):
            app.sources["delicious"]["serve_shared"] = True  # type: ignore[index]
        assert licences.serve_shared_allowed("delicious", app.sources) is False


def test_the_ledger_key_comes_only_from_the_environment(
    cfg: Config, clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PASTSEARCH_LEDGER_KEY", LEDGER_KEY)
    app, _ = make_app(cfg, clock)
    with app:
        assert app.exclusions.has_key
        app.exclusions.add("com,example)/private/")
        feed = tmp_path / "feed.jsonl"
        assert app.exclusions.export_hmac(feed) == 1
        line = json.loads(feed.read_text(encoding="utf-8"))
        assert line["prefix_hmac"] == hmac_prefix(LEDGER_KEY, "com,example)/private/")
        for text in (repr(app.exclusions), repr(vars(app.exclusions)), feed.read_text("utf-8")):
            assert LEDGER_KEY not in text
    assert LEDGER_KEY.encode("utf-8") not in cfg.ledger_path.read_bytes()


def test_a_short_ledger_key_stops_the_start_and_closes_the_store(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[Store] = []

    class RecordingStore(Store):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            built.append(self)

    def no_net(*args: object, **kwargs: object) -> Net:
        raise AssertionError("the Net must not be built after a bad ledger key")

    short = "too-short-key"
    monkeypatch.setenv("PASTSEARCH_LEDGER_KEY", short)
    monkeypatch.setattr(app_module, "Store", RecordingStore)
    monkeypatch.setattr(app_module, "Net", no_net)
    with pytest.raises(ValueError, match="too short") as refused:
        App(cfg)
    assert short not in str(refused.value)
    assert len(built) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        built[0].get_page(1)


def test_the_manifest_comes_from_cfg_sources_path(
    cfg: Config, clock: FakeClock, tmp_path: Path
) -> None:
    manifest = {
        "schema_version": 1,
        "about": "A manifest the operator wrote.",
        "sources": {
            "wayback": {
                "name": "Wayback Machine",
                "licence": "custom",
                "licence_url": None,
                "redistributable": "no",
                "commercial_ok": "unknown",
                "serve_shared": False,
                "terms_checked_on": None,
                "notes": "",
            }
        },
    }
    path = tmp_path / "my-sources.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    app, _ = make_app(replace(cfg, sources_path=path), clock)
    with app:
        assert list(app.sources) == ["wayback"]
        assert licences.lane_allowed("wayback", "shared", app.sources) == (False, "licence")


def test_a_bad_manifest_stops_the_start_before_anything_is_opened(
    cfg: Config, clock: FakeClock, tmp_path: Path
) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text('{"schema_version": 1, "sources": {"wayback": {"name": "x"}}}', "utf-8")
    with pytest.raises(ValueError, match="missing field"):
        make_app(replace(cfg, sources_path=broken), clock)
    with pytest.raises(FileNotFoundError):
        make_app(replace(cfg, sources_path=tmp_path / "absent.json"), clock)
    assert not cfg.db_path.exists() and not cfg.data_root.exists()


def test_close_closes_the_net_then_the_ledger_then_the_store(cfg: Config, clock: FakeClock) -> None:
    app, _ = make_app(cfg, clock)
    order: list[str] = []
    for name, part in (("net", app.net), ("ledger", app.exclusions), ("store", app.store)):
        real_close = part.close

        def close(name: str = name, real_close: Callable[[], None] = real_close) -> None:
            order.append(name)
            real_close()

        part.close = close  # type: ignore[method-assign]
    app.on_close(lambda: order.append("lane"))
    app.close()
    assert order == ["lane", "net", "ledger", "store"]


def test_a_failing_ledger_close_still_closes_the_store(cfg: Config, clock: FakeClock) -> None:
    app, _ = make_app(cfg, clock)
    real_close = app.exclusions.close

    def broken() -> None:
        real_close()
        raise OSError("ledger disk went away")

    app.exclusions.close = broken  # type: ignore[method-assign]
    with pytest.raises(OSError, match="ledger disk went away"):
        app.close()
    with pytest.raises(sqlite3.ProgrammingError):
        app.store.get_page(1)


def test_the_ledger_and_the_store_are_closed_when_the_net_cannot_be_built(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledgers: list[ExclusionLedger] = []

    class RecordingLedger(ExclusionLedger):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            ledgers.append(self)

    def no_net(*args: object, **kwargs: object) -> Net:
        raise RuntimeError("no net today")

    monkeypatch.setattr(app_module, "ExclusionLedger", RecordingLedger)
    monkeypatch.setattr(app_module, "Net", no_net)
    with pytest.raises(RuntimeError, match="no net today"):
        App(cfg)
    assert len(ledgers) == 1
    with pytest.raises(RuntimeError, match="closed"):
        ledgers[0].version()


def test_a_placeholder_contact_is_warned_about(
    cfg: Config, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="pastsearch"):
        app, _ = make_app(cfg, clock)
        app.close()
    assert cfg.contact_is_placeholder
    assert any("contact" in record.getMessage() for record in caplog.records)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="pastsearch"):
        app, _ = make_app(replace(cfg, contact=REAL_CONTACT), clock)
        app.close()
    assert caplog.records == []


# ------------------------------------------------- the M0 modules, together


def test_a_wayback_capture_flows_through_net_extract_and_store(
    cfg: Config, clock: FakeClock
) -> None:
    raw = (FIXTURES / "blog_2010_blogroll.html").read_bytes()

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == RAW_URL
        return httpx.Response(
            200,
            content=raw,
            headers={"Content-Type": "text/html; charset=UTF-8", "X-Archive-Src": "fixture"},
        )

    question = "what did people think of the iPad in early 2010?"
    app, server = make_app(cfg, clock, respond)
    with app:
        with answer_budget(app.cfg.per_answer_cap) as budget:
            response = app.net.get(RAW_URL, kind="wayback_page")
        assert budget.used == 1

        capture_ts = to_iso(CAPTURE)
        assert capture_ts == "2010-03-15T12:00:00Z"
        page_text = decode_html(response.content, response.headers.get("content-type"))
        found = extract(page_text, BLOG_URL, capture_ts)
        assert found.dateline == "2010-03-08"
        assert found.blogroll  # the sidebar links the snowball will follow

        page = Page(
            url=BLOG_URL,
            host="",
            title=found.title,
            source="wayback",
            capture_ts=capture_ts,
            dateline=found.dateline,
            replay_url=REPLAY_URL,
        )
        page_id, created = app.store.add_page(
            page,
            found.text,
            raw=response.content,
            http_status=response.status_code,
            http_headers=list(response.headers.items()),
            outlinks=found.outlinks,
            blogroll=found.blogroll,
            question=question,
        )
        assert created

        # Full-text search finds it inside the window, by its dateline, with provenance.
        hits = app.store.search_fts("ipad screen", date_from="2010-01-01", date_to="2010-12-31")
        assert [hit.url for hit in hits] == [BLOG_URL]
        hit = hits[0]
        assert hit.source == "wayback" and hit.host == "slowpixels.example"
        assert hit.dateline == "2010-03-08" and hit.date_basis == "dateline"
        assert hit.capture_ts == "2010-03-15T12:00:00Z"
        assert hit.replay_url == REPLAY_URL and hit.digest == sha1_b32(raw)
        assert hit.snippet and hit.relevance is not None and hit.relevance > 0
        assert app.store.search_fts("ipad", date_from="2011-01-01", date_to="2011-12-31") == []

        # From the Page back to its text and its WARC record.
        where = app.store.locate(hit.digest)
        assert where is not None and where["id"] == page_id
        assert app.store.get_text(page_id) == found.text
        assert where["warc_path"] == "wayback/2026/03/01.warc.gz"  # the day of writing
        record = app.store.read_warc_record(where["warc_path"], where["warc_offset"])
        assert record["body"] == raw
        assert record["warc_headers"]["WARC-Target-URI"] == BLOG_URL
        assert record["warc_headers"]["WARC-Date"] == "2010-03-15T12:00:00Z"
        # Patron privacy (DESIGN invariant 9): the question never reaches a WARC file.
        assert "X-Pastsearch-Question" not in record["warc_headers"]
        assert question.encode("utf-8") not in gzip.decompress(
            (cfg.warc_root / where["warc_path"]).read_bytes()
        )
        # It is kept in asks, for the retention only, and the page row points at it.
        asks = app.store.asks.recent()
        assert [ask["question"] for ask in asks] == [question]
        with closing(sqlite3.connect(cfg.db_path)) as conn:
            row = conn.execute(
                "SELECT ask_id, question FROM pages WHERE id = ?", (page_id,)
            ).fetchone()
        assert row == (asks[0]["id"], None)
        stored_headers = {name.lower() for name, _ in record["http_headers"]}
        assert "content-type" in stored_headers and "x-archive-src" in stored_headers
        assert "content-length" not in stored_headers
        assert app.store.links_for(page_id, "blogroll") == found.blogroll
        assert app.store.links_for(page_id, "outlink") == found.outlinks

        # The same capture again: the digest is known, nothing more is written.
        day_file = cfg.warc_root / where["warc_path"]
        size = day_file.stat().st_size
        assert app.store.has_digest(sha1_b32(raw))
        assert app.store.add_page(page, found.text, raw=raw) == (page_id, False)
        assert day_file.stat().st_size == size

    assert server.calls == 1 and app.net.wayback_requests == 1


def test_one_answer_never_sends_more_than_the_cap_of_wayback_requests(
    cfg: Config, clock: FakeClock
) -> None:
    app, server = make_app(cfg, clock)
    with app:
        with answer_budget(app.cfg.per_answer_cap):
            for _ in range(4):
                app.net.get(CDX_URL, kind="cdx")
            with answer_budget():  # a nested call (fetch inside search_past) joins the budget
                app.net.get(RAW_URL, kind="wayback_page")
                app.net.get(RAW_URL, kind="wayback_page")
                with pytest.raises(CapExceeded):
                    app.net.get(RAW_URL, kind="wayback_page")
            app.net.get("http://live.example.com/", kind="live")  # the open web is not capped
    wayback = [host for host in server.hosts() if host == "web.archive.org"]
    assert len(wayback) == 6 == cfg.per_answer_cap
    assert server.calls == 7


def test_offline_the_store_still_answers(cfg: Config, clock: FakeClock) -> None:
    app, server = make_app(cfg, clock, fail_with(httpx.ConnectError))
    with app:
        page = Page(url="http://oldblog.example/post", host="", capture_ts="2009-02-01")
        app.store.add_page(page, "notes on the netbook keyboard")
        for _ in range(cfg.offline_after_failures):
            with pytest.raises(NetError, match="failed"):
                app.net.get(CDX_URL, kind="cdx", uncapped=True)
        assert app.net.uplink.offline
        sent = server.calls
        with pytest.raises(Offline):
            app.net.get(CDX_URL, kind="cdx", uncapped=True)
        assert server.calls == sent  # refused at once, nothing sent
        hits = app.store.search_fts("netbook keyboard")
        assert [hit.url for hit in hits] == ["http://oldblog.example/post"]


def test_only_one_app_at_a_time_sends_to_the_archive(cfg: Config, clock: FakeClock) -> None:
    """A second process (here a second App on the same data root) gets ArchiveBusy, unsent."""
    server_app, server_one = make_app(cfg, clock)
    cli_app, server_two = make_app(cfg, clock)
    try:
        with answer_budget(6):
            assert server_app.net.get(CDX_URL, kind="cdx").status_code == 200
            assert server_app.net.archive_lock is not None and server_app.net.archive_lock.held
            with pytest.raises(ArchiveBusy):
                cli_app.net.get(CDX_URL, kind="cdx")
            with pytest.raises(ArchiveBusy):
                cli_app.net.get(RAW_URL, kind="live")  # the Archive, whatever the kind
            # Everything else still works from the second process.
            assert cli_app.net.get("http://live.example.com/", kind="live").status_code == 200
        assert server_two.hosts() == ["live.example.com"]
        assert cli_app.net.wayback_requests == 0
    finally:
        server_app.close()  # the lock goes with the process (here: its Net)
    try:
        with answer_budget(6):
            assert cli_app.net.get(CDX_URL, kind="cdx").status_code == 200
        assert server_one.calls == 1 and server_two.calls == 2
    finally:
        cli_app.close()


# ------------------------------------------- Build 2: clocks, daily counts, holds

ARQUIVO_URL = "https://arquivo.pt/textsearch?q=netbook"
DAY = 86400.0


def test_app_keeps_both_clocks(cfg: Config, clock: FakeClock) -> None:
    def wall() -> float:
        return clock() + 7.0

    with App(cfg, httpx.MockTransport(FakeServer(clock)), clock=clock, wall_clock=wall) as app:
        assert app.clock is clock
        assert app.wall_clock is wall


def test_the_daily_wayback_count_is_the_stores_budget(cfg: Config, clock: FakeClock) -> None:
    app, _ = make_app(replace(cfg, daily_wayback_requests=3), clock)
    with app:
        counter = StoreDailyCounter(app.store, app.cfg, clock)
        assert counter.remaining("wayback") == 3
        counter.spend("wayback", 2)
        assert counter.remaining("wayback") == 1
        assert app.store.budget_remaining()["wayback_requests"] == 1
        counter.spend("wayback")
        counter.spend("wayback", 4)
        assert counter.remaining("wayback") == 0  # never below 0
        clock.advance(DAY)
        assert counter.remaining("wayback") == 3


def test_a_lane_count_is_kept_per_utc_day(cfg: Config, clock: FakeClock) -> None:
    app, _ = make_app(replace(cfg, daily_lane_requests={"hn": 3}), clock)
    with app:
        counter = StoreDailyCounter(app.store, app.cfg, clock)
        counter.spend("hn", 2)
        assert counter.remaining("hn") == 1
        assert app.store.meta_get(LANE_REQUESTS_KEY.format(name="hn", day="2026-03-01")) == 2
        assert LANE_REQUESTS_KEY == "lane_requests:{name}:{day}"
        assert counter.remaining("arquivo") == 500 and counter.remaining("ia_items") == 100
        counter.spend("hn", 5)
        assert counter.remaining("hn") == 0  # never below 0
        assert app.store.budget_remaining()["wayback_requests"] == cfg.daily_wayback_requests
        clock.advance(DAY / 2 - 1)  # 23:59:59 UTC, the same day
        assert counter.remaining("hn") == 0
        clock.advance(1)  # 00:00 UTC: a new day
        assert counter.remaining("hn") == 3
        counter.spend("hn", 0)
        assert app.store.meta_get("lane_requests:hn:2026-03-02") == 0


@pytest.mark.parametrize("name", ["delicious", "", "WAYBACK", None, "lane_requests"])
def test_the_daily_counter_refuses_an_unknown_name(
    cfg: Config, clock: FakeClock, name: object
) -> None:
    app, _ = make_app(cfg, clock)
    with app:
        counter = StoreDailyCounter(app.store, app.cfg, clock)
        with pytest.raises(ValueError):
            counter.remaining(name)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            counter.spend(name)  # type: ignore[arg-type]


@pytest.mark.parametrize("n", [-1, True, 1.5, "1", None])
def test_the_daily_counter_refuses_a_bad_amount(cfg: Config, clock: FakeClock, n: object) -> None:
    app, _ = make_app(cfg, clock)
    with app:
        counter = StoreDailyCounter(app.store, app.cfg, clock)
        for name in ("hn", "wayback"):
            with pytest.raises(ValueError):
                counter.spend(name, n)  # type: ignore[arg-type]
        assert counter.remaining("hn") == 500
        assert counter.remaining("wayback") == cfg.daily_wayback_requests


def test_an_unreadable_lane_count_reads_as_nothing_spent(
    cfg: Config, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    app, _ = make_app(cfg, clock)
    with app:
        app.store.meta_set("lane_requests:arquivo:2026-03-01", "lots")
        counter = StoreDailyCounter(app.store, app.cfg, clock)
        with caplog.at_level(logging.WARNING, logger="pastsearch"):
            assert counter.remaining("arquivo") == 500
        assert "unreadable" in caplog.text


class _WatchedStore:
    """A store whose meta reads and writes note whether the counter's lock was held."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self.lock: Any = None
        self.unlocked: list[str] = []

    def meta_get(self, key: str, default: object = None) -> object:
        if not self.lock.locked():
            self.unlocked.append(f"get {key}")
        return self.store.meta_get(key, default)

    def meta_set(self, key: str, value: object) -> None:
        if not self.lock.locked():
            self.unlocked.append(f"set {key}")
        self.store.meta_set(key, value)


def test_a_lane_count_is_read_added_and_written_under_one_lock(
    cfg: Config, clock: FakeClock
) -> None:
    app, _ = make_app(cfg, clock)
    with app:
        watched = _WatchedStore(app.store)
        counter = StoreDailyCounter(watched, app.cfg, clock)  # type: ignore[arg-type]
        watched.lock = counter._lock  # noqa: SLF001 - the lock the contract asks for
        with ThreadPoolExecutor(max_workers=8) as pool:
            for _ in range(40):
                pool.submit(counter.spend, "commoncrawl")
        assert counter.remaining("commoncrawl") == 460
        assert watched.unlocked == []


def test_the_net_state_is_kept_in_the_store(cfg: Config, clock: FakeClock) -> None:
    app, _ = make_app(cfg, clock)
    with app:
        state = StoreNetState(app.store)
        assert state.load() == {}
        saved = {"holds": {"arquivo.pt": 1772369000.0}}
        state.save(saved)
        assert state.load() == saved
        assert app.store.meta_get(NET_STATE_KEY) == saved and NET_STATE_KEY == "net_state"
        app.store.meta_set(NET_STATE_KEY, ["not", "a", "mapping"])
        assert state.load() == {}


def test_holds_outlive_a_restart(cfg: Config, clock: FakeClock) -> None:
    first, _ = make_app(cfg, clock)
    with first:
        first.net.hold("web.archive.org", 3600)
        first.net.hold(ARQUIVO_URL, 60)
    clock.advance(600.0)
    second, server = make_app(cfg, clock)
    with second:
        assert second.net.held_for("https://web.archive.org/x") == 3000.0
        assert second.net.holds() == {"archive.org": 3000.0}  # the expired one is gone
        with answer_budget(6), pytest.raises(RateLimited):
            second.net.get(CDX_URL, kind="cdx")
        assert second.net.get(ARQUIVO_URL, kind="other").status_code == 200
    assert server.hosts() == ["arquivo.pt"]


def test_an_archive_429_count_outlives_a_restart(cfg: Config, clock: FakeClock) -> None:
    first, _ = make_app(cfg, clock, lambda request: httpx.Response(429))
    with first, answer_budget(6), pytest.raises(RateLimited) as one:
        first.net.get(CDX_URL, kind="cdx")
    assert one.value.retry_after == 900.0
    clock.advance(900.0)
    second, _ = make_app(cfg, clock, lambda request: httpx.Response(429))
    with second, answer_budget(6), pytest.raises(RateLimited) as two:
        second.net.get(CDX_URL, kind="cdx")
    assert two.value.retry_after == 1800.0  # the second of the day, not a fresh first


def test_a_zero_daily_cap_in_yaml_refuses_that_lane(tmp_path: Path, clock: FakeClock) -> None:
    path = tmp_path / "pastsearch.yaml"
    path.write_text(
        f"archive_root: {(tmp_path / 'archive').as_posix()}\n"
        f"models_root: {(tmp_path / 'models').as_posix()}\n"
        "daily_lane_requests:\n  arquivo: 0\n",
        encoding="utf-8",
    )
    app, server = make_app(load_config(path, env={}), clock)
    with app:
        with pytest.raises(BudgetExhausted) as info:
            app.net.get(ARQUIVO_URL, kind="other")
        assert info.value.name == "arquivo" and info.value.retry_after_s == DAY / 2
        hn = app.net.get("https://hn.algolia.com/api/v1/search?query=x", kind="other")
        assert hn.status_code == 200
        assert app.net.status()["daily"]["arquivo"] == 0
        assert app.net.status()["daily"]["hn"] == 499
    assert server.hosts() == ["hn.algolia.com"]


def test_the_apps_net_spends_the_stores_daily_wayback_budget(cfg: Config, clock: FakeClock) -> None:
    app, server = make_app(replace(cfg, daily_wayback_requests=2), clock)
    with app:
        with answer_budget(6):
            app.net.get(CDX_URL, kind="cdx")
            app.net.get(RAW_URL, kind="wayback_page")
            assert app.store.budget_remaining()["wayback_requests"] == 0
            with pytest.raises(BudgetExhausted) as info:
                app.net.get(CDX_URL, kind="cdx")
        assert info.value.name == "wayback"
        with pytest.raises(BudgetExhausted):
            app.net.get(CDX_URL, kind="cdx", uncapped=True)  # no flag lifts the daily limit
        app.net.get(ARQUIVO_URL, kind="other")
        assert app.store.meta_get("lane_requests:arquivo:2026-03-01") == 1
        clock.advance(DAY)
        with answer_budget(6):
            app.net.get(CDX_URL, kind="cdx")  # a new UTC day
    assert server.calls == 4
