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


# ------------------------------------------------------ the side modules' commands
# Each is a thin wrapper: it builds the App, calls one side-module function with the
# install's exclusion ledger and prints an envelope. None of them sends a request.

DMOZ_DUMP = FIXTURES / "sources_dmoz_content.rdf.u8"
EXCLUDED = "http://excluded.example.com/private/a"


def _exclude(cli_env: Cli, clock: FakeClock, what: str) -> None:
    with _open(cli_env, clock) as app:
        app.exclusions.add(what, reason="operator")


def _evidence_urls(cli_env: Cli) -> set[str]:
    import duckdb

    root = load_config(cli_env.config).evidence_root
    files = sorted(path.as_posix() for path in root.rglob("*.parquet"))
    if not files:
        return set()
    with duckdb.connect() as con:
        rows = con.execute(
            "SELECT url FROM read_parquet($files::VARCHAR[], hive_partitioning = false)",
            {"files": files},
        ).fetchall()
    return {row[0] for row in rows}


def _usage_error(cli_env: Cli, *argv: str) -> None:
    with pytest.raises(SystemExit) as stop:
        main(["--config", str(cli_env.config), *argv])
    assert stop.value.code == 2
    cli_env.capsys.readouterr()


def test_ingest_dmoz_writes_evidence_and_skips_an_excluded_address(
    cli_env: Cli, clock: FakeClock
) -> None:
    code, env = cli_env("ingest-dmoz", str(DMOZ_DUMP), "--snapshot-date", "2005-03-01")
    assert code == 0 and env["data"]["source_id"] == "dmoz" and env["data"]["rows_written"] == 5
    assert env["request"] == {"tool": "ingest-dmoz", "snapshot_date": "2005-03-01"}
    root = load_config(cli_env.config).data_root
    assert all((root / name).is_file() for name in env["data"]["files"])
    urls = sorted(_evidence_urls(cli_env))
    assert len(urls) >= 2
    # The same dump again, with one of its addresses on the ledger: that row is not written.
    shutil.rmtree(root / "evidence")
    _exclude(cli_env, clock, urls[0])
    code, env = cli_env("ingest-dmoz", str(DMOZ_DUMP), "--snapshot-date", "2005-03-01")
    assert code == 0 and env["data"]["skipped"]["excluded"] >= 1
    assert urls[0] not in _evidence_urls(cli_env) and urls[1] in _evidence_urls(cli_env)
    assert cli_env.web.requests == []


def test_ingest_dmoz_errors_are_envelopes(cli_env: Cli) -> None:
    code, env = cli_env("ingest-dmoz", str(cli_env.config.parent / "missing.rdf.u8"))
    assert code == 1 and env["ok"] is False
    assert str(cli_env.config.parent) not in cli_env.last_out  # no path of the install is shown
    code, env = cli_env("ingest-dmoz", str(DMOZ_DUMP), "--snapshot-date", "not a day")
    assert code == 1 and env["error"]["kind"] == "bad_request"
    _usage_error(cli_env, "ingest-dmoz")


def test_ingest_wikipedia_keeps_the_held_out_articles_out(cli_env: Cli, tmp_path: Path) -> None:
    from tests.eval_helpers import HELD_OUT, write_toy_gold

    gold = write_toy_gold(tmp_path / "gold")
    code, env = cli_env("ingest-wikipedia", "citations",
                        str(FIXTURES / "sources_wiki_articles.jsonl"), "--gold", str(gold))  # fmt: skip
    assert code == 0 and env["data"]["source_id"] == "wikipedia"
    assert env["data"]["holdout_ids"] == 1 and env["data"]["skipped"]["holdout"] == 1
    assert env["request"] == {"tool": "ingest-wikipedia", "what": "citations", "wiki": "enwiki"}
    code, env = cli_env(
        "ingest-wikipedia", "links", str(FIXTURES / "sources_wiki_externallinks_new.sql"),
        "--page-sql", str(FIXTURES / "sources_wiki_page.sql"),
        "--dump-date", "2024-01-01", "--gold", str(gold),
    )  # fmt: skip
    assert code == 0 and env["data"]["skipped"]["holdout"] == 1
    assert env["data"]["extractor_version"].startswith("pastsearch-wiki-links/")
    assert env["request"]["dump_date"] == "2024-01-01"
    assert HELD_OUT.startswith("enwiki:") and cli_env.web.requests == []


