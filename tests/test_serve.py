"""The server entry point, pastsearch/serve.py (contract 14.1 and 14.3).

Everything runs in process with Starlette's TestClient, the stand-ins of
tests/trackc_standins.py and fake clocks; uvicorn is never started (a fake
``run_server`` receives its configuration). One test runs the assembly over
the real Build 2 functions of the clone with a transport that fails on any
request, and one runs ``python -m pastsearch.serve --check`` in a child
process (offline: --check never serves).
"""

from __future__ import annotations

import dataclasses
import io
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

# Until every module serve.py imports exists (other owners write them in parallel), skip.
for _needed in ("tools", "openapi", "httpsec", "api", "mcp_server", "openai_compat", "companion"):
    pytest.importorskip(f"pastsearch.{_needed}")
serve = pytest.importorskip("pastsearch.serve")
standins = pytest.importorskip("tests.trackc_standins")

import uvicorn  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from pastsearch import mode as modes  # noqa: E402
from pastsearch import openai_compat, tools  # noqa: E402
from pastsearch.config import TOKEN_ENV, Config  # noqa: E402
from pastsearch.httpsec import ServerSettings  # noqa: E402
from pastsearch.keys import KeyStore  # noqa: E402
from tests.helpers import FakeClock  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
OPERATOR_TOKEN = standins.OPERATOR_TOKEN
ZEBRA_URL = "https://www.example.com/zebra-2005.html"
MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
LIBRARY_LOGGERS = ("httpx", "httpcore", "fastmcp", "FastMCP", "mcp")


# --------------------------------------------------------------------- helpers


def _cfg(tmp_path: Path, **overrides: Any) -> Config:
    return Config(archive_root=tmp_path / "archive", models_root=tmp_path / "models", **overrides)


def _assemble(
    tmp_path: Path,
    *,
    plan: Any = None,
    settings: ServerSettings | None = None,
    environ: dict[str, str] | None = None,
    mode: str = "shared",
    **cfg_overrides: Any,
) -> tuple[Any, Any, Any]:
    """(assembly, standins, fake server) over make_app and make_keystore."""
    app, server = standins.make_app(tmp_path, mode=mode, **cfg_overrides)
    keystore = standins.make_keystore(tmp_path)
    fakes = standins.Standins(plan)
    assembly = serve.assemble(
        app.cfg,
        app=app,
        keystore=keystore,
        retrieval=fakes.retrieval(),
        settings=settings,
        environ={} if environ is None else environ,
    )
    return assembly, fakes, server


@pytest.fixture
def closing() -> Iterator[list[Any]]:
    """Assemblies a test built; each is closed afterwards (close is idempotent)."""
    built: list[Any] = []
    yield built
    for assembly in built:
        assembly.close()


