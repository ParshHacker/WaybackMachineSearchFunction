"""The ``pastsearch`` command: thin, in-process commands over the library (contract 14.2).

``config`` prints the effective configuration, so the operator can check
paths, rates and the User-Agent before any live run. Every other command:

1. builds one ``App`` from the configuration (``--config``, else the file
   named by ``PASTSEARCH_CONFIG``, then the ``PASTSEARCH_*`` variables) and
   closes it when it is done;
2. calls one library function;
3. prints the answer envelope (``envelope.ok`` / ``envelope.from_exception``)
   as indented JSON on stdout;
4. exits 0 when the envelope is ``ok``, else 1. A usage error exits 2.

=================  ===============================================================
command            library call
=================  ===============================================================
search-past        ``search.search_past`` (it returns the envelope itself)
search             ``search.search`` (the local store only, no network)
fetch              ``fetch.fetch`` inside ``net.ensure_budget``
history            ``app.wayback.history`` inside ``net.ensure_budget``; by URL,
                   or by ``--answer`` and ``--hit`` through the answers log
host-as-of         ``app.wayback.host_captures`` (local mode only)
ingest-delicious   ``lanes.delicious.ingest``, then the input is declared
ingest-warc        ``bulk_ingest.ingest_warc``
=================  ===============================================================

An exception from a library function becomes an error envelope; no stack trace
is printed and the text of an unexpected exception is never shown. The text of
``--question`` goes to the store's ``asks`` table only and is never printed.

These commands run in this process. They never pass ``worker=True``: that flag
is for the frontier worker, which skips the per-answer budget. ``ingest-warc``
reports refusals with their own text, which may name the operator's folders;
it is a local command and must never be exposed through an HTTP route.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from pastsearch import __version__, envelope, net
from pastsearch.app import App
from pastsearch.config import CONFIG_ENV, MODES, Config, load_config
from pastsearch.coverage import Coverage
from pastsearch.lanes import Window, result_from_exception
from pastsearch.mode import capabilities

__all__ = ["COMMANDS", "build_app", "config_as_dict", "main"]

# Every command, in the order of the help text.
COMMANDS: tuple[str, ...] = (
    "config",
    "search-past",
    "search",
    "fetch",
    "history",
    "host-as-of",
    "ingest-delicious",
    "ingest-warc",
)

NOT_IN_ANSWER = "that hit is not part of a current answer"
HOST_AS_OF_LOCAL_ONLY = "host-as-of runs in local mode only"


def _plain(value: Any) -> Any:
    """``value`` with every ``Path`` (also inside lists and mappings) written as a POSIX string."""
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return value


def config_as_dict(cfg: Config) -> dict[str, Any]:
    """The configuration as JSON-ready values, with the derived properties added.

    Every field is there, ``daily_lane_requests`` and ``agent_model``
    included. Paths, also those in lists such as ``external_warc_roots``,
    become POSIX strings. Config holds no secret (the token and the ledger key
    live only in the environment), so nothing here needs hiding.
    """
    data: dict[str, Any] = {key: _plain(value) for key, value in asdict(cfg).items()}
    data["db_path"] = cfg.db_path.as_posix()
    data["sources_file"] = cfg.sources_file.as_posix()
    data["user_agent"] = cfg.user_agent
    data["contact_is_placeholder"] = cfg.contact_is_placeholder
    data["bind_is_loopback"] = cfg.bind_is_loopback
    return data


def build_app(cfg: Config) -> App:
    """The ``App`` a command runs on: ``App(cfg)`` with the real network and clocks.

    The one seam of this module: tests replace it to hand the commands a mock
    transport and fake clocks.
    """
    return App(cfg)


# ------------------------------------------------------------------- parser


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pastsearch",
        description="Ask the past by topic: a discovery layer over the Wayback Machine.",
    )
    parser.add_argument("--version", action="version", version=f"pastsearch {__version__}")
    parser.add_argument(
        "--config",
        metavar="PATH",
        help=f"YAML configuration file (default: the file named by ${CONFIG_ENV}, if any)",
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.add_parser("config", help="print the effective configuration as JSON")

    def mode_option(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--mode", choices=MODES, default=None, help="shared or local (default: cfg.mode)"
        )

    sub = commands.add_parser("search-past", help="search every lane for a topic in a period")
    sub.add_argument("query", metavar="QUERY")
    sub.add_argument("--from", dest="date_from", metavar="D", help="start of the period")
    sub.add_argument("--to", dest="date_to", metavar="D", help="end of the period")
    sub.add_argument("--limit", type=int, default=30)
    sub.add_argument(
        "--lane", dest="lanes", action="append", metavar="NAME", help="a lane to ask (repeatable)"
    )
    mode_option(sub)
    sub.add_argument("--rank-mode", choices=("gated", "brief"), default="gated")

    sub = commands.add_parser("search", help="search the local store only (no network)")
    sub.add_argument("query", metavar="QUERY")
    sub.add_argument("--limit", type=int, default=20)
    mode_option(sub)

    sub = commands.add_parser("fetch", help="one page, as near as can be to a time")
    sub.add_argument("url", metavar="URL")
    sub.add_argument("--when", metavar="D", default=None)
    sub.add_argument("--max-chars", type=int, default=20000)
    sub.add_argument("--question", metavar="TEXT", default=None, help="kept in asks only")
    mode_option(sub)

    sub = commands.add_parser("history", help="the versions of one page in the Wayback Machine")
    sub.add_argument("url", metavar="URL", nargs="?", default=None)
    sub.add_argument("--answer", metavar="ANSWER_ID", default=None)
    sub.add_argument("--hit", metavar="HIT_ID", default=None)
    sub.add_argument("--from", dest="date_from", metavar="D", default=None)
    sub.add_argument("--to", dest="date_to", metavar="D", default=None)
    sub.add_argument("--limit", type=int, default=200)

    sub = commands.add_parser("host-as-of", help="the pages of one host in a period (local mode)")
    sub.add_argument("host", metavar="HOST")
    sub.add_argument("--from", dest="date_from", metavar="D", default=None)
    sub.add_argument("--to", dest="date_to", metavar="D", default=None)
    sub.add_argument("--max-pages", type=int, default=500)
    mode_option(sub)

    sub = commands.add_parser("ingest-delicious", help="read Delicious bookmark files")
    sub.add_argument("files", metavar="FILE", nargs="+")

    sub = commands.add_parser("ingest-warc", help="index WARC and ARC files where they lie")
    sub.add_argument("root", metavar="ROOT")
    sub.add_argument("--input", dest="input_id", metavar="ID", required=True)
    sub.add_argument("--source", dest="source_id", choices=("bulk", "commoncrawl"), default=None)
    sub.add_argument("--licence", default=None)
    sub.add_argument("--licence-evidence", default="")
    return parser


# ----------------------------------------------------------------- commands

Handler = Callable[[App, argparse.Namespace, str], dict[str, Any]]


def _search_past(app: App, args: argparse.Namespace, mode: str) -> dict[str, Any]:
    from pastsearch.search import search_past

    return search_past(
        app,
        args.query,
        args.date_from,
        args.date_to,
        args.limit,
        args.lanes,
        mode,
        rank_mode=args.rank_mode,
    )


def _search(app: App, args: argparse.Namespace, mode: str) -> dict[str, Any]:
    from pastsearch.search import search

    return search(app, args.query, args.limit, mode)


def _new_coverage(app: App) -> Coverage:
    cov = Coverage(clock=app.clock)
    cov.exclusions(app.exclusions.version(), app.exclusions.freshness())
    return cov


def _fetch(app: App, args: argparse.Namespace, mode: str) -> dict[str, Any]:
    from pastsearch.fetch import fetch

    # The question is the caller's text: it goes to asks, never into the output.
    request = {
        "tool": "fetch",
        "url": args.url,
        "when": args.when,
        "max_chars": args.max_chars,
        "mode": mode,
    }
    cov = _new_coverage(app)
    try:
        with net.ensure_budget(app.cfg.per_answer_cap) as budget:
            result = fetch(
                app,
                args.url,
                args.when,
                args.max_chars,
                question=args.question,
                mode=mode,
                coverage=cov,
            )
            cov.remote(budget.used, 0)
    except Exception as exc:
        return envelope.from_exception(exc, coverage=cov, request=request)
    return envelope.ok(result.to_dict(), coverage=cov, request=request)


def _wayback_call(
    app: App,
    cov: Coverage,
    window: Window,
    call: Callable[[], list[Any]],
) -> list[Any]:
    """Run ``call`` inside the per-answer budget, recording the ``wayback`` lane in ``cov``.

    A refusal by the network is recorded as the lane's skip and raised again.
    """
    started = app.clock()
    try:
        with net.ensure_budget(app.cfg.per_answer_cap) as budget:
            try:
                found = call()
            finally:
                cov.remote(budget.used, 0)
    except net.PastsearchError as exc:
        skip = result_from_exception(exc)
        cov.lane("wayback").skipped(
            skip.status, skip.reason, ms=_ms(app, started), retry_after_s=skip.retry_after_s
        )
        raise
    span = window.to_dict()
    cov.lane("wayback").searched(
        len(found), ms=_ms(app, started), window=(span["from"], span["to"])
    )
    return found


def _ms(app: App, started: float) -> float:
    return max(0.0, (app.clock() - started) * 1000.0)


def _history(app: App, args: argparse.Namespace, mode: str) -> dict[str, Any]:
    by_id = args.answer is not None
    request: dict[str, Any] = {
        "tool": "history",
        "url": args.url,
        "answer": args.answer,
        "hit": args.hit,
        "window": {"from": args.date_from, "to": args.date_to},
        "limit": args.limit,
    }
    cov = _new_coverage(app)
    try:
        window = Window.of(args.date_from, args.date_to)
        cov.window(args.date_from, args.date_to)
        url = args.url
        if by_id:
            # Only an address a current answer returned (BUILD2_NOTES decision 9).
            url = app.store.answers.url_of(args.answer, args.hit)
            if url is None:
                return envelope.error("not_found", NOT_IN_ANSWER, coverage=cov, request=request)
            request["url"] = url
        versions = _wayback_call(
            app,
            cov,
            window,
            lambda: app.wayback.history(url, args.date_from, args.date_to, limit=args.limit),
        )
    except Exception as exc:
        return envelope.from_exception(exc, coverage=cov, request=request)
    data = {
        "url": url,
        "window": window.to_dict(),
        "versions": [version.to_dict() for version in versions],
    }
    return envelope.ok(data, coverage=cov, request=request)


def _host_as_of(app: App, args: argparse.Namespace, mode: str) -> dict[str, Any]:
    request = {
        "tool": "host-as-of",
        "host": args.host,
        "window": {"from": args.date_from, "to": args.date_to},
        "max_pages": args.max_pages,
        "mode": mode,
    }
    if not capabilities(mode).host_as_of:
        return envelope.error("forbidden_mode", HOST_AS_OF_LOCAL_ONLY, request=request)
    cov = _new_coverage(app)
    try:
        window = Window.of(args.date_from, args.date_to, require=True)
        cov.window(args.date_from, args.date_to)
        captures = _wayback_call(
            app,
            cov,
            window,
            lambda: app.wayback.host_captures(
                args.host, args.date_from, args.date_to, args.max_pages
            ),
        )
    except Exception as exc:
        return envelope.from_exception(exc, coverage=cov, request=request)
    data = {
        "host": args.host,
        "window": window.to_dict(),
        "captures": [row.to_dict() for row in captures],
        "complete": len(captures) < args.max_pages,
    }
    return envelope.ok(data, coverage=cov, request=request)


def _ingest_delicious(app: App, args: argparse.Namespace, mode: str) -> dict[str, Any]:
    from pastsearch.lanes.delicious import ingest

    request = {"tool": "ingest-delicious", "files": len(args.files)}
    try:
        report = ingest(app.cfg, list(args.files), wall_clock=app.wall_clock)
        # Every ingested collection is declared in the inputs registry (decision 9).
        source = app.sources["delicious"]
        app.store.inputs.register(
            "delicious",
            kind="delicious",
            source_id="delicious",
            licence=source["licence"],
            licence_evidence=source.get("licence_url") or "",
        )
    except Exception as exc:
        return envelope.from_exception(exc, request=request)
    return envelope.ok(report, request=request)


def _ingest_warc(app: App, args: argparse.Namespace, mode: str) -> dict[str, Any]:
    from pastsearch.bulk_ingest import ingest_warc

    request = {
        "tool": "ingest-warc",
        "input_id": args.input_id,
        "source_id": args.source_id,
    }
    try:
        report = ingest_warc(
            app,
            args.root,
            input_id=args.input_id,
            source_id=args.source_id,
            licence=args.licence,
            licence_evidence=args.licence_evidence,
        )
    except Exception as exc:
        return envelope.from_exception(exc, request=request)
    return envelope.ok(report, request=request)


_HANDLERS: dict[str, Handler] = {
    "search-past": _search_past,
    "search": _search,
    "fetch": _fetch,
    "history": _history,
    "host-as-of": _host_as_of,
    "ingest-delicious": _ingest_delicious,
    "ingest-warc": _ingest_warc,
}


# --------------------------------------------------------------------- main


def _print(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    """Run the command line; returns the exit status (0 ok, 1 an error envelope, 2 usage).

    A usage error (argparse) exits with status 2. A configuration that cannot
    be read prints one line on stderr and returns 2. Every other outcome is an
    envelope on stdout. Never prints a stack trace for a library failure.
    """
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help(sys.stderr)
        return 2
    if args.command == "history" and (args.url is None) == (args.answer is None):
        parser.error("history takes a URL or --answer and --hit, not both and not neither")
    if args.command == "history" and (args.answer is None) != (args.hit is None):
        parser.error("history --answer and --hit go together")
    try:
        cfg = load_config(args.config)
    except (OSError, ValueError) as exc:
        print(f"pastsearch: configuration error: {exc}", file=sys.stderr)
        return 2
    if args.command == "config":
        print(json.dumps(config_as_dict(cfg), indent=2, sort_keys=True))
        return 0
    handler = _HANDLERS.get(args.command)
    if handler is None:  # pragma: no cover  (argparse refuses unknown commands)
        parser.error(f"unknown command {args.command!r}")
    mode = getattr(args, "mode", None) or cfg.mode
    try:
        app = build_app(cfg)
    except Exception as exc:
        result = envelope.from_exception(exc, request={"tool": args.command})
        _print(result)
        return 1
    try:
        result = handler(app, args, mode)
    except Exception as exc:  # the handlers turn library errors into envelopes already
        result = envelope.from_exception(exc, request={"tool": args.command})
    finally:
        try:
            app.close()
        except Exception as exc:
            print(f"pastsearch: error while closing: {type(exc).__name__}", file=sys.stderr)
    _print(result)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