def test_ingest_wikipedia_needs_the_gold_folder_and_reads_first_seen(
    cli_env: Cli, tmp_path: Path
) -> None:
    from tests.eval_helpers import write_toy_gold

    articles = str(FIXTURES / "sources_wiki_articles.jsonl")
    links = [str(FIXTURES / "sources_wiki_externallinks_new.sql"),
             "--page-sql", str(FIXTURES / "sources_wiki_page.sql")]  # fmt: skip
    # Without --gold the hold-out could not be kept: a usage error, nothing is read.
    _usage_error(cli_env, "ingest-wikipedia", "citations", articles)
    _usage_error(cli_env, "ingest-wikipedia", "links", *links, "--dump-date", "2024-01-01")
    _usage_error(cli_env, "ingest-wikipedia", "links", *links, "--gold", str(tmp_path))
    code, env = cli_env("ingest-wikipedia", "citations", articles,
                        "--gold", str(tmp_path / "no-such-gold"))  # fmt: skip
    assert code == 1 and env["error"]["kind"] == "bad_request"
    assert not load_config(cli_env.config).evidence_root.exists()
    gold = write_toy_gold(tmp_path / "gold")
    seen = tmp_path / "first_seen.jsonl"
    seen.write_text('{"page_id": 1, "url": "http://a.example.org/", "first_seen": "2010-01-01"}\n'
                    "\nnot json\n", encoding="utf-8")  # fmt: skip
    code, env = cli_env("ingest-wikipedia", "links", *links, "--dump-date", "2024-01-01",
                        "--first-seen", str(seen), "--gold", str(gold))  # fmt: skip
    assert code == 1 and env["error"]["kind"] == "bad_request"
    assert "line 3" in env["error"]["message"]
    seen.write_text('{"page_id": 1, "url": "http://a.example.org/", "first_seen": "2010-01-01"}\n',
                    encoding="utf-8")  # fmt: skip
    code, env = cli_env("ingest-wikipedia", "links", *links, "--dump-date", "2024-01-01",
                        "--first-seen", str(seen), "--gold", str(gold))  # fmt: skip
    assert code == 0 and env["data"]["rows_written"] >= 1


