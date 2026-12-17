"""Tests for the command line: --version, config and the Build 2 commands (contract 14.2)."""

from __future__ import annotations

import ast
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from pastsearch import __version__, cli
from pastsearch.app import App
from pastsearch.cli import main
from pastsearch.config import DEFAULT_PLANS, PACKAGED_SOURCES_PATH, Config, load_config
from pastsearch.models import Page
from tests.helpers import FakeClock, FakeServer

FIXTURES = Path(__file__).parent / "fixtures"


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        main(["--version"])
    assert stop.value.code == 0
    assert capsys.readouterr().out.strip() == f"pastsearch {__version__}"


def test_no_command_prints_help_and_fails(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    assert "config" in capsys.readouterr().err


def test_config_prints_the_effective_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "offline"
    path = tmp_path / "pastsearch.yaml"
    path.write_text(f"archive_root: {root.as_posix()}\ncdx_per_minute: 12\n", encoding="utf-8")
    monkeypatch.setenv("PASTSEARCH_TOOL_FETCH_PER_SECOND", "1.5")
    assert main(["--config", str(path), "config"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["archive_root"] == root.as_posix()
    assert data["warc_root"] == (root / "warc").as_posix()
    assert data["db_path"] == (root / "pastsearch" / "pastsearch.db").as_posix()
    assert data["cdx_per_minute"] == 12.0  # from the file
    assert data["tool_fetch_per_second"] == 1.5  # the environment wins over the file
    assert data["per_answer_cap"] == 6  # the default
    assert data["contact_is_placeholder"] is True
    assert data["user_agent"] == f"pastsearch/{__version__} (+contact-not-set@example.invalid)"
    assert "pinterest.*" in data["deny_hosts"]
    assert not root.exists()  # printing the configuration creates nothing


def test_config_prints_paths_in_lists_and_the_new_derived_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first, second = tmp_path / "bulk one", tmp_path / "bulk-two"
    monkeypatch.setenv("PASTSEARCH_ARCHIVE_ROOT", str(tmp_path / "offline"))
    monkeypatch.setenv("PASTSEARCH_EXTERNAL_WARC_ROOTS", os.pathsep.join(map(str, (first, second))))
    monkeypatch.setenv("PASTSEARCH_TOKEN", "t" * 40)
    monkeypatch.setenv("PASTSEARCH_LEDGER_KEY", "k" * 40)
    assert main(["config"]) == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["external_warc_roots"] == [first.as_posix(), second.as_posix()]
    assert data["ledger_path"] == (tmp_path / "offline" / "pastsearch" / "ledger.db").as_posix()
    assert data["keys_db_path"] == (tmp_path / "offline" / "pastsearch" / "keys.db").as_posix()
    assert data["sources_path"] is None
    assert data["sources_file"] == PACKAGED_SOURCES_PATH.as_posix()
    assert data["bind_is_loopback"] is True and data["mode"] == "shared"
    assert data["plans"]["anonymous"] == dict(DEFAULT_PLANS["anonymous"])
    assert "t" * 40 not in out and "k" * 40 not in out  # secrets never reach the output


def test_a_bad_configuration_is_reported_not_raised(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("no_such_setting: 1\n", encoding="utf-8")
    assert main(["--config", str(path), "config"]) == 2
    assert "no_such_setting" in capsys.readouterr().err
    assert main(["--config", str(tmp_path / "missing.yaml"), "config"]) == 2
    assert "configuration error" in capsys.readouterr().err


# ------------------------------------------------------------------ Build 2
# The in-process commands of contract 14.2. Each command builds its App through
# cli.build_app, which these tests replace with one on a MockTransport and a fake
# clock; the configuration still comes from the YAML file given with --config.

ZEBRA = "https://www.example.com/zebra-2005.html"
ZEBRA_HTML = (FIXTURES / "e2e_zebra_2005.html").read_bytes()
CAPTURE = "20050601000000"
QUESTION = "what did the council say about the crossings by the square"


def _closest(timestamp: str | None) -> dict[str, Any]:
    if timestamp is None:
        return {"url": ZEBRA, "archived_snapshots": {}}
    closest = {"status": "200", "available": True, "timestamp": timestamp,
               "url": f"http://web.archive.org/web/{timestamp}/{ZEBRA}"}  # fmt: skip
    return {"url": ZEBRA, "archived_snapshots": {"closest": closest}}


def _cdx_rows(url: str, stamps: list[tuple[str, str]]) -> list[list[str]]:
    header = ["urlkey", "timestamp", "original", "mimetype", "statuscode", "digest", "length"]
    key = "com,example)/" + url.split("/", 3)[-1]
    return [header, *[[key, ts, url, "text/html", "200", digest, "900"] for ts, digest in stamps]]


@dataclass
class Web:
    """The mock web of these tests: the Archive's three endpoints and a dead live site."""

    closest: str | None = CAPTURE
    cdx_status: int = 200
    cdx: list[list[str]] = field(
        default_factory=lambda: _cdx_rows(
            ZEBRA,
            [("20050101000000", "AAAA"), ("20050301000000", "BBBB"), ("20050601000000", "AAAA")],
        )
    )
    requests: list[httpx.Request] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == "archive.org" and path == "/wayback/available":
            return httpx.Response(200, json=_closest(self.closest))
        if host == "web.archive.org" and path.startswith("/cdx/search/cdx"):
            if self.cdx_status != 200:
                return httpx.Response(self.cdx_status, text="no")
            return httpx.Response(200, json=self.cdx)
        if host == "web.archive.org" and path == f"/web/{CAPTURE}id_/{ZEBRA}":
            return httpx.Response(200, content=ZEBRA_HTML, headers={"Content-Type": "text/html"})
        return httpx.Response(404, text="gone")

    def hosts(self) -> list[str]:
        return [request.url.host for request in self.requests]


@dataclass
class Cli:
    """Runs ``cli.main`` with a config file and the mock web; returns (exit status, envelope)."""

    config: Path
    web: Web
    capsys: pytest.CaptureFixture[str]
    last_out: str = ""

    def __call__(self, *argv: str) -> tuple[int, dict[str, Any]]:
        code = main(["--config", str(self.config), *argv])
        captured = self.capsys.readouterr()
        self.last_out = captured.out
        assert "Traceback" not in captured.err and "Traceback" not in captured.out
        return code, json.loads(captured.out)


@pytest.fixture
def cli_env(
    tmp_path: Path,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Cli:
    root = tmp_path / "offline"
    crawls = tmp_path / "crawls"
    crawls.mkdir()
    path = tmp_path / "pastsearch.yaml"
    path.write_text(
        f"archive_root: {root.as_posix()}\n"
        f"models_root: {(tmp_path / 'models').as_posix()}\n"
        f"external_warc_roots: [{crawls.as_posix()}]\n"
        "enable_arquivo: false\n"
        "enable_hn: false\n"
        "enable_commoncrawl: false\n",
        encoding="utf-8",
    )
    web = Web()

    def build(cfg: Config) -> App:
        server = FakeServer(clock, web)
        return App(cfg, httpx.MockTransport(server), clock=clock, sleep=clock.sleep,
                   wall_clock=clock)  # fmt: skip

    monkeypatch.setattr(cli, "build_app", build)
    return Cli(path, web, capsys)


def _open(cli_env: Cli, clock: FakeClock) -> App:
    """An App on the same data root as the commands, to look at what they stored."""
    return App(load_config(cli_env.config), httpx.MockTransport(FakeServer(clock, cli_env.web)),
               clock=clock, sleep=clock.sleep, wall_clock=clock)  # fmt: skip


def _store_zebra(cli_env: Cli, clock: FakeClock) -> int:
    with _open(cli_env, clock) as app:
        page = Page(url=ZEBRA, host="www.example.com", source="wayback",
                    capture_ts="2005-06-01T00:00:00Z", dateline="2005-05-10",
                    date_basis="dateline")  # fmt: skip
        text = "Two zebra crossings were painted beside the market square this spring."
        page_id, _ = app.store.add_page(page, text, raw=ZEBRA_HTML)
        return page_id


def test_config_shows_the_build2_settings(cli_env: Cli) -> None:
    code = main(["--config", str(cli_env.config), "config"])
    data = json.loads(cli_env.capsys.readouterr().out)
    assert code == 0
    assert data["daily_lane_requests"] == {"arquivo": 500, "hn": 500, "commoncrawl": 500,
                                           "ia_items": 100}  # fmt: skip
    assert data["agent_model"] == ""


def test_search_past_success_and_error(cli_env: Cli, clock: FakeClock) -> None:
    _store_zebra(cli_env, clock)
    code, env = cli_env("search-past", "zebra", "--from", "2005", "--to", "2005",
                        "--lane", "local", "--mode", "shared", "--limit", "5")  # fmt: skip
    assert code == 0 and env["ok"] is True
    assert [hit["url"] for hit in env["data"]["hits"]] == [ZEBRA]
    assert env["request"]["lanes"] == ["local"] and env["request"]["limit"] == 5
    assert cli_env.web.requests == []
    code, env = cli_env("search-past", "zebra")  # no window at all
    assert code == 1 and env["error"]["kind"] == "bad_request"
    code, env = cli_env("search-past", "zebra", "--from", "2005", "--lane", "nowhere")
    assert code == 1 and env["error"]["kind"] == "bad_request"


def test_search_success_and_error(cli_env: Cli, clock: FakeClock) -> None:
    page_id = _store_zebra(cli_env, clock)
    code, env = cli_env("search", "zebra crossings", "--mode", "local")
    assert code == 0 and env["data"]["hits"][0]["extra"]["page_id"] == page_id
    code, env = cli_env("search", "zebra", "--limit", "0")
    assert code == 1 and env["error"]["kind"] == "bad_request"
    assert cli_env.web.requests == []


def test_fetch_success_keeps_the_question_out_of_the_output(cli_env: Cli, clock: FakeClock) -> None:
    code, env = cli_env("fetch", ZEBRA, "--when", "2005-06-01", "--mode", "local",
                        "--question", QUESTION, "--max-chars", "120")  # fmt: skip
    assert code == 0 and env["ok"] is True
    assert env["data"]["fetched_via"] == "wayback" and env["data"]["truncated"] is True
    assert len(env["data"]["text"]) == 120 and env["data"]["label"] == "E"
    assert env["coverage"]["lanes"]["wayback"]["status"] == "searched"
    assert env["coverage"]["remote"]["used"] == 2
    assert QUESTION not in cli_env.last_out and "council" not in cli_env.last_out
    with _open(cli_env, clock) as app:
        assert [ask["question"] for ask in app.store.asks.recent()] == [QUESTION]


def test_fetch_errors_are_envelopes(cli_env: Cli, clock: FakeClock) -> None:
    cli_env.web.closest = None
    code, env = cli_env("fetch", ZEBRA, "--when", "2005-06-01")
    assert code == 1 and env["error"]["kind"] == "not_found"
    code, env = cli_env("fetch", "ftp://www.example.com/x")
    assert code == 1 and env["error"]["kind"] == "bad_request"
    with _open(cli_env, clock) as app:
        app.exclusions.add(ZEBRA)
    calls = len(cli_env.web.requests)
    code, env = cli_env("fetch", ZEBRA, "--when", "2005-06-01")
    assert code == 1 and env["error"]["kind"] == "excluded"
    assert len(cli_env.web.requests) == calls  # refused before any request


def test_history_by_url_and_by_answer(cli_env: Cli, clock: FakeClock) -> None:
    code, env = cli_env("history", ZEBRA, "--from", "2005", "--to", "2005")
    assert code == 0
    assert env["data"]["window"] == {"from": "2005-01-01", "to": "2005-12-31"}
    versions = env["data"]["versions"]
    assert [(v["digest"], v["captures"]) for v in versions] == [("AAAA", 2), ("BBBB", 1)]
    assert env["coverage"]["lanes"]["wayback"]["status"] == "searched"
    with _open(cli_env, clock) as app:
        answer = app.store.answers.put([ZEBRA], hit_ids=["habcdefghijklmnop"])
    calls = len(cli_env.web.requests)
    code, env = cli_env(
        "history",
        "--answer",
        answer,
        "--hit",
        "habcdefghijklmnop",
        "--from",
        "2005",
        "--to",
        "2005",
    )
    assert code == 0 and env["data"]["url"] == ZEBRA
    assert len(cli_env.web.requests) == calls  # the same CDX query: answered from the cache
    code, env = cli_env("history", "--answer", answer, "--hit", "hzzzzzzzzzzzzzzzz")
    assert code == 1 and env["error"] == {"kind": "not_found", "message": cli.NOT_IN_ANSWER,
                                          "retry_after_s": None}  # fmt: skip
    assert len(cli_env.web.requests) == calls  # no request for a hit outside the answer


def test_history_errors(cli_env: Cli) -> None:
    cli_env.web.cdx_status = 500
    code, env = cli_env("history", ZEBRA)
    assert code == 1 and env["error"]["kind"] == "internal"
    assert env["coverage"]["lanes"]["wayback"]["status"] == "error"
    for argv in (["history"], ["history", ZEBRA, "--answer", "a", "--hit", "h"],
                 ["history", "--answer", "a" * 27]):  # fmt: skip
        with pytest.raises(SystemExit) as stop:
            main(["--config", str(cli_env.config), *argv])
        assert stop.value.code == 2  # a usage error


def test_host_as_of_is_local_only(cli_env: Cli) -> None:
    code, env = cli_env("host-as-of", "www.example.com", "--from", "2005", "--to", "2005")
    assert code == 1 and env["error"]["kind"] == "forbidden_mode"
    assert cli_env.web.requests == []  # shared mode: not a single request
    code, env = cli_env("host-as-of", "www.example.com", "--from", "2005", "--to", "2005",
                        "--mode", "local", "--max-pages", "3")  # fmt: skip
    assert code == 0 and env["data"]["host"] == "www.example.com"
    assert len(env["data"]["captures"]) == 3 and env["data"]["complete"] is False
    assert cli_env.web.hosts() == ["web.archive.org"]
    code, env = cli_env("host-as-of", "www.example.com", "--mode", "local")  # no window
    assert code == 1 and env["error"]["kind"] == "bad_request"


def test_ingest_delicious_declares_its_input(cli_env: Cli, clock: FakeClock) -> None:
    code, env = cli_env("ingest-delicious", str(FIXTURES / "e2e_delicious.tsv"))
    assert code == 0 and env["data"]["rows_kept"] == 4
    with _open(cli_env, clock) as app:
        declared = app.store.inputs.get("delicious")
    assert declared is not None and declared["source_id"] == "delicious"
    code, env = cli_env("ingest-delicious", str(FIXTURES / "e2e_delicious.tsv"))
    assert code == 0  # declaring the same input again is a no-op
    code, env = cli_env("ingest-delicious", str(cli_env.config.parent / "missing.tsv"))
    assert code == 1 and env["error"]["kind"] == "bad_request"
    assert cli_env.web.requests == []


def test_ingest_warc_success_and_refusal(cli_env: Cli, clock: FakeClock) -> None:
    crawls = cli_env.config.parent / "crawls"
    shutil.copyfile(FIXTURES / "bulk_sample.arc.gz", crawls / "sample.arc.gz")
    code, env = cli_env("ingest-warc", str(crawls), "--input", "kites")  # not declared
    assert code == 1 and env["error"]["kind"] == "bad_request"
    code, env = cli_env("ingest-warc", str(crawls), "--input", "kites", "--source", "bulk",
                        "--licence", "CC0-1.0")  # fmt: skip
    assert code == 0 and env["data"]["pages_added"] == 1 and env["data"]["errors"] == []
    with _open(cli_env, clock) as app:
        assert app.store.find_capture("http://kites.example.net/") is not None
    assert cli_env.web.requests == []


def test_a_failed_start_is_an_envelope_not_a_trace(cli_env: Cli) -> None:
    text = cli_env.config.read_text(encoding="utf-8")
    missing = (cli_env.config.parent / "no-such-sources.json").as_posix()
    cli_env.config.write_text(text + f"sources_path: {missing}\n", encoding="utf-8")
    code, env = cli_env("search", "zebra")
    assert code == 1 and env["error"]["kind"] == "internal"
    assert "no-such-sources" not in cli_env.last_out  # an unexpected error's text is never shown


def test_no_command_passes_the_worker_flag() -> None:
    tree = ast.parse(Path(cli.__file__).read_text(encoding="utf-8"))
    keywords = [kw.arg for node in ast.walk(tree) if isinstance(node, ast.Call)
                for kw in node.keywords]  # fmt: skip
    assert "worker" not in keywords
    assert "fetch" in [
        node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")
        for node in ast.walk(tree)
    ]  # fmt: skip  (control: the parse saw calls)
