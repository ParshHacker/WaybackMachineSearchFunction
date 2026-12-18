"""Tests for pastsearch.fetch: the fetch chain and the dead-page check.

Everything is offline. One ``Web`` object answers through an
httpx.MockTransport for the live site (www.example.com), the Wayback Machine
(archive.org, web.archive.org) and Common Crawl (index. and
data.commoncrawl.org). The Wayback client is ``FakeWayback``, a stand-in with
the exact signatures of contract 7.2 for ``availability`` and ``memento``; it
sends through ``app.net``, so the Archive request counts are real. It keeps
no ledger and no cache, so the exclusion checks tested here are fetch's own.
"""

from __future__ import annotations

import gzip
import json
import re
import sqlite3
from dataclasses import dataclass, replace
from importlib import resources
from pathlib import Path
from typing import Any

import httpx
import pytest

from pastsearch.app import App
from pastsearch.config import Config
from pastsearch.coverage import Coverage
from pastsearch.fetch import (
    FETCH_STEPS,
    NOTE_HOST_CAP,
    NOTE_SHARED_TEXT,
    FetchResult,
    fetch,
    live_check,
)
from pastsearch.models import Page
from pastsearch.net import (
    BudgetExhausted,
    CapExceeded,
    Excluded,
    NetError,
    NotArchived,
    Offline,
    ensure_budget,
)
from pastsearch.util import parse_date, sha1_b32, to_iso, to_ts14
from tests.helpers import FakeClock, FakeServer, Responder

FIXTURES = Path(__file__).parent / "fixtures"
ZEBRA = (FIXTURES / "fetch_zebra_2005.html").read_bytes()
PARKED = (FIXTURES / "parked.html").read_bytes()
WARC = (FIXTURES / "cc_sample.warc.gz").read_bytes()
WARC_LINE = (FIXTURES / "cc_index_warc.jsonl").read_text(encoding="utf-8").strip()
COLLINFO = (FIXTURES / "cc_collinfo.json").read_bytes()

PAGE = "https://www.example.com/zebra-2005.html"
LANTERNS = "http://lanterns.example.org/2005/03/kite-day.html"  # the Common Crawl fixture's page
CAPTURE = "20050601000000"
CAPTURE_ISO = "2005-06-01T00:00:00Z"
NOW_ISO = "2026-03-01T12:00:00Z"  # helpers.T0
AVAILABILITY_URL = "https://archive.org/wayback/available"
CC_INDEX = "index.commoncrawl.org"
CC_DATA = "data.commoncrawl.org"
TERMS_NOTE = "Common Crawl: terms of use not yet read by a person"
_RAW_PATH_RE = re.compile(r"^/web/(\d{14})id_/(.+)$")
LONG_TEXT = " ".join(["The zebra crossing outside the bakery was painted in May."] * 12)


# ------------------------------------------------------------------ the mock web


class Web:
    """The mock web of one test; tests change its attributes to shape the answers."""

    def __init__(self) -> None:
        self.live_status = 404
        self.live_type = "text/html"
        self.live_body = b"<html><body><p>Not here any more.</p></body></html>"
        self.live_location: str | None = None  # a redirect from the live site
        self.closest: str | None = CAPTURE  # what the availability API answers
        self.mementos: dict[str, tuple[int, str, bytes]] = {
            CAPTURE: (200, "text/html; charset=utf-8", ZEBRA)
        }
        self.redirects: dict[str, str] = {}  # replay timestamp -> the one it redirects to
        self.cc_index: bytes | None = None  # None: the index answers 404 (no captures)
        self.cc_data = WARC

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        if host == "archive.org" and path == "/wayback/available":
            return self._availability(request)
        if host == "web.archive.org":
            return self._replay(path)
        if host == CC_INDEX:
            if path == "/collinfo.json":
                return httpx.Response(200, content=COLLINFO)
            if self.cc_index is None:
                return httpx.Response(404, content=b'{"message": "No Captures found"}')
            return httpx.Response(200, content=self.cc_index)
        if host == CC_DATA:
            found = re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers.get("Range", ""))
            assert found, "a Common Crawl data request must carry a Range"
            return httpx.Response(206, content=self.cc_data[int(found[1]) : int(found[2]) + 1])
        # Anything else is the live web.
        if self.live_location is not None:
            return httpx.Response(302, headers={"Location": self.live_location})
        return httpx.Response(
            self.live_status, headers={"Content-Type": self.live_type}, content=self.live_body
        )

    def _availability(self, request: httpx.Request) -> httpx.Response:
        url = request.url.params.get("url", "")
        if self.closest is None:
            return httpx.Response(200, json={"url": url, "archived_snapshots": {}})
        closest = {
            "status": "200",
            "available": True,
            "url": f"http://web.archive.org/web/{self.closest}/{url}",
            "timestamp": self.closest,
        }
        return httpx.Response(200, json={"url": url, "archived_snapshots": {"closest": closest}})

    def _replay(self, path: str) -> httpx.Response:
        raw = _RAW_PATH_RE.match(path)
        if raw is None:  # a plain (rewritten) replay, as a live redirect reaches it
            return httpx.Response(200, headers={"Content-Type": "text/html"}, content=ZEBRA)
        stamp, target = raw[1], raw[2]
        if stamp in self.redirects:
            location = f"https://web.archive.org/web/{self.redirects[stamp]}id_/{target}"
            return httpx.Response(302, headers={"Location": location})
        if stamp in self.mementos:
            status, content_type, body = self.mementos[stamp]
            return httpx.Response(status, headers={"Content-Type": content_type}, content=body)
        return httpx.Response(404, content=b"not archived")


