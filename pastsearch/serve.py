"""The server entry point: assemble the serving layer over one App, check it is safe, run uvicorn.

``assemble`` builds every part of the serving layer (the tool registry and its
worker thread, the gate, the HTTP API, the MCP endpoint, the OpenAI-compatible
endpoint and the companion page) over one ``App`` and one ``KeyStore``, and
returns them as an ``Assembly`` whose ``asgi`` is the application to serve.
``serve_assembly`` refuses a configuration that ``mode.check_startup`` calls
unsafe (for example a public bind with no token), prints the startup banner
and runs uvicorn. ``serve`` does all of it from the configuration, and ``main``
is the command line of ``python -m pastsearch.serve``.

The token helpers (``token_create``, ``token_list``, ``token_revoke``,
``token_usage``) are what the CLI's ``pastsearch token`` commands call; each
opens the install's ``KeyStore`` and closes it before returning.

What this module must never do: print or log a token, a contact address, a
path from the caller or a question; start uvicorn when the configuration is
refused; leave open anything it opened when building fails part-way.
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import os
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TextIO

import uvicorn
from starlette.types import ASGIApp

from pastsearch import __version__, api, companion, mcp_server, openai_compat, tools
from pastsearch import mode as modes
from pastsearch.app import App
from pastsearch.config import TOKEN_ENV, Config, load_config
from pastsearch.httpsec import Gate, ServerSettings, quiet_library_loggers
from pastsearch.keys import KeyStore

__all__ = [
    "BIND_HINT",
    "LOCAL_MODE_LINE",
    "LOCAL_MODE_TOKEN_LINE",
    "QUESTIONS_KEPT_LINE",
    "QUESTIONS_OFF_LINE",
    "Assembly",
    "assemble",
    "banner",
    "main",
    "open_keystore",
    "serve",
    "serve_assembly",
    "startup_problems",
    "switched_off",
    "token_create",
    "token_list",
    "token_revoke",
    "token_usage",
    "uvicorn_config",
]

log = logging.getLogger("pastsearch.serve")

QUESTIONS_OFF_LINE = "  questions: not stored (asks_retention_days is 0)"
QUESTIONS_KEPT_LINE = (
    "  questions: each search_past question is kept {days} day(s) in this install's "
    "store for the operator's review; set asks_retention_days: 0 to store none"
)
LOCAL_MODE_LINE = (
    "  local mode: a request that reaches this port from this machine with no forwarding "
    "header is served as the operator; never put a proxy or a tunnel in front of a "
    "local-mode server"
)
# mode.request_mode (since the Build 2 merge): once any token exists, loopback alone is shared.
LOCAL_MODE_TOKEN_LINE = (
    "  local mode: a token is configured, so only a request that presents the operator's "
    "token is served as the operator; never put a proxy or a tunnel in front of a "
    "local-mode server"
)
BIND_HINT = (
    "pastsearch: bind to 127.0.0.1, or set PASTSEARCH_TOKEN (at least 32 characters) "
    "in the environment"
)
_BIND_PROBLEMS = frozenset({modes.PUBLIC_BIND_PROBLEM, modes.LOCAL_BIND_PROBLEM})

RunServer = Callable[[uvicorn.Config], None]


# ---------------------------------------------------------------- the assembly


@dataclass
class Assembly:
    """Every part of one serving process, built by ``assemble``.

    ``asgi`` is the root application wrapped by the wrappers given to
    ``assemble``. ``operator_token_set`` says whether ``PASTSEARCH_TOKEN`` was
    set; the token itself is never kept here. The assembly owns its ``app``
    and ``keystore``: ``close`` closes them.
    """

    cfg: Config
    app: App
    keystore: KeyStore
    registry: tools.ToolRegistry
    runner: tools.ToolRunner
    gate: Gate
    settings: ServerSettings
    models: openai_compat.ModelRegistry
    mcp: mcp_server.McpEndpoint
    asgi: ASGIApp
    operator_token_set: bool
    _closed: bool = field(default=False, init=False, repr=False, compare=False)
    _lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False, compare=False
    )

    @property
    def closed(self) -> bool:
        """True once ``close`` has run."""
        with self._lock:
            return self._closed

    def close(self) -> None:
        """Close the runner and the App, then the KeyStore. Idempotent; never raises.

        ``runner.close(close_app=True)`` waits for the call that is running,
        cancels the queued ones and then closes the App, so the store is never
        closed under a running call. A step that fails is logged with its
        exception type only, and the next step still runs. Must not be called
        on the runner's worker thread.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
        steps: tuple[tuple[str, Callable[[], object]], ...] = (
            ("runner and app", lambda: self.runner.close(close_app=True)),
            ("keystore", self.keystore.close),
        )
        for name, step in steps:
            try:
                step()
            except Exception as exc:  # keep closing the rest
                log.warning("pastsearch: closing the %s failed with %s", name, type(exc).__name__)


