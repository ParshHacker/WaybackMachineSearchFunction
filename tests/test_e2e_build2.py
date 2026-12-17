"""Build 2, end to end and offline (contract 14.1 and 14.3; BUILD2_NOTES "Tests that must exist").

Ingest a tiny Delicious sample through the CLI, search a window, fetch the top
hit through a mocked Wayback Machine, find it again in the local store, and
answer from it with citations that validate. Every request goes to an
``httpx.MockTransport``; any request the scenario does not expect fails the
test, so nothing reaches a real service.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

import httpx
import pytest

from pastsearch import cli
from pastsearch.answer_extractive import NO_PERIOD_EVIDENCE, extractive_answer
from pastsearch.app import App
from pastsearch.citecheck import validate
from pastsearch.config import Config
from pastsearch.fetch import fetch
from pastsearch.lanes import REASON_DISABLED, REASON_LICENCE, REASON_NOT_INGESTED
from pastsearch.search import search, search_past
from pastsearch.wayback import Wayback
from tests.helpers import FakeClock, FakeServer

FIXTURES = Path(__file__).parent / "fixtures"
ZEBRA = "https://www.example.com/zebra-2005.html"
ZEBRA_HTML = (FIXTURES / "e2e_zebra_2005.html").read_bytes()
CAPTURE = "20050601000000"


def is_archive(host: str) -> bool:
    return host == "archive.org" or host.endswith(".archive.org")


@dataclass
class Router:
    """The mock web of the scenario. Anything it does not know fails the test."""

    requests: list[httpx.Request] = field(default_factory=list)
    unexpected: list[str] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == "archive.org" and path == "/wayback/available":
            closest = {
                "status": "200",
                "available": True,
                "url": f"http://web.archive.org/web/{CAPTURE}/{ZEBRA}",
                "timestamp": CAPTURE,
            }
            return httpx.Response(
                200, json={"url": ZEBRA, "archived_snapshots": {"closest": closest}}
            )
        if host == "web.archive.org" and path == f"/web/{CAPTURE}id_/{ZEBRA}":
            return httpx.Response(
                200, content=ZEBRA_HTML, headers={"Content-Type": "text/html; charset=utf-8"}
            )
        if host == "www.example.com":  # the live and dead-page checks: the page is gone
            return httpx.Response(404, text="not here")
        self.unexpected.append(str(request.url))
        raise AssertionError(f"unexpected request to {host}{path}")

    def archive_calls(self) -> int:
        return sum(1 for request in self.requests if is_archive(request.url.host))

    def hosts(self) -> list[str]:
        return [request.url.host for request in self.requests]


@pytest.fixture
def e2e_cfg(cfg: Config) -> Config:
    """Local mode on the conftest data root; Arquivo.pt and HN off, so they get no request."""
    return replace(cfg, mode="local", enable_arquivo=False, enable_hn=False)


def open_app(cfg: Config, clock: FakeClock, router: Router) -> App:
    server = FakeServer(clock, router)
    return App(cfg, httpx.MockTransport(server), clock=clock, sleep=clock.sleep, wall_clock=clock)


@pytest.fixture
def router() -> Iterator[Router]:
    made = Router()
    yield made
    assert made.unexpected == []


# ------------------------------------------------------------- 14.1 wiring


def test_app_wayback_is_built_once_and_can_be_replaced(
    cfg: Config, clock: FakeClock, router: Router
) -> None:
    with open_app(cfg, clock, router) as app:
        first = app.wayback
        assert isinstance(first, Wayback)
        assert app.wayback is first  # the same object on two reads
        assert first.net is app.net and first.store is app.store
        assert first.exclusions is app.exclusions
        stand_in = object()
        app.wayback = stand_in  # type: ignore[assignment]
        assert app.wayback is stand_in
    with open_app(cfg, clock, router) as other:
        assert isinstance(other.wayback, Wayback)  # one per App: the override stayed on the first
    assert router.requests == []


def test_app_lanes_gives_every_plan_by_mode(cfg: Config, clock: FakeClock, router: Router) -> None:
    with open_app(cfg, clock, router) as app:
        shared = app.lanes("shared")
        assert [(p.name, p.status) for p in shared] == [
            ("local", "ready"),
            ("delicious", "not_enabled"),
            ("arquivo", "ready"),
            ("hn", "not_enabled"),
        ]
        assert {p.name: p.reason for p in shared}["delicious"] == REASON_LICENCE
        local = {p.name: p for p in app.lanes("local")}
        assert local["delicious"].status == "not_ingested"
        assert local["delicious"].reason == REASON_NOT_INGESTED
        assert local["hn"].status == "ready" and local["local"].lane is not None
        assert [p.name for p in app.lanes("local", names=["hn", "local"])] == ["hn", "local"]
        with pytest.raises(ValueError):
            app.lanes("everywhere")
        # Instance assignment shadows the method, as the Phase 2 tests rely on.
        app.lanes = lambda mode, names=None: []  # type: ignore[method-assign]
        assert app.lanes("shared") == []
    with open_app(replace(cfg, enable_arquivo=False), clock, router) as off:
        assert {p.name: (p.status, p.reason) for p in off.lanes("shared")}["arquivo"] == (
            "not_enabled",
            REASON_DISABLED,
        )
    assert router.requests == []


# ----------------------------------------------------------- 14.3 scenario


def write_cli_config(tmp_path: Path, cfg: Config) -> Path:
    path = tmp_path / "e2e.yaml"
    path.write_text(
        f"archive_root: {cfg.archive_root.as_posix()}\n"
        f"models_root: {cfg.models_root.as_posix()}\n"
        f"mode: {cfg.mode}\n"
        "enable_arquivo: false\n"
        "enable_hn: false\n",
        encoding="utf-8",
    )
    return path


def test_the_build2_scenario_end_to_end(
    e2e_cfg: Config,
    clock: FakeClock,
    router: Router,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Ingest, through the CLI, which builds its own App from PASTSEARCH_CONFIG.
    monkeypatch.setenv("PASTSEARCH_CONFIG", str(write_cli_config(tmp_path, e2e_cfg)))
    assert cli.main(["ingest-delicious", str(FIXTURES / "e2e_delicious.tsv")]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["ok"] is True
    assert printed["data"]["rows_kept"] == 4 and printed["data"]["bad_rows"] == 0
    assert "u1001" not in json.dumps(printed)  # the user id is never written or shown

    app = open_app(e2e_cfg, clock, router)
    try:
        declared = app.store.inputs.get("delicious")
        assert declared is not None
        assert (declared["kind"], declared["source_id"]) == ("delicious", "delicious")

        # 2. Search the window.
        result = search_past(app, "zebra", "2005", "2005", mode="local")
        assert result["ok"] is True, result["error"]
        data = result["data"]
        top = data["hits"][0]
        assert top["url"] == ZEBRA and top["lane"] == "delicious"
        assert top["evidence_basis"] == "bookmark" and top["evidence_count"] == 3
        assert top["label"] == "U"
        assert [page["url"] for page in data["dead_pages"]] == [ZEBRA]
        assert data["dead_pages"][0]["status"] == 404
        assert data["archived_of_dead"] == [
            {
                "url": ZEBRA,
                "capture_ts": "2005-06-01T00:00:00Z",
                "replay_url": f"https://web.archive.org/web/{CAPTURE}/{ZEBRA}",
            }
        ]
        lanes = result["coverage"]["lanes"]
        assert lanes["arquivo"]["status"] == "not_enabled"
        assert lanes["hn"]["status"] == "not_enabled"
        assert lanes["delicious"]["status"] == "searched"
        assert 1 <= router.archive_calls() <= 6
        assert app.store.answers.has(data["answer_id"], ZEBRA)

        # 3. Fetch the top hit through the mocked Wayback Machine.
        before = router.archive_calls()
        fetched = fetch(app, top["url"], when="2005-06-01", mode="local")
        assert fetched.fetched_via == "wayback"
        assert fetched.label == "E"  # the window of the label is the day asked for
        assert fetched.page.source == "wayback"
        assert fetched.page.capture_ts == "2005-06-01T00:00:00Z"
        assert fetched.page.dateline == "2005-05-10"
        assert fetched.page_id is not None and "zebra crossings" in fetched.text
        assert router.archive_calls() - before == 2  # availability (another key) and the memento
        stored = app.store.page_info(fetched.page_id)
        assert stored is not None and stored["source"] == "wayback" and stored["has_record"]

        # 4. Find it again in the local store, with no request at all.
        calls = len(router.requests)
        found = search(app, "zebra crossings", mode="local")
        assert found["ok"] is True
        local_hits = [hit for hit in found["data"]["hits"] if hit["url"] == ZEBRA]
        assert local_hits and local_hits[0]["lane"] == "local"
        assert local_hits[0]["extra"]["page_id"] == fetched.page_id
        assert len(router.requests) == calls

        # 5. Answer from it; the citations validate.
        answer = extractive_answer(app, "zebra crossings", "2005", "2005", "local")
        text = app.store.get_text(fetched.page_id)
        assert answer.period and all(quote.label == "P1" for quote in answer.period)
        for quote in answer.period + answer.later_copies:
            assert quote.text is not None and quote.text in text
            assert text[quote.start : quote.end] == quote.text
        assert answer.opening == NO_PERIOD_EVIDENCE  # one period page is not two records
        report = validate(answer, app, "local")
        assert report.ok, report.to_dict()
        assert validate(answer.to_dict(), app, "local").ok
        assert len(router.requests) == calls  # the answer sends nothing either

        # 6. The same search in shared mode.
        shared = search_past(app, "zebra", "2005", "2005", mode="shared")
        assert shared["ok"] is True
        for hit in shared["data"]["hits"]:
            assert hit["lane"] != "delicious" and "delicious" not in hit["lanes"]
            assert hit["n_users"] is None and hit["evidence_basis"] != "bookmark"
            assert "tags" not in hit["extra"]
        assert "delicious" not in json.dumps(shared["data"])
        assert shared["coverage"]["lanes"]["delicious"]["status"] == "not_enabled"
        assert shared["data"]["dead_pages"] == [] and shared["data"]["archived_of_dead"] == []
        assert router.hosts()[calls:].count("www.example.com") == 0
    finally:
        app.close()