# --------------------------------------------------- the Wayback stand-in (7.2)


@dataclass(frozen=True)
class FakeCdxRow:
    urlkey: str
    timestamp: str
    original: str
    mimetype: str | None
    statuscode: str | None
    digest: str | None
    length: int | None

    @property
    def capture_ts(self) -> str | None:
        return to_iso(self.timestamp)


@dataclass(frozen=True)
class FakeMemento:
    url: str
    timestamp: str
    status: int
    headers: list[tuple[str, str]]
    body: bytes
    replay_url: str
    raw_url: str


class FakeWayback:
    """``Wayback.availability`` and ``Wayback.memento`` with contract 7.2's exact signatures.

    Requests go through ``net`` (so budgets, daily limits and holds are
    real); there is no cache and no exclusion ledger. An unknown keyword
    raises ``TypeError``, so a signature drift fails the tests.
    """

    def __init__(self, net: Any) -> None:
        self.net = net
        self.calls: list[tuple[str, str, object, bool]] = []

    def availability(
        self, url: str, when: object = None, *, worker: bool = False
    ) -> FakeCdxRow | None:
        self.calls.append(("availability", url, when, worker))
        params = [("url", url)]
        if when is not None:
            params.append(("timestamp", to_ts14(parse_date(when))))  # type: ignore[arg-type]
        response = self.net.get(AVAILABILITY_URL, params=params, kind="cdx", worker=worker)
        if response.status_code != 200:
            raise NetError(f"availability answered HTTP {response.status_code}")
        closest = response.json().get("archived_snapshots", {}).get("closest")
        if not closest or closest.get("available") is not True:
            return None
        return FakeCdxRow("", closest["timestamp"], url, None, closest.get("status"), None, None)

    def memento(
        self, url: str, timestamp: object, *, digest: str | None = None, worker: bool = False
    ) -> FakeMemento:
        self.calls.append(("memento", url, timestamp, worker))
        stamp = to_ts14(parse_date(timestamp))  # type: ignore[arg-type]
        raw = f"https://web.archive.org/web/{stamp}id_/{url}"
        response = self.net.get(raw, kind="wayback_page", worker=worker)
        served = re.search(r"/web/(\d{14})id_/", str(response.url))
        served_ts = served[1] if served else str(stamp)
        if response.status_code == 404:
            raise NotArchived()
        if response.status_code == 403:
            raise Excluded()
        if response.status_code != 200:
            raise NetError(f"a Wayback replay answered HTTP {response.status_code}")
        return FakeMemento(
            url=url,
            timestamp=served_ts,
            status=200,
            headers=list(response.headers.multi_items()),
            body=response.content,
            replay_url=f"https://web.archive.org/web/{served_ts}/{url}",
            raw_url=f"https://web.archive.org/web/{served_ts}id_/{url}",
        )


# ------------------------------------------------------------------- builders


def make_app(
    cfg: Config, clock: FakeClock, respond: Responder | None = None
) -> tuple[App, FakeServer]:
    server = FakeServer(clock, respond)
    app = App(cfg, httpx.MockTransport(server), clock=clock, sleep=clock.sleep, wall_clock=clock)
    return app, server


def open_app(
    cfg: Config, clock: FakeClock, web: Web, *, cc: bool = False, **overrides: Any
) -> tuple[App, FakeServer]:
    """An App on the mock web with a FakeWayback; Common Crawl off unless ``cc``."""
    app, server = make_app(replace(cfg, enable_commoncrawl=cc, **overrides), clock, web)
    app.wayback = FakeWayback(app.net)  # type: ignore[attr-defined]
    return app, server


def archive_requests(server: FakeServer) -> int:
    return sum(1 for h in server.hosts() if h == "archive.org" or h.endswith(".archive.org"))


def hold_page(
    app: App, url: str = PAGE, capture_ts: str = CAPTURE_ISO, source: str = "wayback"
) -> int:
    """Store a capture of ``url`` with its bytes, as an earlier fetch would have."""
    page = Page(url=url, host="", title="Zebra crossings", source=source, capture_ts=capture_ts)
    page_id, _ = app.store.add_page(
        page, LONG_TEXT, raw=ZEBRA, http_headers=[("Content-Type", "text/html")]
    )
    return page_id


def manifest_with(tmp_path: Path, **serve_shared: bool) -> Path:
    """The packaged licence manifest with some sources' ``serve_shared`` changed."""
    text = resources.files("pastsearch.data").joinpath("sources.json").read_text("utf-8")
    data = json.loads(text)
    for source_id, allowed in serve_shared.items():
        data["sources"][source_id]["serve_shared"] = allowed
    path = tmp_path / "sources_test.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture
def web() -> Web:
    return Web()


# ------------------------------------------------------------------ chain order


def test_local_mode_without_when_tries_live_first(cfg: Config, clock: FakeClock, web: Web) -> None:
    web.live_status, web.live_body = 200, ZEBRA
    app, server = open_app(cfg, clock, web)
    with app:
        result = fetch(app, PAGE, mode="local")
        assert result.fetched_via == "live"
        assert server.hosts() == ["www.example.com"]
        assert result.page.source == "live"
        assert result.page.capture_ts == NOW_ISO
        assert result.page_id is not None
        assert app.store.page_info(result.page_id)["source"] == "live"  # type: ignore[index]
        assert "zebra crossings" in result.text.lower()
        assert result.label == "U"