def _mcp_tool_names(client: TestClient, headers: dict[str, str] | None = None) -> list[str]:
    extra = headers or {}
    init = client.post(
        "/mcp",
        headers={**MCP_HEADERS, **extra},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        },
    )
    assert init.status_code == 200, init.text
    version = init.json()["result"]["protocolVersion"]
    listed = client.post(
        "/mcp",
        headers={**MCP_HEADERS, **extra, "mcp-protocol-version": version},
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    assert listed.status_code == 200, listed.text
    return [tool["name"] for tool in listed.json()["result"]["tools"]]


def _wait_until(predicate: Callable[[], bool], what: str) -> None:
    """Wait (at most 10 s) for another thread to reach a state; the event never fires."""
    pause = threading.Event()
    for _ in range(2000):
        if predicate():
            return
        pause.wait(0.005)
    raise AssertionError(f"timed out waiting for {what}")


def _expected_shared_off() -> str:
    return (
        "  switched off: full page text (local mode only), host_as_of (local mode only), "
        "live web fetch (local mode only), Delicious and Hacker News lanes (licence; local mode "
        "only), frontier worker, CORS, model pastsearch-librarian"
    )


# ------------------------------------------------------------------- assemble


def test_assemble_serves_every_surface_and_the_lifespan_closes_the_app(
    tmp_path: Path, closing: list[Any]
) -> None:
    assembly, fakes, server = _assemble(tmp_path)
    closing.append(assembly)
    assert isinstance(assembly.runner, tools.ToolRunner)
    assert assembly.operator_token_set is False
    with TestClient(assembly.asgi) as client:
        health = client.get("/healthz")
        assert health.status_code == 200 and health.json()["ok"] is True
        page = client.get("/")
        assert page.status_code == 200
        assert "text/html" in page.headers["content-type"]
        coverage = client.get("/v1/coverage")
        assert coverage.status_code == 200 and coverage.json()["ok"] is True
        assert coverage.json()["data"]["mode"] == "shared"
        assert _mcp_tool_names(client) == list(tools.ToolRegistry().names("shared"))
        models = client.get("/v1/models")
        assert models.status_code == 200
        assert [m["id"] for m in models.json()["data"]] == [openai_compat.EXTRACTIVE_MODEL_ID]
        assert client.get("/v1/openapi.json").status_code == 200
        assert assembly.app.closed is False
    assert assembly.app.closed is True  # the lifespan's on_shutdown closed the assembly
    assert assembly.runner.closed is True
    assert assembly.closed is True
    assembly.close()  # again: harmless
    assert server.calls == 0


def test_assemble_applies_wrappers_in_order_and_passes_the_lifespan_through(
    tmp_path: Path, closing: list[Any]
) -> None:
    seen: list[tuple[str, str]] = []

    def wrapper(label: str) -> Callable[[Any], Any]:
        def wrap(inner: Any) -> Any:
            async def app(scope: Any, receive: Any, send: Any) -> None:
                seen.append((label, scope["type"]))
                await inner(scope, receive, send)

            return app

        return wrap

    app, _ = standins.make_app(tmp_path)
    assembly = serve.assemble(
        app.cfg,
        app=app,
        keystore=standins.make_keystore(tmp_path),
        retrieval=standins.Standins().retrieval(),
        wrappers=[wrapper("inner"), wrapper("outer")],
        environ={},
    )
    closing.append(assembly)
    with TestClient(assembly.asgi) as client:
        assert client.get("/healthz").status_code == 200
    assert seen[0] == ("outer", "lifespan") and seen[1] == ("inner", "lifespan")
    assert ("outer", "http") in seen and ("inner", "http") in seen
    assert assembly.app.closed is True


def test_assemble_builds_its_own_app_and_keystore_and_reads_only_the_token(
    tmp_path: Path, closing: list[Any]
) -> None:
    cfg = _cfg(tmp_path, mode="local")
    assembly = serve.assemble(
        cfg,
        retrieval=standins.Standins().retrieval(),
        environ={TOKEN_ENV: f"  {OPERATOR_TOKEN}  ", "PASTSEARCH_MODE": "shared"},
    )
    closing.append(assembly)
    assert assembly.operator_token_set is True
    assert assembly.cfg.mode == "local"  # environ is read for the token only
    assert assembly.keystore.path == cfg.keys_db_path
    assert assembly.keystore.authenticate(OPERATOR_TOKEN) is not None
    assert assembly.settings == ServerSettings.from_config(cfg)
    assert assembly.models.get(openai_compat.EXTRACTIVE_MODEL_ID, "local") is not None
    assembly.close()
    assert assembly.app.closed is True


def test_a_failed_assembly_closes_what_it_opened_and_leaves_a_given_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[Any] = []
    real_app, real_keystore = serve.App, serve.KeyStore

    def recording_app(*args: Any, **kwargs: Any) -> Any:
        opened.append(real_app(*args, **kwargs))
        return opened[-1]

    def recording_keystore(*args: Any, **kwargs: Any) -> Any:
        opened.append(real_keystore(*args, **kwargs))
        return opened[-1]

    def broken_build_app(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("the root app could not be built")

    monkeypatch.setattr(serve, "App", recording_app)
    monkeypatch.setattr(serve, "KeyStore", recording_keystore)
    monkeypatch.setattr(serve.api, "build_app", broken_build_app)
    with pytest.raises(RuntimeError):
        serve.assemble(_cfg(tmp_path), retrieval=standins.Standins().retrieval(), environ={})
    app, keystore = opened
    assert app.closed is True
    with pytest.raises(sqlite3.ProgrammingError):  # the database was closed
        keystore.list_tokens()

    given, _ = standins.make_app(tmp_path / "given")
    try:
        with pytest.raises(RuntimeError):
            serve.assemble(
                given.cfg,
                app=given,
                keystore=standins.make_keystore(tmp_path / "given"),
                retrieval=standins.Standins().retrieval(),
                environ={},
            )
        assert given.closed is False  # the caller's to close
    finally:
        given.close()


def test_assemble_refuses_a_short_operator_token_without_echoing_it(tmp_path: Path) -> None:
    short = "short-token-quartz"
    with pytest.raises(ValueError) as caught:
        serve.assemble(_cfg(tmp_path), environ={TOKEN_ENV: short})
    assert short not in str(caught.value)


# ------------------------------------------------- the runner settings reach it


def test_caller_concurrency_from_settings_refuses_a_second_call_of_one_caller(
    tmp_path: Path, closing: list[Any]
) -> None:
    gate_open = threading.Event()
    assembly, fakes, _ = _assemble(
        tmp_path,
        plan=standins.Plan(block=gate_open),
        settings=ServerSettings(caller_concurrency=1),
    )
    closing.append(assembly)
    results: list[Any] = []
    with TestClient(assembly.asgi) as client:
        first = threading.Thread(
            target=lambda: results.append(client.get("/v1/search?query=zebra"))
        )
        first.start()
        try:
            _wait_until(lambda: len(fakes.calls) >= 1, "the first call to start")
            second = client.get("/v1/search?query=zebra")
            assert second.status_code == 429
            assert second.json()["error"]["message"] == tools.CALLER_BUSY_MESSAGE
            assert second.headers["retry-after"] == "1"
        finally:
            gate_open.set()
            first.join(10)
    assert results[0].status_code == 200
    assert fakes.names().count("search") == 1


def test_queue_max_from_settings_refuses_another_caller_when_full(
    tmp_path: Path, closing: list[Any]
) -> None:
    gate_open = threading.Event()
    assembly, fakes, _ = _assemble(
        tmp_path,
        plan=standins.Plan(block=gate_open),
        settings=ServerSettings(queue_max=1),
    )
    closing.append(assembly)
    results: list[Any] = []
    with TestClient(assembly.asgi) as client:
        other = TestClient(assembly.asgi, client=("198.51.100.7", 50000))
        first = threading.Thread(
            target=lambda: results.append(client.get("/v1/search?query=zebra"))
        )
        first.start()
        try:
            _wait_until(lambda: len(fakes.calls) >= 1, "the first call to start")
            refused = other.get("/v1/search?query=zebra")
            assert refused.status_code == 429
            assert refused.json()["error"]["message"] == tools.BUSY_MESSAGE
        finally:
            gate_open.set()
            first.join(10)
    assert results[0].status_code == 200


def test_caller_upstream_per_day_from_settings_refuses_the_third_fetch(
    tmp_path: Path, closing: list[Any]
) -> None:
    assembly, fakes, server = _assemble(
        tmp_path,
        plan=standins.Plan(archive_requests=3),
        settings=ServerSettings(caller_upstream_per_day=5),
    )
    closing.append(assembly)
    with TestClient(assembly.asgi) as client:
        for _ in range(2):
            ok = client.get("/v1/fetch", params={"url": ZEBRA_URL})
            assert ok.status_code == 200, ok.text
        sent = server.calls
        assert sent == 8  # availability plus three replay requests, twice
        refused = client.get("/v1/fetch", params={"url": ZEBRA_URL})
        assert refused.status_code == 429
        assert refused.json()["error"]["message"] == tools.CALLER_UPSTREAM_MESSAGE
        assert int(refused.headers["retry-after"]) >= 1
        assert server.calls == sent
        assert client.get("/v1/search?query=zebra").status_code == 200  # local tools still answer
    assert fakes.names().count("fetch") == 2


# ---------------------------------------------------------- banner and checks


def test_the_banner_of_a_default_shared_config_exactly(tmp_path: Path, closing: list[Any]) -> None:
    assembly, _, _ = _assemble(tmp_path, environ={TOKEN_ENV: OPERATOR_TOKEN})
    closing.append(assembly)
    url = "http://127.0.0.1:8000/"
    assert serve.banner(assembly) == [
        f"pastsearch {serve.__version__}: serving {url} in shared mode",
        f"  companion {url}   API {url}v1/   OpenAPI {url}v1/openapi.json   MCP {url}mcp   "
        f"OpenAI-compatible {url}v1/chat/completions",
        _expected_shared_off(),
        "  tokens: operator token set, 0 issued token(s) live; require_token off",
        serve.QUESTIONS_KEPT_LINE.format(days=30),
    ]
    assert "30 day(s)" in serve.banner(assembly)[-1]
    standins.issue_token(assembly.keystore)
    revoked = standins.issue_token(assembly.keystore)
    assert assembly.keystore.revoke(assembly.keystore.authenticate(revoked).id)
    lines = serve.banner(assembly, ["demo: invented"])
    assert "operator token set, 1 issued token(s) live" in lines[3]
    assert lines[-1] == "  demo: invented"
    assert not any(OPERATOR_TOKEN in line or revoked in line for line in lines)


def test_the_banner_says_when_questions_are_not_stored(tmp_path: Path, closing: list[Any]) -> None:
    assembly, _, _ = _assemble(tmp_path, asks_retention_days=0)
    closing.append(assembly)
    lines = serve.banner(assembly)
    assert serve.QUESTIONS_OFF_LINE in lines
    assert not any("day(s)" in line for line in lines)
    assert "operator token not set" in lines[3]
    assert serve.LOCAL_MODE_LINE not in lines


def test_a_local_config_adds_the_local_mode_line_and_its_switched_off_list(
    tmp_path: Path, closing: list[Any]
) -> None:
    secret = OPERATOR_TOKEN
    assembly, _, _ = _assemble(
        tmp_path,
        mode="local",
        enable_hn=False,
        worker_enabled=True,
        environ={TOKEN_ENV: secret},
    )
    closing.append(assembly)
    assert serve.switched_off(assembly.cfg, assembly.settings, assembly.models) == [
        "Hacker News lane (configuration)",
        "CORS",
        "model pastsearch-librarian",
    ]
    lines = serve.banner(assembly)
    assert lines[0].endswith("in local mode")
    assert lines[2] == (
        "  switched off: Hacker News lane (configuration), CORS, model pastsearch-librarian"
    )
    # A token is configured, so mode.request_mode gives local mode to the operator's token only.
    assert assembly.keystore.tokens_configured() is True
    assert lines[-1] == serve.LOCAL_MODE_TOKEN_LINE
    assert serve.LOCAL_MODE_LINE not in lines
    assert not any(secret in line for line in lines)


def test_a_local_config_without_any_token_warns_that_loopback_is_the_operator(
    tmp_path: Path, closing: list[Any]
) -> None:
    app, _ = standins.make_app(tmp_path, mode="local")
    assembly = serve.assemble(
        app.cfg,
        app=app,
        keystore=standins.make_keystore(tmp_path, operator_token=None),
        retrieval=standins.Standins().retrieval(),
        environ={},
    )
    closing.append(assembly)
    lines = serve.banner(assembly)
    assert lines[-1] == serve.LOCAL_MODE_LINE
    assert serve.LOCAL_MODE_TOKEN_LINE not in lines
    # The line tells the truth: a loopback request with no token is served in local mode ...
    with TestClient(
        assembly.asgi, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)
    ) as client:
        assert client.get("/v1/coverage").json()["data"]["mode"] == "local"
        # ... and once a token is issued, the same request is shared and the line changes.
        standins.issue_token(assembly.keystore)
        assert client.get("/v1/coverage").json()["data"]["mode"] == "shared"
        assert serve.banner(assembly)[-1] == serve.LOCAL_MODE_TOKEN_LINE


def test_switched_off_lists_each_disabled_part_in_order(tmp_path: Path) -> None:
    cfg = _cfg(
        tmp_path,
        enable_arquivo=False,
        enable_hn=False,
        enable_delicious=False,
        enable_commoncrawl=False,
    )
    settings = ServerSettings(cors_origins=("https://site.example.com",))
    models = openai_compat.ModelRegistry()  # no model at all
    assert serve.switched_off(cfg, settings, models)[4:] == [
        "Arquivo.pt lane (configuration)",
        "Hacker News lane (configuration)",
        "Delicious lane (configuration)",
        "Common Crawl fetch step (configuration)",
        "frontier worker",
        "model pastsearch-extractive",
        "model pastsearch-librarian",
    ]
    local = dataclasses.replace(cfg, mode="local", worker_enabled=True)
    served = openai_compat.default_models(ServerSettings())
    served.register(
        openai_compat.ChatModel(
            openai_compat.LIBRARIAN_MODEL_ID,
            frozenset({"local"}),
            answer=openai_compat.extractive_answerer,
        )
    )
    assert serve.switched_off(local, settings, served) == [
        "Arquivo.pt lane (configuration)",
        "Hacker News lane (configuration)",
        "Delicious lane (configuration)",
        "Common Crawl fetch step (configuration)",
    ]


def test_an_ipv6_bind_is_bracketed_in_the_banner_and_bare_for_uvicorn(
    tmp_path: Path, closing: list[Any]
) -> None:
    assembly, _, _ = _assemble(tmp_path, bind_host="::1", bind_port=8123)
    closing.append(assembly)
    assert serve.banner(assembly)[0].endswith("serving http://[::1]:8123/ in shared mode")
    assert serve.uvicorn_config(assembly).host == "::1"
    bracketed = dataclasses.replace(assembly.cfg, bind_host="[::1]")
    assembly.cfg = bracketed
    assert "http://[::1]:8123/" in serve.banner(assembly)[0]
    assert serve.uvicorn_config(assembly).host == "::1"


def test_startup_problems_is_mode_check_startup(tmp_path: Path) -> None:
    public = _cfg(tmp_path, bind_host="0.0.0.0", mode="local")
    with standins.make_keystore(tmp_path, operator_token=None) as keystore:
        assert serve.startup_problems(public, keystore) == [
            modes.PUBLIC_BIND_PROBLEM,
            modes.LOCAL_BIND_PROBLEM,
        ]
        assert serve.startup_problems(_cfg(tmp_path), keystore) == []
        standins.issue_token(keystore)
        assert serve.startup_problems(public, keystore) == []  # an issued token counts


# ------------------------------------------------------------- serve_assembly


def test_serve_assembly_quiets_the_library_loggers_before_running(
    tmp_path: Path, closing: list[Any]
) -> None:
    assembly, _, _ = _assemble(tmp_path)
    closing.append(assembly)
    root = logging.getLogger()
    saved = {name: logging.getLogger(name).level for name in LIBRARY_LOGGERS}
    saved_root = root.level
    seen: list[int] = []
    try:
        root.setLevel(logging.DEBUG)
        for name in LIBRARY_LOGGERS:
            logging.getLogger(name).setLevel(logging.NOTSET)
        assert logging.getLogger("httpx").getEffectiveLevel() == logging.DEBUG

        def fake_run(config: uvicorn.Config) -> None:
            seen.append(logging.getLogger("httpx").getEffectiveLevel())

        out = io.StringIO()
        assert serve.serve_assembly(assembly, out=out, err=io.StringIO(), run_server=fake_run) == 0
        assert seen and seen[0] >= logging.WARNING
        for name in LIBRARY_LOGGERS:
            assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING
        assert out.getvalue().splitlines() == serve.banner(assembly)
    finally:
        root.setLevel(saved_root)
        for name, level in saved.items():
            logging.getLogger(name).setLevel(level)
    assert assembly.app.closed is False  # serve_assembly leaves closing to its caller


def test_check_only_prints_the_banner_and_never_runs_the_server(
    tmp_path: Path, closing: list[Any]
) -> None:
    assembly, _, _ = _assemble(tmp_path)
    closing.append(assembly)
    ran: list[Any] = []
    out = io.StringIO()
    code = serve.serve_assembly(
        assembly, check_only=True, out=out, err=io.StringIO(), run_server=ran.append
    )
    assert code == 0 and ran == []
    assert out.getvalue().splitlines()[0].startswith("pastsearch ")


# ---------------------------------------------------------------------- serve


def test_serve_check_only_on_a_loopback_config_returns_0(tmp_path: Path) -> None:
    out, err, ran = io.StringIO(), io.StringIO(), []
    code = serve.serve(
        _cfg(tmp_path), check_only=True, out=out, err=err, run_server=ran.append, environ={}
    )
    assert code == 0, err.getvalue()
    assert out.getvalue().startswith(
        f"pastsearch {serve.__version__}: serving http://127.0.0.1:8000/ in shared mode"
    )
    assert err.getvalue() == "" and ran == []


def test_serve_refuses_a_public_bind_without_a_token(tmp_path: Path) -> None:
    out, err, ran = io.StringIO(), io.StringIO(), []
    code = serve.serve(
        _cfg(tmp_path),
        host="0.0.0.0",
        mode="local",
        check_only=True,
        out=out,
        err=err,
        run_server=ran.append,
        environ={},
    )
    assert code == 2
    assert err.getvalue().splitlines() == [
        f"pastsearch: cannot start: {modes.PUBLIC_BIND_PROBLEM}",
        f"pastsearch: cannot start: {modes.LOCAL_BIND_PROBLEM}",
        serve.BIND_HINT,
    ]
    assert out.getvalue() == "" and ran == []
    code = serve.serve(
        _cfg(tmp_path),
        host="0.0.0.0",
        out=out,
        err=io.StringIO(),
        run_server=ran.append,
        environ={},
    )
    assert code == 2 and ran == []  # not only with check_only


def test_serve_starts_a_public_bind_with_a_token_and_never_prints_it(tmp_path: Path) -> None:
    out, err, ran = io.StringIO(), io.StringIO(), []
    code = serve.serve(
        _cfg(tmp_path),
        host="0.0.0.0",
        check_only=True,
        out=out,
        err=err,
        run_server=ran.append,
        environ={TOKEN_ENV: OPERATOR_TOKEN},
    )
    assert code == 0, err.getvalue()
    assert "operator token set" in out.getvalue()
    assert OPERATOR_TOKEN not in out.getvalue() + err.getvalue()


def test_serve_refuses_require_token_with_no_token_without_the_bind_hint(tmp_path: Path) -> None:
    err = io.StringIO()
    code = serve.serve(
        _cfg(tmp_path, require_token=True),
        check_only=True,
        out=io.StringIO(),
        err=err,
        environ={},
    )
    assert code == 2
    assert err.getvalue().splitlines() == [
        f"pastsearch: cannot start: {modes.REQUIRE_TOKEN_PROBLEM}"
    ]


def test_serve_hands_uvicorn_the_configuration_of_14_1_and_closes_afterwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[Any] = []
    real_assemble = serve.assemble

    def recording_assemble(*args: Any, **kwargs: Any) -> Any:
        built.append(real_assemble(*args, **kwargs))
        return built[-1]

    monkeypatch.setattr(serve, "assemble", recording_assemble)
    received: list[uvicorn.Config] = []

    def fake_run(config: uvicorn.Config) -> None:
        received.append(config)
        assert built[0].closed is False
        probe = TestClient(config.app)  # the assembled app, without its lifespan
        assert probe.get("/healthz").status_code == 200

    code = serve.serve(
        _cfg(tmp_path, bind_port=8123),
        out=io.StringIO(),
        err=io.StringIO(),
        run_server=fake_run,
        environ={},
    )
    assert code == 0
    (config,) = received
    settings = ServerSettings.from_config(built[0].cfg)
    assert config.app is built[0].asgi
    assert config.host == "127.0.0.1"
    assert config.port == 8123
    assert config.proxy_headers is True
    assert config.forwarded_allow_ips == list(settings.trusted_proxies) == ["127.0.0.1"]
    assert config.access_log is False
    assert config.lifespan == "on"
    assert config.server_header is False
    assert config.date_header is True
    assert config.limit_concurrency == settings.connection_max == 200
    assert config.timeout_keep_alive == 5
    assert config.timeout_graceful_shutdown == 30
    assert built[0].closed is True and built[0].app.closed is True


def test_serve_closes_the_assembly_when_the_server_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[Any] = []
    real_assemble = serve.assemble
    monkeypatch.setattr(
        serve, "assemble", lambda *a, **k: built.append(real_assemble(*a, **k)) or built[-1]
    )

    def failing_run(config: uvicorn.Config) -> None:
        raise OSError("address already in use")

    with pytest.raises(OSError):
        serve.serve(_cfg(tmp_path), out=io.StringIO(), run_server=failing_run, environ={})
    assert built[0].app.closed is True


def test_serve_reports_a_config_error_and_shows_only_the_type_of_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text("mode: shared\nno_such_key: 1\n", encoding="utf-8")
    err = io.StringIO()
    code = serve.serve(out=io.StringIO(), err=err, environ={"PASTSEARCH_CONFIG": str(yaml_path)})
    assert code == 2
    assert err.getvalue().startswith("pastsearch: cannot start: ")
    assert "unknown configuration key(s): no_such_key" in err.getvalue()

    err = io.StringIO()
    code = serve.serve(_cfg(tmp_path), mode="sideways", out=io.StringIO(), err=err, environ={})
    assert code == 2 and "mode must be one of" in err.getvalue()

    def exploding_app(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("secret")

    monkeypatch.setattr(serve, "App", exploding_app)
    out, err = io.StringIO(), io.StringIO()
    code = serve.serve(_cfg(tmp_path), out=out, err=err, environ={})
    assert code == 2
    assert err.getvalue() == "pastsearch: cannot start: RuntimeError\n"
    assert "secret" not in out.getvalue() + err.getvalue()


def test_serve_reports_a_missing_config_file(tmp_path: Path) -> None:
    err = io.StringIO()
    missing = tmp_path / "nowhere.yaml"
    code = serve.serve(out=io.StringIO(), err=err, environ={"PASTSEARCH_CONFIG": str(missing)})
    assert code == 2 and err.getvalue().startswith("pastsearch: cannot start: ")


# ------------------------------------------------------------- token helpers


def test_token_helpers_create_list_authenticate_meter_and_revoke(
    tmp_path: Path, closing: list[Any]
) -> None:
    cfg = _cfg(tmp_path)
    created = serve.token_create(cfg, "front end", "research")
    assert sorted(created) == ["created_at", "id", "label", "plan", "token"]
    token = created["token"]
    assert created["id"] >= 1 and created["label"] == "front end"
    assert created["plan"] == "research" and len(token) >= 43

    listed = serve.token_list(cfg)
    assert listed == [
        {
            "id": created["id"],
            "label": "front end",
            "plan": "research",
            "created_at": created["created_at"],
            "revoked": False,
        }
    ]
    assert token not in json.dumps(listed) and token not in repr(listed)
    with serve.open_keystore(cfg) as keystore:
        info = keystore.authenticate(token)
        assert info is not None and info.id == created["id"]
        assert keystore.path == cfg.keys_db_path

    # A metered call through the assembled server, then the month's usage report.
    app, _ = standins.make_app(tmp_path / "srv")
    keystore = KeyStore(cfg.keys_db_path, cfg.plans, clock=FakeClock(), routes=tools.route_names())
    assembly = serve.assemble(
        app.cfg, app=app, keystore=keystore, retrieval=standins.Standins().retrieval(), environ={}
    )
    closing.append(assembly)
    with TestClient(assembly.asgi) as client:
        answer = client.get("/v1/search?query=zebra", headers={"Authorization": f"Bearer {token}"})
        assert answer.status_code == 200
    rows = serve.token_usage(cfg, "2026-03")
    assert [(r["token_id"], r["route"], r["calls"]) for r in rows] == [
        (created["id"], "/v1/search", 1)
    ]
    assert rows[0]["results"] == len(answer.json()["data"]["hits"])
    assert token not in json.dumps(rows)

    assert serve.token_revoke(cfg, created["id"]) is True
    assert serve.token_revoke(cfg, created["id"]) is False
    assert serve.token_revoke(cfg, 0) is False
    assert serve.token_list(cfg)[0]["revoked"] is True
    with serve.open_keystore(cfg) as keystore:
        assert keystore.authenticate(token) is None


@pytest.mark.parametrize(
    ("call", "args"),
    [
        (serve.token_create, ("", "free")),
        (serve.token_create, ("ok", "operator")),
        (serve.token_create, ("ok", "anonymous")),
        (serve.token_create, ("ok", "no-such-plan")),
        (serve.token_revoke, ("1",)),
        (serve.token_usage, ("2026-13",)),
        (serve.token_usage, ("March",)),
    ],
)
def test_token_helpers_refuse_bad_input(tmp_path: Path, call: Any, args: tuple[Any, ...]) -> None:
    with pytest.raises(ValueError):
        call(_cfg(tmp_path), *args)
    assert serve.token_list(_cfg(tmp_path)) == []


# ----------------------------------------------------------------------- main


def test_main_parses_and_checks_a_loopback_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in list(os.environ):
        if name.upper().startswith("PASTSEARCH_"):
            monkeypatch.delenv(name)  # the operator's own settings and token stay out of it
    monkeypatch.setenv("PASTSEARCH_ARCHIVE_ROOT", str(tmp_path / "archive"))
    monkeypatch.setenv("PASTSEARCH_MODELS_ROOT", str(tmp_path / "models"))
    assert serve.main(["--check"]) == 0
    assert "serving http://127.0.0.1:8000/ in shared mode" in capsys.readouterr().out
    assert serve.main(["--check", "--port", "8124", "--mode", "local"]) == 0
    printed = capsys.readouterr().out
    assert "serving http://127.0.0.1:8124/ in local mode" in printed
    assert serve.LOCAL_MODE_LINE in printed.splitlines()
    assert serve.main(["--check", "--host", "0.0.0.0"]) == 2
    assert modes.PUBLIC_BIND_PROBLEM in capsys.readouterr().err
    with pytest.raises(SystemExit) as caught:
        serve.main(["--mode", "sideways"])
    assert caught.value.code == 2


def test_python_dash_m_pastsearch_serve_checks_and_refuses(tmp_path: Path) -> None:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith("PASTSEARCH_")
        and k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
    }
    env["PASTSEARCH_ARCHIVE_ROOT"] = str(tmp_path / "archive")
    env["PASTSEARCH_MODELS_ROOT"] = str(tmp_path / "models")
    command = [sys.executable, "-m", "pastsearch.serve"]
    ok = subprocess.run(
        [*command, "--check"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120
    )
    assert ok.returncode == 0, ok.stderr
    assert "in shared mode" in ok.stdout
    refused = subprocess.run(
        [*command, "--host", "0.0.0.0", "--check"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert refused.returncode == 2
    assert f"pastsearch: cannot start: {modes.PUBLIC_BIND_PROBLEM}" in refused.stderr
    assert serve.BIND_HINT in refused.stderr


# ------------------------------------------------- the real Build 2 functions


def test_the_assembly_over_the_real_build2_functions_answers_with_no_network(
    tmp_path: Path, closing: list[Any]
) -> None:
    """retrieval None binds tools.BUILD2: the clone's own search, timeline and answer code."""
    app, server = standins.make_app(tmp_path)
    assembly = serve.assemble(
        app.cfg, app=app, keystore=standins.make_keystore(tmp_path), environ={}
    )
    closing.append(assembly)
    assert assembly.runner.retrieval is tools.BUILD2
    with TestClient(assembly.asgi) as client:
        coverage = client.get("/v1/coverage")
        assert coverage.status_code == 200, coverage.text
        assert coverage.json()["ok"] is True
        assert coverage.json()["data"]["mode"] == "shared"
        found = client.get("/v1/search", params={"query": "zebra crossings"})
        assert found.status_code == 200, found.text
        assert found.json()["ok"] is True and found.json()["data"]["hits"] == []
        line = client.get(
            "/v1/timeline", params={"query": "zebra", "date_from": "2004", "date_to": "2006"}
        )
        assert line.status_code == 200, line.text
        assert line.json()["ok"] is True
        answer = client.post(
            "/v1/answer_past",
            json={"question": "zebra crossings", "date_from": "2004", "date_to": "2006"},
        )
        assert answer.status_code == 200, answer.text
        assert answer.json()["ok"] is True
        version = client.get("/v1/tombstones/version")
        assert version.json()["data"]["version"] == app.exclusions.version()
        assert _mcp_tool_names(client) == list(tools.ToolRegistry().names("shared"))
    assert server.calls == 0
    assert app.closed is True


SEEDED = {
    ZEBRA_URL: (
        "2005-05-10",
        "The new zebra crossings went in on Monday and the school traffic changed at once. "
        "Parents said the walk to the gate felt calmer than it had all year.",
    ),
    "https://news.example.org/2005/market-crossings.html": (
        "2005-03-02",
        "Council minutes: two more zebra crossings were approved near the market, "
        "to be painted before the summer fair.",
    ),
}
CAPTURE_14 = "20050601000000"
WINDOW = {"date_from": "2005", "date_to": "2005"}
PROXIED = {"X-Forwarded-For": "203.0.113.9"}


def _no_network(request: Any) -> Any:
    raise AssertionError("the serving layer sent a request")


def test_every_surface_of_the_assembly_over_the_real_functions_and_a_seeded_store(
    tmp_path: Path, closing: list[Any]
) -> None:
    """The whole assembly (HTTP, MCP, chat) on tools.BUILD2 over a temporary store, no network.

    A local-mode install with no token configured: the loopback client is the operator (local),
    the same client with a forwarding header is shared.
    """
    from pastsearch.models import Page

    app, server = standins.make_app(
        tmp_path,
        mode="local",
        respond=_no_network,
        enable_arquivo=False,
        enable_hn=False,
        enable_commoncrawl=False,
        check_dead_limit=0,
    )
    for url, (dateline, text) in SEEDED.items():
        page = Page(
            url=url,
            host="",
            title="Zebra crossings",
            source="wayback",
            capture_ts="2005-06-01T00:00:00Z",
            dateline=dateline,
            replay_url=f"https://web.archive.org/web/{CAPTURE_14}/{url}",
        )
        assert app.store.add_page(page, text)[1] is True
    assembly = serve.assemble(
        app.cfg,
        app=app,
        keystore=standins.make_keystore(tmp_path, operator_token=None),
        environ={},
    )
    closing.append(assembly)
    assert assembly.runner.retrieval is tools.BUILD2
    first_text = SEEDED[ZEBRA_URL][1]

    def data(response: Any) -> dict[str, Any]:
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is True, body["error"]
        return body["data"]

    with TestClient(
        assembly.asgi, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)
    ) as client:
        assert data(client.get("/v1/coverage"))["mode"] == "local"
        assert data(client.get("/v1/coverage", headers=PROXIED))["mode"] == "shared"

        found = data(client.get("/v1/search_past", params={"query": "zebra crossings", **WINDOW}))
        assert {hit["url"] for hit in found["hits"]} == set(SEEDED)
        hit_id = next(hit["hit_id"] for hit in found["hits"] if hit["url"] == ZEBRA_URL)
        shared_found = data(
            client.post("/v1/search_past", json={"query": "zebra crossings", **WINDOW},
                        headers=PROXIED)
        )  # fmt: skip
        assert {hit["url"] for hit in shared_found["hits"]} == set(SEEDED)

        stored = data(client.get("/v1/search", params={"query": "market"}))
        assert [hit["url"] for hit in stored["hits"]] == [
            "https://news.example.org/2005/market-crossings.html"
        ]

        local_page = data(client.get("/v1/fetch", params={"url": ZEBRA_URL, "when": CAPTURE_14}))
        assert local_page["fetched_via"] == "local" and local_page["text"] == first_text
        shared_page = data(
            client.get("/v1/fetch", params={"url": ZEBRA_URL, "when": CAPTURE_14}, headers=PROXIED)
        )
        assert shared_page["fetched_via"] == "local" and shared_page["text"] == ""

        counted = data(client.get("/v1/timeline", params={"query": "zebra", **WINDOW}))
        assert [(bucket["start"], bucket["total"]) for bucket in counted["buckets"]] == [
            ("2005", 2)
        ]
        trails = data(
            client.get("/v1/trails", params={"answer_id": found["answer_id"], "hit_id": hit_id})
        )
        assert trails["answer_id"] == found["answer_id"]

        answered = data(client.post("/v1/answer_past", json={"question": "zebra crossings",
                                                              **WINDOW}))  # fmt: skip
        assert answered["validation"]["ok"] is True
        assert {quote["url"] for quote in answered["answer"]["period"]} == set(SEEDED)
        checked = data(client.post("/v1/verify_answer", json={"answer": answered["answer"]}))
        assert checked["report"]["ok"] is True

        # The OpenAI-compatible endpoint answers through answer_past: the same text.
        chat = client.post(
            "/v1/chat/completions",
            json={
                "model": openai_compat.EXTRACTIVE_MODEL_ID,
                "messages": [{"role": "user", "content": "zebra crossings"}],
                "pastsearch": WINDOW,
            },
        )
        assert chat.status_code == 200, chat.text
        assert chat.json()["choices"][0]["message"]["content"] == answered["text"]

        # MCP: the local server lists all ten tools; a call gives the REST envelope's data.
        assert _mcp_tool_names(client) == list(tools.TOOL_NAMES)
        called = client.post(
            "/mcp",
            headers={**MCP_HEADERS, "mcp-protocol-version": "2025-06-18"},
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "search", "arguments": {"query": "market"}},
            },
        )
        assert called.status_code == 200, called.text
        over_mcp = called.json()["result"]["structuredContent"]["data"]
        assert over_mcp["hits"] == stored["hits"]  # each call opens a new answer id
        assert over_mcp["answer_id"] != stored["answer_id"]

        refused = client.get(
            "/v1/host_as_of", params={"host": "www.example.com", **WINDOW}, headers=PROXIED
        )
        assert refused.status_code == 403
    assert server.calls == 0  # nothing at all left the process
    assert app.closed is True