def assemble(
    cfg: Config,
    *,
    app: App | None = None,
    keystore: KeyStore | None = None,
    retrieval: tools.Retrieval | None = None,
    settings: ServerSettings | None = None,
    models: openai_compat.ModelRegistry | None = None,
    wrappers: Sequence[Callable[[ASGIApp], ASGIApp]] = (),
    environ: Mapping[str, str] | None = None,
) -> Assembly:
    """The whole serving layer over one App, ready to serve as ``Assembly.asgi``.

    ``app`` None builds ``App(cfg)``; ``keystore`` None builds the install's
    ``KeyStore`` with the operator token from ``environ`` (default
    ``os.environ``, read for ``PASTSEARCH_TOKEN`` only); ``retrieval`` None
    means the real Build 2 binding (``tools.BUILD2``); ``settings`` None means
    ``ServerSettings.from_config(cfg)``; ``models`` None means
    ``openai_compat.default_models(settings)``. Each wrapper is applied in
    order around the root app (the last is outermost) and must pass lifespan
    scopes through. A given ``app`` and ``keystore`` become the assembly's:
    ``Assembly.close`` (also run when the ASGI lifespan shuts down) closes them.

    Raises ``ValueError`` for a setting out of range or an operator token
    shorter than 32 characters, ``FileNotFoundError`` for a missing source
    manifest, and whatever a part raises while it is built. Whatever this call
    opened is closed again before the error propagates; a given app or
    keystore is left to the caller then. Never makes a network request.
    """
    settings = settings or ServerSettings.from_config(cfg)
    env = os.environ if environ is None else environ
    token = (env.get(TOKEN_ENV) or "").strip() or None

    opened: list[Callable[[], object]] = []  # closed in reverse when a later step fails
    try:
        if app is None:
            app = App(cfg)
            opened.append(app.close)
        if keystore is None:
            keystore = KeyStore(
                cfg.keys_db_path, cfg.plans, operator_token=token, routes=tools.route_names()
            )
            opened.append(keystore.close)

        registry = tools.ToolRegistry()
        runner = tools.ToolRunner(
            app,
            registry,
            retrieval,
            max_queue=settings.queue_max,
            caller_concurrency=settings.caller_concurrency,
            caller_upstream_per_day=settings.caller_upstream_per_day,
            notice=settings.notice,
            examples=settings.examples,
        )
        opened.append(runner.close)

        gate = Gate(cfg, keystore)
        models = models if models is not None else openai_compat.default_models(settings)
        mcp = mcp_server.McpEndpoint(registry, runner, gate, settings)

        # The lifespan's shutdown closes the assembly; it exists only after build_app.
        built: list[Assembly] = []

        def close_assembly() -> None:
            if built:
                built[0].close()

        root = api.build_app(
            runner,
            gate,
            settings=settings,
            extra_routes=[
                *openai_compat.routes(runner, gate, settings, models),
                mcp.route(),
                *companion.routes(),
            ],
            lifespans=[mcp.lifespan],
            on_shutdown=[close_assembly],
        )
        asgi: ASGIApp = root
        for wrapper in wrappers:
            asgi = wrapper(asgi)

        assembly = Assembly(
            cfg=cfg,
            app=app,
            keystore=keystore,
            registry=registry,
            runner=runner,
            gate=gate,
            settings=settings,
            models=models,
            mcp=mcp,
            asgi=asgi,
            operator_token_set=token is not None,
        )
        built.append(assembly)
        return assembly
    except BaseException:
        for close in reversed(opened):
            try:
                close()
            except Exception as exc:  # the first error is the one worth raising
                log.warning(
                    "pastsearch: closing after a failed start failed with %s", type(exc).__name__
                )
        raise