def test_a_past_when_skips_live(cfg: Config, clock: FakeClock, web: Web) -> None:
    web.live_status, web.live_body = 200, ZEBRA
    app, server = open_app(cfg, clock, web)
    with app:
        result = fetch(app, PAGE, "2026-02-28", mode="local")  # yesterday is the past
    assert result.fetched_via == "wayback"
    assert "www.example.com" not in server.hosts()
    assert server.hosts()[0] == "archive.org"


def test_a_when_of_today_still_tries_live(cfg: Config, clock: FakeClock, web: Web) -> None:
    web.live_status, web.live_body = 200, ZEBRA
    app, server = open_app(cfg, clock, web)
    with app:
        assert fetch(app, PAGE, "2026-03-01", mode="local").fetched_via == "live"
        assert fetch(app, PAGE, "2027", mode="local").fetched_via == "live"
    assert server.hosts() == ["www.example.com", "www.example.com"]


def test_shared_mode_never_asks_the_live_web(cfg: Config, clock: FakeClock, web: Web) -> None:
    web.live_status, web.live_body = 200, ZEBRA
    app, server = open_app(cfg, clock, web, cc=True)
    with app:
        assert fetch(app, PAGE).fetched_via == "wayback"
        web.closest = None
        with pytest.raises(NotArchived):
            fetch(app, "https://www.example.com/other.html")
    assert server.calls > 0
    assert "www.example.com" not in server.hosts()
    assert set(server.hosts()) <= {"archive.org", "web.archive.org", CC_INDEX, CC_DATA}


def test_a_live_404_falls_to_wayback(cfg: Config, clock: FakeClock, web: Web) -> None:
    app, server = open_app(cfg, clock, web)
    with app:
        result = fetch(app, PAGE, mode="local")
    assert result.fetched_via == "wayback"
    assert result.notes == ["live: HTTP 404"]
    assert server.hosts() == ["www.example.com", "archive.org", "web.archive.org"]


