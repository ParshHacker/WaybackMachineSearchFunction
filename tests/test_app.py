"""App: the container, and the M0 modules working together through it.

All HTTP goes to an httpx.MockTransport and the clocks are fake: nothing here
touches the network or really sleeps.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

import pastsearch.app as app_module
from pastsearch.app import App
from pastsearch.config import Config
from pastsearch.extract import decode_html, extract
from pastsearch.models import Page
from pastsearch.net import ArchiveBusy, CapExceeded, Net, NetError, Offline, answer_budget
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
        assert record["warc_headers"]["X-Pastsearch-Question"] == question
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