# ------------------------------------------------------------------- checks


def startup_problems(cfg: Config, keystore: KeyStore) -> list[str]:
    """What stops this configuration from starting: ``mode.check_startup`` with the keystore's tokens.

    Returns an empty list when the server may start. The messages are
    ``mode.py``'s own (for example "a public bind requires a token") and hold
    no token, path or address. Never changes the keystore.
    """
    return modes.check_startup(cfg, keystore.tokens_configured())


def switched_off(
    cfg: Config, settings: ServerSettings, models: openai_compat.ModelRegistry
) -> list[str]:
    """What this server does not do, in the fixed order the banner prints.

    In shared mode first: full page text, host_as_of, the live web fetch and
    the Delicious and Hacker News lanes (all local mode only). Then each lane
    or fetch step turned off in the configuration (``enable_arquivo``,
    ``enable_hn``, ``enable_delicious``, ``enable_commoncrawl``), the frontier
    worker when ``worker_enabled`` is off, CORS when no origin is configured,
    and each of the two OpenAI-compatible models this mode does not serve.
    Never raises for a valid configuration.
    """
    off: list[str] = []
    if cfg.mode == modes.SHARED:
        off += [
            "full page text (local mode only)",
            "host_as_of (local mode only)",
            "live web fetch (local mode only)",
            "Delicious and Hacker News lanes (licence; local mode only)",
        ]
    for name, label in (
        ("enable_arquivo", "Arquivo.pt lane (configuration)"),
        ("enable_hn", "Hacker News lane (configuration)"),
        ("enable_delicious", "Delicious lane (configuration)"),
        ("enable_commoncrawl", "Common Crawl fetch step (configuration)"),
    ):
        if not getattr(cfg, name):
            off.append(label)
    if not cfg.worker_enabled:
        off.append("frontier worker")
    if not settings.cors_origins:
        off.append("CORS")
    for model_id in (openai_compat.EXTRACTIVE_MODEL_ID, openai_compat.LIBRARIAN_MODEL_ID):
        if models.get(model_id, cfg.mode) is None:
            off.append(f"model {model_id}")
    return off


def _bare_host(host: str) -> str:
    """``host`` without the square brackets of an IPv6 literal."""
    host = host.strip()
    if host.startswith("[") and host.endswith("]"):
        return host[1:-1]
    return host


def _base_url(cfg: Config) -> str:
    """``http://<host>:<port>/``, with an IPv6 host in brackets."""
    host = _bare_host(cfg.bind_host)
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{cfg.bind_port}/"


def banner(assembly: Assembly, extra_lines: Sequence[str] = ()) -> list[str]:
    """The startup lines: address and mode, the endpoints, what is switched off, tokens, questions.

    In order: the serving line, the endpoints line, the switched-off line,
    the tokens line, ``QUESTIONS_OFF_LINE`` (``asks_retention_days`` 0) or
    ``QUESTIONS_KEPT_LINE``, in local mode only ``LOCAL_MODE_LINE`` (no token
    configured, so a loopback request is the operator) or
    ``LOCAL_MODE_TOKEN_LINE`` (a token is configured, so ``mode.request_mode``
    gives local mode only to the operator's token), then each of
    ``extra_lines`` indented by two spaces. No token, contact, path or
    question is ever printed: the tokens line says only whether the operator
    token is set and how many issued tokens are live.
    """
    cfg = assembly.cfg
    url = _base_url(cfg)
    off = switched_off(cfg, assembly.settings, assembly.models)
    live = sum(1 for info in assembly.keystore.list_tokens() if not info.revoked)
    lines = [
        f"pastsearch {__version__}: serving {url} in {cfg.mode} mode",
        f"  companion {url}   API {url}v1/   OpenAPI {url}v1/openapi.json   MCP {url}mcp   "
        f"OpenAI-compatible {url}v1/chat/completions",
        f"  switched off: {', '.join(off) or 'nothing'}",
        f"  tokens: operator token {'set' if assembly.operator_token_set else 'not set'}, "
        f"{live} issued token(s) live; require_token {'on' if cfg.require_token else 'off'}",
    ]
    if cfg.asks_retention_days <= 0:
        lines.append(QUESTIONS_OFF_LINE)
    else:
        lines.append(QUESTIONS_KEPT_LINE.format(days=cfg.asks_retention_days))
    if cfg.mode == modes.LOCAL:
        tokens = assembly.keystore.tokens_configured() or cfg.require_token is True
        lines.append(LOCAL_MODE_TOKEN_LINE if tokens else LOCAL_MODE_LINE)
    lines.extend(f"  {line}" for line in extra_lines)
    return lines