def test_topicindex_export_leaves_an_excluded_address_out(
    cli_env: Cli, clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pastsearch import joins

    code, _ = cli_env("ingest-dmoz", str(DMOZ_DUMP), "--snapshot-date", "2005-03-01")
    assert code == 0
    urls = sorted(_evidence_urls(cli_env))
    _exclude(cli_env, clock, urls[0])
    monkeypatch.setattr(joins, "git_commit", lambda: "c" * 40)
    out = tmp_path / "index"
    code, env = cli_env("topicindex", "export", str(out), "--profile", "public")
    assert code == 0
    manifest = env["data"]["manifest"]
    assert manifest["profile"] == "public" and manifest["git_commit"] == "c" * 40
    assert manifest["counts"]["dropped_excluded"] == 1
    assert manifest["counts"]["rows_written"] == len(urls) - 1
    written = b"".join(path.read_bytes() for path in out.rglob("*") if path.is_file())
    assert urls[0].encode() not in written and urls[1].encode() in written
    assert env["request"] == {"tool": "topicindex export", "profile": "public",
                              "publish_resolutions": False}  # fmt: skip
    # A folder that already holds an export is refused, as an envelope.
    code, env = cli_env("topicindex", "export", str(out))
    assert code == 1 and env["ok"] is False
    _usage_error(cli_env, "topicindex", "export", str(out), "--profile", "everything")
    assert cli_env.web.requests == []


def test_topicindex_lookup_prints_the_records_and_hides_an_excluded_one(
    cli_env: Cli, clock: FakeClock, tmp_path: Path
) -> None:
    from pastsearch.topicindex import cdxj

    rows = [
        {"urlkey": "com,example)/a", "capture_ts": "20050301000000", "url": "http://example.com/a"},
        {"urlkey": "com,example)/a", "capture_ts": "20090301000000", "url": "http://example.com/a"},
        {"urlkey": "com,example,excluded)/private/a", "capture_ts": "20050301000000",
         "url": EXCLUDED},
    ]  # fmt: skip
    cdxj.write_cdxj(rows, tmp_path / "idx")
    index = str(tmp_path / "idx" / "topicindex.idx")
    code, env = cli_env("topicindex", "lookup", index, "com,example)/a")
    assert code == 0 and env["data"]["urlkey"] == "com,example)/a"
    assert [record["timestamp"] for record in env["data"]["records"]] == [
        "20050301000000", "20090301000000"]  # fmt: skip
    assert env["data"]["records"][0]["fields"]["url"] == "http://example.com/a"
    code, env = cli_env("topicindex", "lookup", index, "com,example)/a",
                        "--from", "2009", "--to", "2009")  # fmt: skip
    assert [record["timestamp"] for record in env["data"]["records"]] == ["20090301000000"]
    assert env["request"]["window"] == {"from": "2009", "to": "2009"}
    key = "com,example,excluded)/private/a"
    code, env = cli_env("topicindex", "lookup", index, key)
    assert code == 0 and len(env["data"]["records"]) == 1
    _exclude(cli_env, clock, EXCLUDED)  # the index is older than the ledger now
    code, env = cli_env("topicindex", "lookup", index, key)
    assert code == 0 and env["data"]["records"] == []
    code, env = cli_env("topicindex", "lookup", str(tmp_path / "missing.idx"), key)
    assert code == 1 and env["ok"] is False
    assert cli_env.web.requests == []


def test_profile_check_says_why_a_profile_does_not_fit_the_mode(cli_env: Cli) -> None:
    code, env = cli_env("profile", "check")
    assert code == 0 and env["data"]["mode"] == "shared"
    profiles = env["data"]["profiles"]
    assert len(profiles) >= 3
    remote = profiles["remote-example"]
    assert remote["fits"] is False
    assert "remote_in_shared_mode" in [problem["code"] for problem in remote["problems"]]
    fitting = next(name for name, checked in profiles.items() if checked["fits"])
    assert profiles[fitting] == {"fits": True, "problems": []}
    code, env = cli_env("profile", "check", fitting)
    assert code == 0 and list(env["data"]["profiles"]) == [fitting]
    assert env["request"] == {"tool": "profile check", "profile_id": fitting, "mode": "shared"}
    code, env = cli_env("profile", "check", "no-such-profile")
    assert code == 1 and env["error"]["kind"] == "bad_request"
    assert cli_env.web.requests == []


def test_profile_check_reads_the_configured_folder_and_mode(cli_env: Cli, tmp_path: Path) -> None:
    from pastsearch.ai import profile as profile_module

    folder = tmp_path / "profiles"
    folder.mkdir()
    packaged = sorted(Path(profile_module.__file__).parent.glob("profiles/*.yaml"))
    for path in packaged:
        shutil.copyfile(path, folder / path.name)
    (folder / packaged[0].name).write_text("not: [a, profile", encoding="utf-8")
    code, env = cli_env("profile", "check")  # the packaged examples: the folder is not read yet
    assert code == 0
    text = cli_env.config.read_text(encoding="utf-8")
    cli_env.config.write_text(text + f"profiles_dir: {folder.as_posix()}\nmode: local\n",
                              encoding="utf-8")  # fmt: skip
    code, env = cli_env("profile", "check")  # a broken file in the configured folder
    assert code == 1 and env["ok"] is False
    shutil.copyfile(packaged[0], folder / packaged[0].name)
    code, env = cli_env("profile", "check", "remote-example")
    assert code == 0 and env["data"]["mode"] == "local"
    (checked,) = env["data"]["profiles"].values()
    codes = [problem["code"] for problem in checked["problems"]]
    assert "remote_in_shared_mode" not in codes and "remote_not_opted_in" in codes


def _pointer_file(tmp_path: Path, document: object) -> str:
    path = tmp_path / "pointers.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return str(path)


def test_cite_prints_citations_and_drops_an_excluded_pointer(
    cli_env: Cli, clock: FakeClock, tmp_path: Path
) -> None:
    pointers = [
        {"url": ZEBRA, "capture_ts": "2005-06-01T00:00:00Z", "title": "Zebra crossings"},
        {"url": EXCLUDED, "capture_ts": "20050601000000", "title": "A private page"},
    ]
    code, env = cli_env("cite", _pointer_file(tmp_path, pointers), "--format", "text",
                        "--accessed", "2026-01-02")  # fmt: skip
    assert code == 0 and env["data"]["pointers"] == 2 and env["data"]["excluded"] == 0
    assert "Zebra crossings" in env["data"]["text"] and "A private page" in env["data"]["text"]
    _exclude(cli_env, clock, EXCLUDED)
    for fmt in ("text", "bibtex", "csl"):
        code, env = cli_env("cite", _pointer_file(tmp_path, {"pointers": pointers}),
                            "--format", fmt)  # fmt: skip
        assert code == 0 and env["data"] == {**env["data"], "format": fmt, "pointers": 1,
                                             "excluded": 1}  # fmt: skip
        assert "excluded.example.com" not in cli_env.last_out
        assert "A private page" not in cli_env.last_out
    assert json.loads(env["data"]["text"])[0]["URL"].endswith(ZEBRA)
    assert cli_env.web.requests == []


def test_cite_errors(cli_env: Cli, tmp_path: Path) -> None:
    for document in ("just text", {"pointers": "none"}, [1, 2], [{"title": "no address"}],
                     [{"url": "ftp://example.com/a"}]):  # fmt: skip
        code, env = cli_env("cite", _pointer_file(tmp_path, document), "--format", "text")
        assert code == 1 and env["error"]["kind"] == "bad_request", document
    broken = tmp_path / "broken.json"
    broken.write_bytes(b"\xff\xfe not json {")
    code, env = cli_env("cite", str(broken), "--format", "text")
    assert code == 1 and env["error"]["message"] == cli.UNREADABLE_FILE
    code, env = cli_env("cite", str(tmp_path / "missing.json"), "--format", "text")
    assert code == 1 and env["error"]["message"] == cli.UNREADABLE_FILE
    assert str(tmp_path) not in cli_env.last_out
    code, env = cli_env("cite", _pointer_file(tmp_path, [{"url": ZEBRA}]), "--format", "text",
                        "--accessed", "the other day")  # fmt: skip
    assert code == 1 and env["error"]["kind"] == "bad_request"
    _usage_error(cli_env, "cite", str(broken))  # --format is required
    _usage_error(cli_env, "cite", str(broken), "--format", "docx")


def _trail_file(tmp_path: Path) -> str:
    from pastsearch import trailfile

    trail = trailfile.Trail(
        "Crossings",
        [
            trailfile.TrailPointer(url=ZEBRA, capture_ts="20050601000000", source_id="wayback",
                                   title="Zebra crossings", note="start here"),
            trailfile.TrailPointer(url=EXCLUDED, capture_ts="20050601000000",
                                   source_id="wayback"),
            trailfile.TrailPointer(url="http://kites.example.org/", source_id="delicious"),
        ],
        "2026-01-02T03:04:05Z",
    )  # fmt: skip
    path = tmp_path / "trail.json"
    path.write_text(trailfile.export_trail(trail, "json", True), encoding="utf-8")
    return str(path)


def test_trail_import_shows_what_the_mode_and_the_ledger_allow(
    cli_env: Cli, clock: FakeClock, tmp_path: Path
) -> None:
    path = _trail_file(tmp_path)
    code, env = cli_env("trail", "import", path, "--mode", "local")
    assert code == 0 and env["data"]["name"] == "Crossings"
    assert env["data"]["created_at"] == "2026-01-02T03:04:05Z"
    assert [p["url"] for p in env["data"]["pointers"]] == [ZEBRA, EXCLUDED,
                                                           "http://kites.example.org/"]  # fmt: skip
    assert env["data"]["hidden"] == 0 and env["data"]["skipped"] == []
    assert env["data"]["pointers"][0]["labels"] == []
    assert env["data"]["pointers"][0]["note"] is None  # a note in a file is never read back
    _exclude(cli_env, clock, EXCLUDED)
    code, env = cli_env("trail", "import", path, "--mode", "local")
    assert [p["url"] for p in env["data"]["pointers"]] == [ZEBRA, "http://kites.example.org/"]
    assert env["data"]["hidden"] == 1 and "excluded.example.com" not in cli_env.last_out
    # Shared mode also hides a pointer of a source that may not be served to others.
    code, env = cli_env("trail", "import", path)
    assert code == 0 and env["request"] == {"tool": "trail import", "mode": "shared"}
    assert [p["url"] for p in env["data"]["pointers"]] == [ZEBRA] and env["data"]["hidden"] == 2
    code, env = cli_env("trail", "import", str(tmp_path / "missing.json"))
    assert code == 1 and env["error"]["message"] == cli.UNREADABLE_FILE
    (tmp_path / "other.json").write_text('{"format": "something else"}', encoding="utf-8")
    code, env = cli_env("trail", "import", str(tmp_path / "other.json"))
    assert code == 1 and env["error"]["kind"] == "bad_request"
    assert cli_env.web.requests == []


def test_trail_export_writes_a_file_in_another_format(
    cli_env: Cli, clock: FakeClock, tmp_path: Path
) -> None:
    path = _trail_file(tmp_path)
    _exclude(cli_env, clock, EXCLUDED)
    code, env = cli_env("trail", "export", path, "--format", "markdown", "--mode", "local")
    assert code == 0 and env["data"]["pointers"] == 2 and env["data"]["hidden"] == 1
    assert env["data"]["text"].startswith("# Crossings")
    assert f"https://web.archive.org/web/20050601000000/{ZEBRA}" in env["data"]["text"]
    assert "excluded.example.com" not in cli_env.last_out
    code, env = cli_env("trail", "export", path, "--format", "csv", "--mode", "local")
    assert code == 0 and env["data"]["text"].splitlines()[0].startswith("url,")
    assert env["request"] == {"tool": "trail export", "mode": "local", "format": "csv"}
    for argv in (["trail", "export", "--format", "json"],
                 ["trail", "export", path, "--answer", "a", "--hit", "h", "--format", "json"],
                 ["trail", "export", "--answer", "a", "--format", "json"],
                 ["trail", "export", path], ["trail"], ["trail", "import"]):  # fmt: skip
        _usage_error(cli_env, *argv)


def test_trail_export_of_the_next_steps_of_one_hit(cli_env: Cli, clock: FakeClock) -> None:
    from pastsearch.lanes import hit_id_for

    other, third = "http://other.example.org/kites", EXCLUDED
    with _open(cli_env, clock) as app:
        page = Page(url=ZEBRA, host="www.example.com", source="wayback",
                    capture_ts="2005-06-01T00:00:00Z")  # fmt: skip
        app.store.add_page(page, "zebra crossings", raw=ZEBRA_HTML, outlinks=[other, third])
        hit = hit_id_for(page)
        answer = app.store.answers.put([ZEBRA, other, third], hit_ids=[hit, None, None])
    args = ("trail", "export", "--answer", answer, "--hit", hit, "--name", "Next steps",
            "--format", "json", "--include-notes")  # fmt: skip
    code, env = cli_env(*args)
    assert code == 0 and env["data"]["pointers"] == 2 and env["data"]["hidden"] == 0
    document = json.loads(env["data"]["text"])
    assert document["name"] == "Next steps"
    assert sorted((p["url"], p["found_by"]) for p in document["pointers"]) == [
        (third, "outlink"), (other, "outlink")]  # fmt: skip
    assert env["request"]["answer"] == answer and env["request"]["hit"] == hit
    _exclude(cli_env, clock, EXCLUDED)
    code, env = cli_env(*args)
    assert code == 0 and [p["url"] for p in json.loads(env["data"]["text"])["pointers"]] == [other]
    code, env = cli_env("trail", "export", "--answer", answer, "--hit", "hzzzzzzzzzzzzzzzz",
                        "--format", "json")  # fmt: skip
    assert code == 1 and env["error"]["kind"] == "bad_request"
    assert cli_env.web.requests == []


def test_eval_is_forwarded_whole_and_builds_no_app(
    cli_env: Cli, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from pastsearch.eval import run as eval_run

    seen: list[list[str]] = []

    def fake_main(argv: list[str]) -> int:
        seen.append(list(argv))
        return 7

    def no_app(cfg: Config) -> App:
        raise AssertionError("eval must not build an App")

    monkeypatch.setattr(eval_run, "main", fake_main)
    monkeypatch.setattr(cli, "build_app", no_app)
    assert main(["eval", "score", "--run", "r.json", "--gold", "g", "--help"]) == 7
    assert main(["--config", str(cli_env.config), "eval", "report", "x"]) == 7
    assert main([f"--config={cli_env.config}", "eval"]) == 7
    assert seen == [["score", "--run", "r.json", "--gold", "g", "--help"], ["report", "x"], []]
    monkeypatch.undo()
    # The real entry point: bad arguments are its own usage error, status 2.
    assert main(["eval", "no-such-action"]) == 2
    assert main(["eval", "run"]) == 2
    capsys.readouterr()


def test_the_side_commands_are_listed_and_have_handlers() -> None:
    side = ("ingest-dmoz", "ingest-wikipedia", "topicindex", "profile", "cite", "trail", "eval")
    assert set(side) <= set(cli.COMMANDS)
    assert set(cli.COMMANDS) - {"eval", "config"} == set(cli._HANDLERS)
    help_text = cli._parser().format_help()
    for name in side:
        assert name in help_text
    # The two Archive-side jobs have no command here.
    assert "census" not in cli.COMMANDS and "extract-job" not in cli.COMMANDS
    source = Path(cli.__file__).read_text(encoding="utf-8")
    assert "topicindex.census" not in source.split('"""', 2)[2]
    assert "extract_job" not in source.split('"""', 2)[2]
