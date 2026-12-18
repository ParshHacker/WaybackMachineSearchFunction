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

===================  =============================================================
command              library call
===================  =============================================================
search-past          ``search.search_past`` (it returns the envelope itself)
search               ``search.search`` (the local store only, no network)
fetch                ``fetch.fetch`` inside ``net.ensure_budget``
history              ``app.wayback.history`` inside ``net.ensure_budget``; by URL,
                     or by ``--answer`` and ``--hit`` through the answers log
host-as-of           ``app.wayback.host_captures`` (local mode only)
ingest-delicious     ``lanes.delicious.ingest``, then the input is declared
ingest-warc          ``bulk_ingest.ingest_warc``
ingest-dmoz          ``sources.dmoz.ingest``
ingest-wikipedia     ``sources.wikipedia.ingest_citations`` (``citations``) and
                     ``ingest_links`` (``links``); ``--gold`` names the gold
                     folder whose held-out articles are never ingested
topicindex export    ``topicindex.export.export``
topicindex lookup    ``topicindex.cdxj.CdxjIndex(INDEX).lookup``
profile check        ``ai.profile.check_fit`` for the configured mode
cite                 ``cite.cite`` for the pointers in a JSON file
trail import         ``trailfile.import_trail``, then ``visible_pointers``
trail export         ``trailfile.export_trail`` of a trail file, or of the next
                     steps of one hit (``trails.trails``)
eval ...             ``eval.run.main`` with the arguments after ``eval``
===================  =============================================================

``eval`` is the one command that is not an envelope: it hands every argument
after the word to ``pastsearch.eval.run.main`` and returns its exit status,
without reading the configuration or building an ``App``. The two Archive-side
jobs (``topicindex.census`` and ``topicindex.extract_job``) have no command
here; they run with ``python -m`` on the Archive's own files.

An exception from a library function becomes an error envelope; no stack trace
is printed and the text of an unexpected exception is never shown. A plain
``ValueError`` of a library function is its refusal of an argument, and a
command runs for the operator on the operator's own machine, so its text is
shown as a ``bad_request``. The text of ``--question`` goes to the store's
``asks`` table only and is never printed.

Every side-module command passes the exclusion ledger of the install
(``app.exclusions``) to the function it calls, or filters with it before
printing: an ingest skips an excluded address, an export leaves it out, and
``cite`` and ``trail`` drop a pointer to it.

These commands run in this process. They never pass ``worker=True``: that flag
is for the frontier worker, which skips the per-answer budget. ``ingest-warc``
reports refusals with their own text, which may name the operator's folders;
it is a local command and must never be exposed through an HTTP route.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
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
    "ingest-dmoz",
    "ingest-wikipedia",
    "topicindex",
    "profile",
    "cite",
    "trail",
    "eval",
)

# The largest JSON or trail file a command reads, in bytes.
MAX_INPUT_BYTES = 20_000_000
UNREADABLE_FILE = "the input file could not be read"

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

    sub = commands.add_parser("ingest-dmoz", help="read a local DMOZ directory dump")
    sub.add_argument("path", metavar="PATH")
    sub.add_argument("--snapshot-date", metavar="D", default=None, help="the dump's day")

    sub = commands.add_parser("ingest-wikipedia", help="read a local Wikipedia dump")
    kinds = sub.add_subparsers(dest="what", metavar="KIND", required=True)
    part = kinds.add_parser("citations", help="dated citations of an article dump")
    part.add_argument("path", metavar="PATH")
    part.add_argument("--gold", metavar="DIR", required=True, help="the gold folder")
    part.add_argument("--wiki", default="enwiki")
    part = kinds.add_parser("links", help="an externallinks SQL dump")
    part.add_argument("path", metavar="SQL")
    part.add_argument("--page-sql", metavar="PAGE_SQL", required=True)
    part.add_argument("--dump-date", metavar="D", required=True)
    part.add_argument("--first-seen", metavar="FILE", default=None)
    part.add_argument("--gold", metavar="DIR", required=True, help="the gold folder")
    part.add_argument("--wiki", default="enwiki")

    sub = commands.add_parser("topicindex", help="export the topic index, or look a key up")
    kinds = sub.add_subparsers(dest="what", metavar="ACTION", required=True)
    part = kinds.add_parser("export", help="write the evidence as an index folder")
    part.add_argument("out", metavar="OUT")
    part.add_argument("--profile", choices=("public", "private"), default="public")
    part.add_argument("--resolutions", metavar="FILE", default=None)
    part.add_argument("--publish-resolutions", action="store_true")
    part = kinds.add_parser("lookup", help="the records of one urlkey in a CDXJ index")
    part.add_argument("index", metavar="INDEX")
    part.add_argument("urlkey", metavar="URLKEY")
    part.add_argument("--from", dest="date_from", metavar="TS", default=None)
    part.add_argument("--to", dest="date_to", metavar="TS", default=None)

    sub = commands.add_parser("profile", help="check the model profiles")
    kinds = sub.add_subparsers(dest="what", metavar="ACTION", required=True)
    part = kinds.add_parser("check", help="why a profile may not be used in the configured mode")
    part.add_argument("profile_id", metavar="PROFILE_ID", nargs="?", default=None)

    sub = commands.add_parser("cite", help="citations for the pointers in a JSON file")
    sub.add_argument("file", metavar="FILE")
    sub.add_argument("--format", dest="fmt", choices=("csl", "bibtex", "text"), required=True)
    sub.add_argument("--accessed", metavar="D", default=None)

    sub = commands.add_parser("trail", help="read or write a trail file")
    kinds = sub.add_subparsers(dest="what", metavar="ACTION", required=True)
    part = kinds.add_parser("import", help="read a trail file (JSON or CSV)")
    part.add_argument("file", metavar="FILE")
    mode_option(part)
    part = kinds.add_parser("export", help="write a trail in another format")
    part.add_argument("file", metavar="FILE", nargs="?", default=None)
    part.add_argument("--answer", metavar="ANSWER_ID", default=None)
    part.add_argument("--hit", metavar="HIT_ID", default=None)
    part.add_argument("--name", default="Trail")
    part.add_argument(
        "--format", dest="fmt", choices=("json", "csv", "markdown", "cite"), required=True
    )
    part.add_argument("--include-notes", action="store_true")
    mode_option(part)

    commands.add_parser(
        "eval", help="run, score and report evaluations (see: pastsearch eval --help)"
    )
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