# ------------------------------------------------------------------ running


def uvicorn_config(assembly: Assembly) -> uvicorn.Config:
    """The uvicorn configuration of this assembly.

    Bound to ``cfg.bind_host`` (without brackets) and ``cfg.bind_port``;
    proxy headers read only from ``settings.trusted_proxies``; the access log
    off (it would print query strings, which can hold a question); no
    ``server`` header; the ASGI lifespan on, so shutdown closes the App;
    ``limit_concurrency`` from ``settings.connection_max``. Opens nothing.
    """
    settings = assembly.settings
    return uvicorn.Config(
        assembly.asgi,
        host=_bare_host(assembly.cfg.bind_host),
        port=assembly.cfg.bind_port,
        proxy_headers=True,
        forwarded_allow_ips=list(settings.trusted_proxies),
        access_log=False,
        server_header=False,
        date_header=True,
        lifespan="on",
        log_level="info",
        timeout_graceful_shutdown=30,
        limit_concurrency=settings.connection_max,
        timeout_keep_alive=5,
    )


def _run_uvicorn(config: uvicorn.Config) -> None:
    uvicorn.Server(config).run()


def serve_assembly(
    assembly: Assembly,
    *,
    extra_lines: Sequence[str] = (),
    check_only: bool = False,
    out: TextIO | None = None,
    err: TextIO | None = None,
    run_server: RunServer | None = None,
) -> int:
    """Refuse an unsafe configuration, print the banner, run uvicorn until it stops.

    Returns 2 when ``startup_problems`` is not empty: each problem is printed
    to ``err`` (with a hint when the bind is the problem) and uvicorn is never
    started. Otherwise prints ``banner`` to ``out`` and returns 0, after
    running the server unless ``check_only``. ``run_server`` replaces
    ``uvicorn.Server(config).run()`` (tests pass a fake). The library loggers
    that could write request addresses are held at WARNING first. Does not
    close the assembly: the caller does. ``out`` and ``err`` None mean the
    process's standard output and error at the time of the call.
    """
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    problems = startup_problems(assembly.cfg, assembly.keystore)
    if problems:
        for problem in problems:
            print(f"pastsearch: cannot start: {problem}", file=err)
        if any(problem in _BIND_PROBLEMS for problem in problems):
            print(BIND_HINT, file=err)
        return 2
    for line in banner(assembly, extra_lines):
        print(line, file=out)
    if check_only:
        return 0
    quiet_library_loggers()
    (run_server or _run_uvicorn)(uvicorn_config(assembly))
    return 0