def test_a_live_page_that_is_not_html_falls_to_wayback(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    web.live_status, web.live_type, web.live_body = 200, "application/pdf", b"%PDF-1.4"
    app, _ = open_app(cfg, clock, web)
    with app:
        result = fetch(app, PAGE, mode="local")
    assert result.fetched_via == "wayback"
    assert result.notes == ["live: not HTML"]


def test_a_live_redirect_into_the_archive_is_not_a_live_page(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    web.live_location = f"https://web.archive.org/web/{CAPTURE}/{PAGE}"
    app, server = open_app(cfg, clock, web)
    with app:
        result = fetch(app, PAGE, mode="local")
        assert result.fetched_via == "wayback"
        assert result.page.source == "wayback"
        assert "live: redirected into an archive" in result.notes
        stored = app.store.find_capture_id(PAGE)
        assert stored is not None and stored[1].source == "wayback"
    assert archive_requests(server) == 3  # the redirect hop, availability, the memento


def test_wayback_no_capture_falls_to_commoncrawl(cfg: Config, clock: FakeClock, web: Web) -> None:
    web.closest, web.cc_index = None, WARC_LINE.encode()
    app, server = open_app(cfg, clock, web, cc=True)
    with app:
        result = fetch(app, LANTERNS, "2013-11-20", mode="local")
        assert result.fetched_via == "commoncrawl"
        assert result.notes[0] == "wayback: no capture"
        assert TERMS_NOTE in result.notes
        assert result.page.source == "commoncrawl"
        assert result.page.capture_ts == "2013-11-20T10:11:12Z"
        assert result.page.replay_url is None
        info = app.store.page_info(result.page_id)  # type: ignore[arg-type]
        assert info is not None and info["source"] == "commoncrawl" and info["has_record"]
        where = app.store.locate(info["digest"])
        assert where is not None and where["id"] == result.page_id
        body = app.store.read_warc_record(where["warc_path"], where["warc_offset"])["body"]
        assert b"kite" in body.lower()
        assert result.page.digest == info["digest"] == sha1_b32(body)
    data = [r for r in server.requests if r.url.host == CC_DATA]
    assert len(data) == 1 and data[0].headers["Range"] == "bytes=283-1380"


def test_a_common_crawl_row_or_record_of_another_page_is_never_stored(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    web.closest = None
    web.cc_index = WARC_LINE.encode()  # the index names the lanterns page, whatever is asked
    app, server = open_app(cfg, clock, web, cc=True)
    with app:
        coverage = Coverage(clock=app.clock)
        with pytest.raises(NotArchived):
            fetch(app, PAGE, "2013-11-20", mode="local", coverage=coverage)
        lane = coverage.to_dict()["lanes"]["commoncrawl"]
        assert (lane["status"], lane["hits"]) == ("searched", 0)
        assert CC_DATA not in server.hosts()  # the other page's record was not even read
        # A row naming this page whose bytes are another page's record is refused too.
        web.cc_index = json.dumps({**json.loads(WARC_LINE), "url": PAGE}).encode()
        coverage = Coverage(clock=app.clock)
        with pytest.raises(NotArchived):
            fetch(app, PAGE, "2013-11-20", mode="local", coverage=coverage)
        lane = coverage.to_dict()["lanes"]["commoncrawl"]
        assert (lane["status"], lane["reason"]) == ("error", "the remote answer could not be used")
        assert server.hosts().count(CC_DATA) == 1
        assert app.store.find_capture_id(PAGE) is None
        assert app.store.find_capture_id(LANTERNS) is None
        # Control: another spelling of the lanterns page (https) is the same page, and is stored.
        web.cc_index = WARC_LINE.encode()
        other_spelling = LANTERNS.replace("http://", "https://")
        result = fetch(app, other_spelling, "2013-11-20", mode="local")
        assert (result.fetched_via, result.page.url) == ("commoncrawl", other_spelling)


def test_commoncrawl_with_nothing_falls_to_the_local_store(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    web.closest = None  # and the Common Crawl index answers 404
    app, server = open_app(cfg, clock, web, cc=True)
    with app:
        page_id = hold_page(app)
        result = fetch(app, PAGE, "2005", mode="local")
    assert result.fetched_via == "local"
    assert result.page_id == page_id
    assert result.notes == ["wayback: no capture", TERMS_NOTE, "commoncrawl: no capture"]
    assert CC_INDEX in server.hosts()


def test_nothing_anywhere_raises_not_archived(cfg: Config, clock: FakeClock, web: Web) -> None:
    web.closest = None
    app, _ = open_app(cfg, clock, web, cc=True)
    with app:
        with pytest.raises(NotArchived) as info:
            fetch(app, PAGE, mode="local")
    assert "example" not in str(info.value)  # the message never names the address


def test_a_memento_404_is_noted_and_the_chain_goes_on(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    web.mementos = {}  # availability names a capture the replay cannot find
    app, server = open_app(cfg, clock, web, cc=True)
    with app:
        # Another capture than the one availability names, so the memento is asked for.
        page_id = hold_page(app, capture_ts="2005-03-01T00:00:00Z")
        result = fetch(app, PAGE, "2005", mode="local")
    assert result.fetched_via == "local" and result.page_id == page_id
    assert result.page.capture_ts == "2005-03-01T00:00:00Z"
    assert result.notes == ["wayback: no capture", TERMS_NOTE, "commoncrawl: no capture"]
    assert [call[0] for call in app.wayback.calls] == ["availability", "memento"]  # type: ignore[attr-defined]
    assert CC_INDEX in server.hosts()


# ------------------------------------------------------------- exact capture


def test_an_exact_capture_already_held_makes_no_request(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    app, server = open_app(cfg, clock, web)
    with app:
        page_id = hold_page(app)
        for when in (CAPTURE, CAPTURE_ISO, parse_date(CAPTURE)):
            result = fetch(app, PAGE, when, mode="local")  # type: ignore[arg-type]
            assert (result.fetched_via, result.page_id) == ("local", page_id)
        assert server.calls == 0
        # Control: a day is a period, not an exact capture, so the chain runs
        # (one availability request; the capture it names is then read from the store).
        result = fetch(app, PAGE, "2005-06-01", mode="local")
        assert (result.fetched_via, result.page_id) == ("local", page_id)
        assert server.calls == 1


# ------------------------------------------------------------------- storage


def test_a_wayback_page_is_stored_with_its_provenance(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    app, _ = open_app(cfg, clock, web)
    with app:
        result = fetch(app, PAGE, "2005", mode="local")
        page = result.page
        assert result.fetched_via == "wayback"
        assert page.source == "wayback"
        assert page.capture_ts == CAPTURE_ISO
        assert page.replay_url == f"https://web.archive.org/web/{CAPTURE}/{PAGE}"
        assert page.digest == sha1_b32(ZEBRA)
        assert page.dateline == "2005-05-10" and page.date_basis == "dateline"
        info = app.store.page_info(result.page_id)  # type: ignore[arg-type]
        assert info is not None
        assert (info["source"], info["capture_ts"], info["digest"]) == (
            "wayback",
            CAPTURE_ISO,
            sha1_b32(ZEBRA),
        )
        assert info["has_record"] is True
        stored = app.store.get_page(result.page_id)  # type: ignore[arg-type]
        assert stored is not None and stored.replay_url == page.replay_url


def test_a_live_page_is_stored_with_its_provenance(cfg: Config, clock: FakeClock, web: Web) -> None:
    web.live_status, web.live_body = 200, ZEBRA
    app, _ = open_app(cfg, clock, web)
    with app:
        result = fetch(app, PAGE, mode="local")
        info = app.store.page_info(result.page_id)  # type: ignore[arg-type]
    assert info is not None
    assert (info["source"], info["capture_ts"], info["digest"]) == (
        "live",
        NOW_ISO,
        sha1_b32(ZEBRA),
    )
    assert result.page.replay_url is None


def test_record_fetch_counts_every_remote_attempt(cfg: Config, clock: FakeClock, web: Web) -> None:
    web.mementos = {CAPTURE: (500, "text/html", b"broken")}
    app, _ = open_app(cfg, clock, web)
    with app:
        with pytest.raises(NotArchived):
            fetch(app, PAGE, mode="local")  # live 404, then a memento that fails
        assert app.store.host_fetches_today(PAGE) == 2
        web.mementos = {CAPTURE: (200, "text/html", ZEBRA)}
        fetch(app, PAGE, "2005", mode="local")
        assert app.store.host_fetches_today(PAGE) == 3  # the availability lookup is not counted


def test_the_question_goes_to_asks_and_nowhere_else(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    question = "where were the zebra crossings painted in 2005"
    app, _ = open_app(cfg, clock, web)
    with app:
        result = fetch(app, PAGE, "2005", mode="local", question=question)
        asks = app.store.asks.recent()
        assert [(a["question"], a["tool"]) for a in asks] == [(question, "fetch")]
        info = app.store.page_info(result.page_id)  # type: ignore[arg-type]
        assert question not in json.dumps(info)
    with sqlite3.connect(cfg.db_path) as conn:
        rows = conn.execute("SELECT question, ask_id FROM pages").fetchall()
    assert rows == [(None, asks[0]["id"])]
    warcs = [p for p in cfg.warc_root.rglob("*") if p.is_file()]
    assert warcs
    for path in warcs:
        assert question.encode() not in gzip.decompress(path.read_bytes())


def test_a_live_page_is_not_stored_when_store_live_is_off(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    web.live_status, web.live_body = 200, ZEBRA
    app, _ = open_app(cfg, clock, web, store_live=False)
    with app:
        result = fetch(app, PAGE, mode="local")
        assert result.fetched_via == "live"
        assert result.page_id is None
        assert "zebra crossings" in result.text.lower()
        assert app.store.find_capture_id(PAGE) is None


def test_the_charset_of_the_content_type_is_used(cfg: Config, clock: FakeClock, web: Web) -> None:
    body = (
        "<html><head><title>Le café</title></head><body><p>"
        + "Le café du coin ouvre à sept heures, et le thé est bon. " * 8
        + "</p></body></html>"
    ).encode("latin-1")
    web.live_status, web.live_type, web.live_body = 200, "text/html; charset=iso-8859-1", body
    app, _ = open_app(cfg, clock, web)
    with app:
        result = fetch(app, PAGE, mode="local")
        stored = app.store.get_text(result.page_id)  # type: ignore[arg-type]
    assert "café" in stored and "thé" in stored
    assert "�" not in stored


# ----------------------------------------------------------------- exclusions


def test_an_excluded_address_raises_with_no_request(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    app, server = open_app(cfg, clock, web)
    with app:
        app.exclusions.add(PAGE)
        for url in (PAGE, f"https://web.archive.org/web/{CAPTURE}/{PAGE}"):
            with pytest.raises(Excluded) as info:
                fetch(app, url, mode="local")
            assert "example" not in str(info.value)
        # Control: another address of the same site is fetched.
        assert fetch(app, "https://www.example.com/b.html", "2005").fetched_via == "wayback"
    assert archive_requests(server) == 2


def test_an_excluded_capture_found_mid_chain_raises_and_stores_nothing(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    app, server = open_app(cfg, clock, web)
    with app:
        app.exclusions.add(PAGE, "2005-06-01", "2005-06-01")
        with pytest.raises(Excluded):
            fetch(app, PAGE, "2005-07-15", mode="local")
        assert app.store.find_capture_id(PAGE) is None
    assert server.hosts() == ["archive.org"]  # the capture was refused before its bytes


def test_a_redirect_to_an_excluded_capture_raises_and_stores_nothing(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    web.closest = "20050801000000"
    web.redirects = {"20050801000000": CAPTURE}
    app, server = open_app(cfg, clock, web)
    with app:
        app.exclusions.add(PAGE, "2005-06-01", "2005-06-01")
        with pytest.raises(Excluded):
            fetch(app, PAGE, "2005-08", mode="local")
        assert app.store.find_capture_id(PAGE) is None
    assert archive_requests(server) == 3  # the bytes came, and were not kept


def test_a_stored_capture_inside_a_ranged_exclusion_is_refused(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    web.closest = None
    app, _ = open_app(cfg, clock, web)
    with app:
        page_id = hold_page(app)
        assert fetch(app, PAGE, "2010-01-01", mode="local").page_id == page_id  # control
        app.exclusions.add(PAGE, "2005-06", "2005-06")
        assert not app.exclusions.is_excluded(PAGE, "2010-01-01")  # step 1 lets it through
        with pytest.raises(Excluded):
            fetch(app, PAGE, "2010-01-01", mode="local")
        with pytest.raises(Excluded):
            fetch(app, PAGE, CAPTURE, mode="local")  # the exact-capture short cut too


# -------------------------------------------------------------------- licences


def test_a_stored_page_not_served_in_shared_mode_is_not_returned_there(
    cfg: Config, clock: FakeClock, web: Web, tmp_path: Path
) -> None:
    web.closest = None
    app, _ = open_app(cfg, clock, web, sources_path=manifest_with(tmp_path, bulk=False))
    with app:
        page_id = hold_page(app, source="bulk")
        coverage = Coverage(clock=app.clock)
        with pytest.raises(NotArchived):
            fetch(app, PAGE, mode="shared", coverage=coverage)
        assert coverage.to_dict()["lanes"]["local"]["hits"] == 0
        result = fetch(app, PAGE, mode="local")
        assert (result.fetched_via, result.page_id) == ("local", page_id)
        # Control: with bulk served in shared mode, the same page comes back there.
    app, _ = open_app(cfg, clock, web, sources_path=manifest_with(tmp_path, bulk=True))
    with app:
        assert fetch(app, PAGE, mode="shared").page_id == page_id


def test_a_step_whose_source_is_not_served_in_shared_mode_is_not_run(
    cfg: Config, clock: FakeClock, web: Web, tmp_path: Path
) -> None:
    app, server = open_app(cfg, clock, web, sources_path=manifest_with(tmp_path, wayback=False))
    with app:
        page_id = hold_page(app, source="live", capture_ts="2026-02-01T00:00:00Z")
        result = fetch(app, PAGE, mode="shared")
        assert (result.fetched_via, result.page_id) == ("local", page_id)
        assert "wayback: not served in this mode (licence)" in result.notes
        assert server.calls == 0
        local = fetch(app, PAGE, "2005", mode="local")  # every step runs in local mode
        assert local.fetched_via == "wayback"


# ------------------------------------------------------------------ text, label


def test_shared_mode_returns_no_text(cfg: Config, clock: FakeClock, web: Web) -> None:
    app, _ = open_app(cfg, clock, web)
    with app:
        result = fetch(app, PAGE, "2005")
    assert result.text == "" and result.truncated is False
    assert NOTE_SHARED_TEXT in result.notes
    assert result.page_id is not None


def test_local_mode_truncates_to_max_chars(cfg: Config, clock: FakeClock, web: Web) -> None:
    app, _ = open_app(cfg, clock, web)
    with app:
        cut = fetch(app, PAGE, "2005", 50, mode="local")
        whole = fetch(app, PAGE, "2005", 200_000, mode="local")
        full = app.store.get_text(whole.page_id)  # type: ignore[arg-type]
    assert len(full) > 50
    assert cut.text == full[:50] and cut.truncated is True
    assert whole.text == full and whole.truncated is False
    assert NOTE_SHARED_TEXT not in whole.notes


def test_the_label_follows_when(cfg: Config, clock: FakeClock, web: Web) -> None:
    app, _ = open_app(cfg, clock, web)
    with app:
        assert fetch(app, PAGE, "2005").label == "P1"  # dateline 2005-05-10, capture 2005-06-01
        assert fetch(app, PAGE, "2005-06-01").label == "E"  # written before the day asked for
        assert fetch(app, PAGE).label == "U"  # no time asked for


# ------------------------------------------------------------------------ caps


def redirect_chain(web: Web, hops: int) -> None:
    """The availability answer's capture redirects ``hops`` times before the page."""
    stamps = [f"200506{day:02d}000000" for day in range(1, hops + 2)]
    web.closest = stamps[0]
    web.redirects = dict(zip(stamps, stamps[1:], strict=False))
    web.mementos = {stamps[-1]: (200, "text/html", ZEBRA)}


def test_at_most_six_archive_requests_when_the_memento_redirects_five_times(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    redirect_chain(web, 5)
    app, server = open_app(cfg, clock, web)
    with app:
        with pytest.raises(CapExceeded):
            fetch(app, PAGE, "2005", mode="local")
        assert app.store.find_capture_id(PAGE) is None
    assert archive_requests(server) == 6
    # Control: four redirects fit in the cap (1 + 5 requests).
    web4 = Web()
    redirect_chain(web4, 4)
    app, server = open_app(cfg, clock, web4)
    with app:
        assert fetch(app, PAGE, "2005", mode="local").page.capture_ts == "2005-06-05T00:00:00Z"
    assert archive_requests(server) == 6


def test_a_nested_call_shares_the_outer_budget(cfg: Config, clock: FakeClock, web: Web) -> None:
    app, server = open_app(cfg, clock, web)
    with app:
        with ensure_budget(6) as budget:
            for name in ("a", "b", "c"):
                fetch(app, f"https://www.example.com/{name}.html", "2005")
            assert budget.used == 6
            with pytest.raises(CapExceeded):
                fetch(app, "https://www.example.com/d.html", "2005")
    assert archive_requests(server) == 6


def test_a_spent_daily_wayback_limit_sends_nothing_to_the_archive(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    web.cc_index = WARC_LINE.encode()
    app, server = open_app(cfg, clock, web, cc=True)
    with app:
        app.store.budget_spend(wayback_requests=app.cfg.daily_wayback_requests)
        result = fetch(app, LANTERNS, "2013-11-20")
        assert result.fetched_via == "commoncrawl"
        assert result.notes[0] == "wayback: daily request limit reached"
        with pytest.raises(BudgetExhausted):
            fetch(app, PAGE, "2005")  # nothing else anywhere: the refusal is raised
    assert archive_requests(server) == 0
    assert CC_DATA in server.hosts()


def test_the_worker_flag_is_refused_while_the_worker_is_off(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    app, server = open_app(cfg, clock, web)
    with app:
        with pytest.raises(ValueError):
            fetch(app, PAGE, "2005", worker=True)
    assert server.calls == 0
    # Control: with the worker on, the flag goes through, and no budget is opened.
    app, server = open_app(cfg, clock, web, worker_enabled=True)
    with app:
        assert fetch(app, PAGE, "2005", worker=True).fetched_via == "wayback"
        assert [call[3] for call in app.wayback.calls] == [True, True]  # type: ignore[attr-defined]


def test_the_per_host_daily_limit_skips_every_remote_step(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    web.live_status, web.live_body = 200, ZEBRA
    app, server = open_app(cfg, clock, web, cc=True)
    with app:
        app.store.record_fetch(PAGE, app.cfg.per_host_daily_cap)
        with pytest.raises(NotArchived):
            fetch(app, PAGE, mode="local")
        page_id = hold_page(app)
        result = fetch(app, PAGE, mode="local")
    assert result.page_id == page_id
    assert result.notes == [NOTE_HOST_CAP]
    assert server.calls == 0


# --------------------------------------------------------------------- offline


def go_offline(app: App) -> None:
    for _ in range(app.cfg.offline_after_failures):
        app.net.uplink.record_failure("archive.org")
    assert app.net.uplink.offline


def test_offline_everywhere_and_nothing_held_raises_offline(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    app, server = open_app(cfg, clock, web, cc=True)
    with app:
        go_offline(app)
        with pytest.raises(Offline):
            fetch(app, PAGE, mode="local")
    assert server.calls == 0


def test_offline_with_a_copy_held_returns_it_with_notes(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    app, server = open_app(cfg, clock, web, cc=True)
    with app:
        page_id = hold_page(app)
        go_offline(app)
        coverage = Coverage(clock=app.clock)
        result = fetch(app, PAGE, mode="local", coverage=coverage)
    assert (result.fetched_via, result.page_id) == ("local", page_id)
    assert result.notes == ["live: offline", "wayback: offline", TERMS_NOTE, "commoncrawl: offline"]
    lanes = coverage.to_dict()["lanes"]
    assert {name: lanes[name]["status"] for name in FETCH_STEPS} == {
        "live": "skipped_offline",
        "wayback": "skipped_offline",
        "commoncrawl": "skipped_offline",
        "local": "searched",
    }
    assert server.calls == 0


# -------------------------------------------------------------- replay links


def test_a_replay_link_is_fetched_as_the_capture_it_names(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    web.live_status, web.live_body = 200, ZEBRA
    address = "https://www.example.com/a"
    app, server = open_app(cfg, clock, web)
    with app:
        result = fetch(app, f"https://web.archive.org/web/{CAPTURE}/{address}", mode="local")
        assert app.wayback.calls[0] == ("availability", address, CAPTURE, False)  # type: ignore[attr-defined]
        assert result.fetched_via == "wayback"
        assert result.page.url == address and result.page.source == "wayback"
        stored = app.store.find_capture_id(address)
        assert stored is not None and stored[1].source == "wayback"
    assert "www.example.com" not in server.hosts()


def test_an_archive_address_is_never_fetched_as_a_live_page(
    cfg: Config, clock: FakeClock, web: Web
) -> None:
    web.closest = None
    app, server = open_app(cfg, clock, web)
    with app:
        coverage = Coverage(clock=app.clock)
        with pytest.raises(NotArchived):
            fetch(app, "https://web.archive.org/details/zebra", mode="local", coverage=coverage)
    live = coverage.to_dict()["lanes"]["live"]
    assert (live["status"], live["reason"]) == (
        "not_enabled",
        "an archive address is not a live page",
    )
    assert [r.url.path for r in server.requests] == ["/wayback/available"]


# -------------------------------------------------------------------- coverage


def test_coverage_records_each_step_tried(cfg: Config, clock: FakeClock, web: Web) -> None:
    web.closest = None
    app, _ = open_app(cfg, clock, web, cc=True)
    with app:
        page_id = hold_page(app)
        coverage = Coverage(clock=app.clock)
        result = fetch(app, PAGE, coverage=coverage)
    assert result.page_id == page_id
    data = coverage.to_dict()
    assert {name: (lane["status"], lane["hits"]) for name, lane in data["lanes"].items()} == {
        "live": ("not_enabled", None),
        "wayback": ("searched", 0),
        "commoncrawl": ("searched", 0),
        "local": ("searched", 1),
    }
    assert data["lanes"]["live"]["reason"] == "local mode only"
    assert {"kind": "terms", "text": TERMS_NOTE} in data["notes"]


def test_coverage_names_a_switched_off_commoncrawl(cfg: Config, clock: FakeClock, web: Web) -> None:
    web.closest = None
    app, server = open_app(cfg, clock, web)
    with app:
        coverage = Coverage(clock=app.clock)
        with pytest.raises(NotArchived):
            fetch(app, PAGE, "2005", coverage=coverage)
    lane = coverage.to_dict()["lanes"]["commoncrawl"]
    assert (lane["status"], lane["reason"]) == ("not_enabled", "turned off in the configuration")
    assert CC_INDEX not in server.hosts()
    assert all(note["kind"] != "terms" for note in coverage.to_dict()["notes"])


# ------------------------------------------------------------------- arguments


@pytest.mark.parametrize(
    "kwargs",
    [
        {"url": ""},
        {"url": "www.example.com/a"},
        {"url": "ftp://www.example.com/a"},
        {"url": "https://:443/nohost"},
        {"url": 7},
        {"when": "2005-13"},
        {"when": 1.5},
        {"when": True},
        {"max_chars": 0},
        {"max_chars": 200_001},
        {"max_chars": True},
        {"mode": "public"},
        {"mode": None},
        {"question": 3},
        {"worker": "yes"},
        {"coverage": {"lanes": {}}},
    ],
)
def test_bad_arguments_raise_value_error_before_any_request(
    cfg: Config, clock: FakeClock, web: Web, kwargs: dict[str, Any]
) -> None:
    args: dict[str, Any] = {"url": PAGE, "when": "2005", "mode": "local", **kwargs}
    app, server = open_app(cfg, clock, web)
    with app:
        with pytest.raises(ValueError):
            fetch(app, **args)
        assert app.store.asks.count() == 0
    assert server.calls == 0


def test_fetch_result_to_dict(cfg: Config, clock: FakeClock, web: Web) -> None:
    app, _ = open_app(cfg, clock, web)
    with app:
        result = fetch(app, PAGE, "2005", mode="local")
    data = result.to_dict()
    assert list(data) == ["page", "text", "fetched_via", "truncated", "label", "notes", "page_id"]
    assert data["page"] == result.page.to_dict()
    assert json.loads(json.dumps(data)) == data
    with pytest.raises(ValueError):
        FetchResult(result.page, "", "elsewhere", False, "U", [])


# ------------------------------------------------------------------ live check


def check_app(cfg: Config, clock: FakeClock, respond: Responder) -> tuple[App, FakeServer]:
    return make_app(cfg, clock, respond)


def answer(status: int, body: bytes = b"", content_type: str = "text/html") -> Responder:
    return lambda request: httpx.Response(
        status, headers={"Content-Type": content_type}, content=body
    )


def test_live_check_alive(cfg: Config, clock: FakeClock) -> None:
    app, server = check_app(cfg, clock, answer(200, ZEBRA))
    with app:
        assert live_check(app, PAGE) == {"url": PAGE, "status": 200, "alive": True, "reason": ""}
        assert app.store.find_capture_id(PAGE) is None  # never stored
    assert server.calls == 1


def test_live_check_dead(cfg: Config, clock: FakeClock) -> None:
    app, _ = check_app(cfg, clock, answer(404, b"gone"))
    with app:
        result = live_check(app, PAGE)
    assert (result["status"], result["alive"], result["reason"]) == (404, False, "HTTP 404")


def test_live_check_parked(cfg: Config, clock: FakeClock) -> None:
    app, _ = check_app(cfg, clock, answer(200, PARKED))
    with app:
        result = live_check(app, "http://www.example.net/")
        assert app.store.find_capture_id("http://www.example.net/") is None
    assert (result["status"], result["alive"], result["reason"]) == (200, False, "parked domain")


def test_live_check_offline(cfg: Config, clock: FakeClock) -> None:
    app, server = check_app(cfg, clock, answer(200, ZEBRA))
    with app:
        go_offline(app)
        result = live_check(app, PAGE)
    assert (result["status"], result["alive"], result["reason"]) == (None, None, "offline")
    assert server.calls == 0


@pytest.mark.parametrize(
    ("error", "reason"),
    [(httpx.ReadTimeout, "timed out"), (httpx.ConnectError, "could not connect")],
)
def test_live_check_network_failures(
    cfg: Config, clock: FakeClock, error: type[httpx.TransportError], reason: str
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise error("simulated", request=request)

    app, _ = check_app(cfg, clock, respond)
    with app:
        result = live_check(app, PAGE)
    assert (result["status"], result["alive"], result["reason"]) == (None, None, reason)


def test_a_plain_live_check_spends_nothing_from_the_budget(cfg: Config, clock: FakeClock) -> None:
    app, _ = check_app(cfg, clock, answer(200, ZEBRA))
    with app:
        with ensure_budget(6) as budget:
            live_check(app, PAGE)
            assert budget.used == 0


@pytest.mark.parametrize(
    "url",
    [
        f"https://web.archive.org/web/2005/{PAGE}",
        "https://archive.org/details/zebra",
        "https://arquivo.pt/wayback/20050601000000/https://www.example.com/",
    ],
)
def test_live_check_never_requests_an_archive_address(
    cfg: Config, clock: FakeClock, url: str
) -> None:
    app, server = check_app(cfg, clock, answer(200, ZEBRA))
    with app:
        result = live_check(app, url)
    assert result == {"url": url, "status": None, "alive": None, "reason": "archive address"}
    assert server.calls == 0


def test_a_live_check_redirected_into_the_archive_spends_from_the_open_budget(
    cfg: Config, clock: FakeClock
) -> None:
    web = Web()
    web.live_location = f"https://web.archive.org/web/{CAPTURE}/{PAGE}"
    app, server = check_app(cfg, clock, web)
    with app:
        with ensure_budget(6) as budget:
            result = live_check(app, PAGE)
            assert budget.used == 1
        assert (result["alive"], result["reason"]) == (False, "redirected to an archive")
        assert archive_requests(server) == 1
        with ensure_budget(0):  # the budget is used up: no exception, no Archive request
            result = live_check(app, PAGE)
        assert (result["status"], result["alive"], result["reason"]) == (None, None, "not checked")
    assert archive_requests(server) == 1


def test_live_check_outside_a_budget_opens_one(cfg: Config, clock: FakeClock) -> None:
    web = Web()
    web.live_location = f"https://web.archive.org/web/{CAPTURE}/{PAGE}"
    app, server = check_app(cfg, clock, web)
    with app:
        result = live_check(app, PAGE)  # no RuntimeError for the Archive hop
    assert result["alive"] is False
    assert archive_requests(server) == 1


@pytest.mark.parametrize(
    ("url", "timeout"),
    [
        ("", 10.0),
        ("www.example.com", 10.0),
        ("ftp://www.example.com/", 10.0),
        (PAGE, 0),
        (PAGE, -1.0),
    ],
)
def test_live_check_refuses_bad_arguments(
    cfg: Config, clock: FakeClock, url: str, timeout: float
) -> None:
    app, server = check_app(cfg, clock, answer(200, ZEBRA))
    with app:
        with pytest.raises(ValueError):
            live_check(app, url, timeout=timeout)
    assert server.calls == 0