def _failed(
    exc: BaseException,
    *,
    coverage: Coverage | None = None,
    request: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The error envelope of a command for what its library call raised.

    A plain ``ValueError`` there is the library refusing an argument of the
    command line, so it is shown as a ``bad_request`` with its text
    (``envelope.as_bad_request``). Everything else maps as
    ``envelope.from_exception`` maps it.
    """
    return envelope.from_exception(envelope.as_bad_request(exc), coverage=coverage, request=request)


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
        return _failed(exc, coverage=cov, request=request)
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
        return _failed(exc, coverage=cov, request=request)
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
        return _failed(exc, coverage=cov, request=request)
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
        return _failed(exc, request=request)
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
        return _failed(exc, request=request)
    return envelope.ok(report, request=request)


# ------------------------------------------------- the side modules' commands


def _read_input(path: str) -> str:
    """The text of a local input file (UTF-8, at most ``MAX_INPUT_BYTES``); ``BadRequest`` if not."""
    try:
        target = Path(path)
        if target.stat().st_size > MAX_INPUT_BYTES:
            raise envelope.BadRequest(f"the input file is larger than {MAX_INPUT_BYTES} bytes")
        return target.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        raise envelope.BadRequest(UNREADABLE_FILE) from None


def _ingest_dmoz(app: App, args: argparse.Namespace, mode: str) -> dict[str, Any]:
    from pastsearch.sources import dmoz

    request = {"tool": "ingest-dmoz", "snapshot_date": args.snapshot_date}
    try:
        report = dmoz.ingest(
            args.path,
            app.cfg.data_root,
            is_excluded=app.exclusions.is_excluded,
            snapshot_date=args.snapshot_date,
        )
    except Exception as exc:
        return _failed(exc, request=request)
    return envelope.ok(report.to_dict(), request=request)


def _first_seen(path: str) -> dict[tuple[int, str], str]:
    """``--first-seen FILE``: JSON Lines of ``{"page_id", "url", "first_seen"}`` as a mapping.

    ``first_seen`` is the day ("YYYY-MM-DD") the link was first seen on the
    page. ``BadRequest`` for a line that is not such an object; the day itself
    is checked by the ingest.
    """
    found: dict[tuple[int, str], str] = {}
    for number, line in enumerate(_read_input(path).splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if (
            not isinstance(row, dict)
            or isinstance(row.get("page_id"), bool)
            or not isinstance(row.get("page_id"), int)
            or not isinstance(row.get("url"), str)
            or not isinstance(row.get("first_seen"), str)
        ):
            raise envelope.BadRequest(
                f"--first-seen line {number} must be an object with page_id, url and first_seen"
            )
        found[(row["page_id"], row["url"])] = row["first_seen"]
    return found


def _ingest_wikipedia(app: App, args: argparse.Namespace, mode: str) -> dict[str, Any]:
    from pastsearch.eval import gold
    from pastsearch.sources import wikipedia

    request: dict[str, Any] = {"tool": "ingest-wikipedia", "what": args.what, "wiki": args.wiki}
    try:
        # The held-out articles of the gold set never reach the evidence (contract 4.4).
        holdout = gold.holdout_ids(args.gold)
        if args.what == "citations":
            report = wikipedia.ingest_citations(
                args.path,
                app.cfg.data_root,
                holdout_ids=holdout,
                is_excluded=app.exclusions.is_excluded,
                wiki=args.wiki,
            )
        else:
            request["dump_date"] = args.dump_date
            report = wikipedia.ingest_links(
                args.path,
                app.cfg.data_root,
                page_titles=wikipedia.load_page_titles(args.page_sql),
                dump_date=args.dump_date,
                is_excluded=app.exclusions.is_excluded,
                holdout_ids=holdout,
                first_seen=_first_seen(args.first_seen) if args.first_seen else None,
                wiki=args.wiki,
            )
    except Exception as exc:
        return _failed(exc, request=request)
    data = report.to_dict()
    data["holdout_ids"] = len(holdout)
    return envelope.ok(data, request=request)


def _topicindex(app: App, args: argparse.Namespace, mode: str) -> dict[str, Any]:
    if args.what == "lookup":
        return _topicindex_lookup(app, args)
    from pastsearch import joins
    from pastsearch.topicindex import export

    request = {
        "tool": "topicindex export",
        "profile": args.profile,
        "publish_resolutions": args.publish_resolutions,
    }
    try:
        manifest = export.export(
            args.out,
            data_root=app.cfg.data_root,
            exclusions=app.exclusions,
            sources=app.sources,
            profile=args.profile,
            resolutions=args.resolutions,
            publish_resolutions=args.publish_resolutions,
            clock=app.wall_clock,
            git_commit=joins.git_commit(),
        )
    except Exception as exc:
        return _failed(exc, request=request)
    return envelope.ok({"manifest": manifest.to_dict()}, request=request)


def _topicindex_lookup(app: App, args: argparse.Namespace) -> dict[str, Any]:
    from pastsearch.topicindex.cdxj import CdxjIndex

    request = {
        "tool": "topicindex lookup",
        "urlkey": args.urlkey,
        "window": {"from": args.date_from, "to": args.date_to},
    }
    try:
        records = CdxjIndex(args.index).lookup(args.urlkey, args.date_from, args.date_to)
        # An index file may be older than the ledger: nothing excluded today is printed.
        kept = [
            {"urlkey": record.urlkey, "timestamp": record.timestamp, "fields": record.fields}
            for record in records
            if not app.exclusions.is_excluded(record.urlkey, record.timestamp)
        ]
    except Exception as exc:
        return _failed(exc, request=request)
    return envelope.ok({"urlkey": args.urlkey, "records": kept}, request=request)


def _profile(app: App, args: argparse.Namespace, mode: str) -> dict[str, Any]:
    from pastsearch.ai.profile import check_fit

    request = {"tool": "profile check", "profile_id": args.profile_id, "mode": app.cfg.mode}
    try:
        profiles = app.profiles()
        chosen = (
            profiles if args.profile_id is None else {args.profile_id: app.profile(args.profile_id)}
        )
        today = datetime.fromtimestamp(app.wall_clock(), UTC).strftime("%Y-%m-%d")
        checked = {}
        for profile_id, profile in chosen.items():
            problems = check_fit(profile, app.cfg.mode, today=today)
            checked[profile_id] = {
                "fits": not problems,
                "problems": [{"code": p.code, "message": p.message} for p in problems],
            }
    except Exception as exc:
        return _failed(exc, request=request)
    return envelope.ok({"mode": app.cfg.mode, "profiles": checked}, request=request)


def _pointers_in(text: str) -> list[Mapping[str, Any]]:
    """The pointers of a JSON document: a list of objects, or an object with a ``pointers`` list."""
    try:
        document = json.loads(text)
    except ValueError:
        raise envelope.BadRequest("the input file is not valid JSON") from None
    if isinstance(document, dict):
        document = document.get("pointers")
    if not isinstance(document, list) or not all(isinstance(item, dict) for item in document):
        raise envelope.BadRequest(
            "the input file must hold a list of pointers, or an object with a pointers list"
        )
    return document


def _cite(app: App, args: argparse.Namespace, mode: str) -> dict[str, Any]:
    from pastsearch import cite

    request = {"tool": "cite", "format": args.fmt, "accessed": args.accessed}
    try:
        pointers = _pointers_in(_read_input(args.file))
        kept = []
        for pointer in pointers:
            url = pointer.get("url")
            if not isinstance(url, str):
                raise envelope.BadRequest("every pointer needs a url")
            if not app.exclusions.is_excluded(url, pointer.get("capture_ts")):
                kept.append(pointer)
        text = cite.cite(kept, args.fmt, accessed=args.accessed)
    except Exception as exc:
        return _failed(exc, request=request)
    data = {
        "format": args.fmt,
        "text": text,
        "pointers": len(kept),
        "excluded": len(pointers) - len(kept),
    }
    return envelope.ok(data, request=request)


def _pointer_dict(pointer: Any) -> dict[str, Any]:
    data = asdict(pointer)
    data["labels"] = list(pointer.labels)
    return data


def _trail(app: App, args: argparse.Namespace, mode: str) -> dict[str, Any]:
    from pastsearch import joins, trailfile

    request: dict[str, Any] = {"tool": f"trail {args.what}", "mode": mode}
    try:
        if args.what == "export" and args.answer is not None:
            from pastsearch.trails import trails

            # The next steps of one hit, which trails() keeps to the answer's own addresses.
            request.update(answer=args.answer, hit=args.hit, format=args.fmt)
            steps = trails(app, args.answer, args.hit, mode=mode)
            created = datetime.fromtimestamp(app.wall_clock(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            trail = joins.trail_from_records(args.name, steps, created_at=created)
            # The answer passed this mode's gates when it was given; only the ledger
            # can have changed since, so only the ledger is asked again.
            visible = [
                pointer
                for pointer in trail.pointers
                if not app.exclusions.is_excluded(pointer.url, pointer.capture_ts)
            ]
        else:
            trail = trailfile.import_trail(_read_input(args.file))
            visible = trailfile.visible_pointers(
                trail, is_excluded=app.exclusions.is_excluded, mode=mode, sources=app.sources
            )
        hidden = len(trail.pointers) - len(visible)
        if args.what == "import":
            data: dict[str, Any] = {
                "name": trail.name,
                "created_at": trail.created_at,
                "pointers": [_pointer_dict(pointer) for pointer in visible],
                "skipped": list(trail.skipped),
                "hidden": hidden,
            }
        else:
            request["format"] = args.fmt
            shown = trailfile.Trail(trail.name, visible, trail.created_at)
            data = {
                "format": args.fmt,
                "text": trailfile.export_trail(shown, args.fmt, args.include_notes),
                "pointers": len(visible),
                "hidden": hidden,
            }
    except Exception as exc:
        return _failed(exc, request=request)
    return envelope.ok(data, request=request)


_HANDLERS: dict[str, Handler] = {
    "search-past": _search_past,
    "search": _search,
    "fetch": _fetch,
    "history": _history,
    "host-as-of": _host_as_of,
    "ingest-delicious": _ingest_delicious,
    "ingest-warc": _ingest_warc,
    "ingest-dmoz": _ingest_dmoz,
    "ingest-wikipedia": _ingest_wikipedia,
    "topicindex": _topicindex,
    "profile": _profile,
    "cite": _cite,
    "trail": _trail,
}


# --------------------------------------------------------------------- main


def _print(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _eval_arguments(words: Sequence[str]) -> list[str] | None:
    """The arguments after ``eval`` when that is the command; None for every other command line.

    The options before the command (``--config PATH``, ``--config=PATH``) are
    skipped; ``eval`` reads no configuration, so they change nothing there.
    """
    index = 0
    while index < len(words):
        word = words[index]
        if word == "--config":
            index += 2
        elif word.startswith("--config="):
            index += 1
        else:
            break
    if index < len(words) and words[index] == "eval":
        return list(words[index + 1 :])
    return None


def main(argv: list[str] | None = None) -> int:
    """Run the command line; returns the exit status (0 ok, 1 an error envelope, 2 usage).

    A usage error (argparse) exits with status 2. A configuration that cannot
    be read prints one line on stderr and returns 2. Every other outcome is an
    envelope on stdout. Never prints a stack trace for a library failure.
    ``eval`` is forwarded whole to ``pastsearch.eval.run.main`` and returns
    its status (0, or 2 when its input is refused).
    """
    words = list(sys.argv[1:] if argv is None else argv)
    forwarded = _eval_arguments(words)
    if forwarded is not None:
        from pastsearch.eval import run as eval_run

        return eval_run.main(forwarded)
    parser = _parser()
    args = parser.parse_args(words)
    if args.command is None:
        parser.print_help(sys.stderr)
        return 2
    if args.command == "history" and (args.url is None) == (args.answer is None):
        parser.error("history takes a URL or --answer and --hit, not both and not neither")
    if args.command == "history" and (args.answer is None) != (args.hit is None):
        parser.error("history --answer and --hit go together")
    if args.command == "trail" and args.what == "export":
        if (args.file is None) == (args.answer is None):
            parser.error(
                "trail export takes a FILE or --answer and --hit, not both and not neither"
            )
        if (args.answer is None) != (args.hit is None):
            parser.error("trail export --answer and --hit go together")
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