def serve(
    cfg: Config | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
    mode: str | None = None,
    check_only: bool = False,
    out: TextIO | None = None,
    err: TextIO | None = None,
    run_server: RunServer | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Load the configuration, assemble, check, print the banner and serve. Returns an exit code.

    ``cfg`` None loads it with ``load_config(env=environ)`` (``environ`` None:
    the process environment). ``host``, ``port`` and ``mode``, when given,
    replace the configured values (and are validated like them). Returns 0
    after the server stops (or at once with ``check_only``) and 2 when the
    configuration cannot be loaded, the assembly cannot be built or the
    configuration is refused. A ``ValueError`` or ``FileNotFoundError`` prints
    its message (pastsearch's own, written to be shown and free of secrets);
    any other exception prints only its type name, never its text. The
    assembly is always closed before returning. ``out`` and ``err`` None mean
    the process's standard output and error at the time of the call.
    """
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    try:
        if cfg is None:
            cfg = load_config(env=environ)
        changes: dict[str, Any] = {}
        if host is not None:
            changes["bind_host"] = host
        if port is not None:
            changes["bind_port"] = port
        if mode is not None:
            changes["mode"] = mode
        if changes:
            cfg = dataclasses.replace(cfg, **changes)
        assembly = assemble(cfg, environ=environ)
    except (ValueError, FileNotFoundError) as exc:
        print(f"pastsearch: cannot start: {exc}", file=err)
        return 2
    except Exception as exc:  # its text may hold anything: show the type only
        print(f"pastsearch: cannot start: {type(exc).__name__}", file=err)
        return 2
    try:
        return serve_assembly(
            assembly, check_only=check_only, out=out, err=err, run_server=run_server
        )
    finally:
        assembly.close()


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m pastsearch.serve [--host H] [--port N] [--mode shared|local] [--check]``.

    Parses the arguments (argparse exits with status 2 on a bad one) and
    returns ``serve(...)``'s exit code. ``--check`` prints the banner and
    stops without serving.
    """
    parser = argparse.ArgumentParser(
        prog="python -m pastsearch.serve",
        description="Serve pastsearch's HTTP API, MCP endpoint and companion page.",
    )
    parser.add_argument("--host", default=None, help="address to bind (default: bind_host)")
    parser.add_argument("--port", type=int, default=None, help="port (default: bind_port)")
    parser.add_argument(
        "--mode", choices=[modes.SHARED, modes.LOCAL], default=None, help="default: mode"
    )
    parser.add_argument(
        "--check", action="store_true", help="check the configuration, print the banner, stop"
    )
    args = parser.parse_args(argv)
    return serve(host=args.host, port=args.port, mode=args.mode, check_only=args.check)


# ------------------------------------------------------------ token helpers


def open_keystore(cfg: Config) -> KeyStore:
    """The install's KeyStore at ``cfg.keys_db_path``, with the server's route names.

    No operator token is needed or read. The caller closes it. Raises
    ``ValueError`` for invalid plans.
    """
    return KeyStore(cfg.keys_db_path, cfg.plans, routes=tools.route_names())


def token_create(cfg: Config, label: str, plan: str = "free") -> dict[str, Any]:
    """Issue a token: ``{"id", "label", "plan", "created_at", "token"}``.

    The token is in this result only: it is never stored (only its hash) and
    never shown again. ``ValueError`` for a bad label or a plan that cannot be
    issued ("anonymous", "operator" or one the configuration lacks).
    """
    with open_keystore(cfg) as keystore:
        token = keystore.create_token(label, plan)
        info = keystore.authenticate(token)
        if info is None:  # pragma: no cover - a token just made always authenticates
            raise RuntimeError("the new token could not be read back")
        return {
            "id": info.id,
            "label": info.label,
            "plan": info.plan,
            "created_at": info.created_at,
            "token": token,
        }


def token_list(cfg: Config) -> list[dict[str, Any]]:
    """Every issued token, oldest first: ``[{"id", "label", "plan", "created_at", "revoked"}]``.

    Never a token or a hash. Revoked tokens are listed with ``revoked`` True.
    """
    with open_keystore(cfg) as keystore:
        return [
            {
                "id": info.id,
                "label": info.label,
                "plan": info.plan,
                "created_at": info.created_at,
                "revoked": info.revoked,
            }
            for info in keystore.list_tokens()
        ]


def token_revoke(cfg: Config, token_id: int) -> bool:
    """Revoke issued token ``token_id``: True when it was live and is now revoked, else False.

    ``ValueError`` when ``token_id`` is not a whole number. The operator's own
    token (id 0) lives in the environment and is never revoked here.
    """
    with open_keystore(cfg) as keystore:
        return keystore.revoke(token_id)


def token_usage(cfg: Config, month: str) -> list[dict[str, Any]]:
    """The usage rows of ``month`` ("YYYY-MM"), as ``KeyStore.usage_report`` gives them.

    One row per token, plan and route, with call, result and upstream
    request counts; never a question, address or token. ``ValueError`` for a
    month that is not "YYYY-MM".
    """
    with open_keystore(cfg) as keystore:
        return keystore.usage_report(month)


if __name__ == "__main__":
    raise SystemExit(main())
