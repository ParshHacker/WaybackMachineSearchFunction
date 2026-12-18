"""The system under test, as the evaluation harness runs it: search and the extractive answer.

``eval.run.run_items`` calls a ``system(item)`` for each gold question and
writes what it returns as the item's run file (Track B contract 13.3). This
module is that function for pastsearch itself:

``make_system(app, run_mode)``
    A system over one ``App``. Run mode ``"hits"`` asks ``search.search_past``
    and returns its hits; ``"extractive"`` also asks
    ``answer_extractive.extractive_answer`` and returns its quotes as claims.
    The ``"librarian"`` mode needs a model and is not built here.
``hits`` and ``extractive``
    The same two systems over an ``App`` built from the configuration
    (``PASTSEARCH_CONFIG`` and the ``PASTSEARCH_*`` variables), for
    ``pastsearch eval run --system pastsearch.eval.system:hits``.

Each tool call is recorded through ``Coverage.record_call``, so the run file's
``calls`` has the shape of ``Coverage.to_dict()["calls"]``. The result has
every key of the run file but ``item_id`` and ``window``, which ``run_items``
adds. A question without a period is not searched: pastsearch answers
questions about the past, and the item gets an empty result that abstains.

Nothing here scores anything or reads the gold answers: an item is only its
question, its window and its pivot date.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from pastsearch.coverage import Coverage

if TYPE_CHECKING:
    from pastsearch.app import App
    from pastsearch.eval.gold import Item

__all__ = ["RUN_MODES", "extractive", "hits", "make_system"]

# The run modes this adapter can answer (eval.run.MODES also has "librarian").
RUN_MODES: tuple[str, ...] = ("hits", "extractive")

_RECORD_KEYS = ("url", "capture_ts", "dateline", "date_basis", "digest", "source", "title")


def _record(page: Mapping[str, Any], source_item: object) -> dict[str, Any]:
    record = {key: page.get(key) for key in _RECORD_KEYS}
    record["source_item"] = source_item if isinstance(source_item, str) else None
    record["urlkey"] = None
    for key in ("date_basis", "source"):
        if not isinstance(record[key], str):
            del record[key]
    return record


def _empty(answer: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "calls": [],
        "records": {},
        "hits": [],
        "answer": answer,
        "raw_answer": answer,
        "coverage": None,
        "wayback_requests": 0,
        "queue_writes": [],
    }


def _abstain() -> dict[str, Any]:
    return {"abstain": True, "premise_flag": None, "opening": None, "claims": []}


def make_system(
    app: App,
    run_mode: str = "hits",
    *,
    serve_mode: str | None = None,
    limit: int = 10,
) -> Callable[[Item], dict[str, Any]]:
    """The ``system(item)`` of ``eval.run.run_items`` over ``app``.

    ``run_mode`` is one of ``RUN_MODES``; ``serve_mode`` the mode the tools
    are asked in (``"shared"`` or ``"local"``; None: ``app.cfg.mode``);
    ``limit`` the number of hits asked for (1 to 100). ``ValueError`` for a
    ``run_mode`` outside ``RUN_MODES`` or a ``limit`` that is not a whole
    number in range; a bad ``serve_mode`` is refused by the tools, per item.

    The system returns, for one item, ``{"calls", "records", "hits",
    "answer", "raw_answer", "coverage", "wayback_requests", "queue_writes"}``:

    - ``hits``: the hits of ``search_past(question, from, to, limit,
      mode=serve_mode, pivot=item.pivot)``, each with an ``id`` (its hit id)
      naming its record;
    - ``records``: one per hit and per quoted page, with the page's address,
      dates, digest and source, and the hit's ``extra["source_item"]``;
    - ``coverage``: the search's coverage record, with ``calls`` replaced by
      the calls recorded here;
    - ``wayback_requests``: the remote requests the search used;
    - ``answer`` and ``raw_answer`` (run mode ``"extractive"``; None for
      ``"hits"``): one claim per quote of ``extractive_answer``, whose text is
      the quote, whose section is the quote's period label and whose evidence
      is the quoted page's record; it abstains when there is no quote;
    - ``queue_writes``: always empty, since neither tool queues a fetch.
    """
    if run_mode not in RUN_MODES:
        raise ValueError(f"run_mode must be one of {', '.join(RUN_MODES)}, got {run_mode!r}")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError(f"limit must be a whole number from 1 to 100, got {limit!r}")

    def system(item: Item) -> dict[str, Any]:
        from pastsearch.search import search_past

        mode = serve_mode if serve_mode is not None else app.cfg.mode
        wants_answer = run_mode == "extractive"
        if item.date_from is None and item.date_to is None:
            return _empty(_abstain() if wants_answer else None)

        ledger = Coverage(clock=app.clock)
        args = {
            "q": item.question,
            "date_from": item.date_from,
            "date_to": item.date_to,
            "limit": limit,
            "mode": mode,
        }
        found = search_past(
            app, item.question, item.date_from, item.date_to, limit, None, mode, pivot=item.pivot
        )
        records: dict[str, dict[str, Any]] = {}
        shown: list[dict[str, Any]] = []
        data = found.get("data") if found.get("ok") else None
        for number, hit in enumerate((data or {}).get("hits", []), start=1):
            record_id = hit.get("hit_id") or f"h{number}"
            extra = hit.get("extra") if isinstance(hit.get("extra"), Mapping) else {}
            records[record_id] = _record(hit, extra.get("source_item"))
            shown.append({**hit, "id": record_id})
        ledger.record_call("search_past", args, [hit["id"] for hit in shown])

        answer: dict[str, Any] | None = None
        if wants_answer:
            answer = _extractive(app, item, mode, limit, records, ledger)

        coverage = found.get("coverage")
        calls = ledger.to_dict()["calls"]
        if isinstance(coverage, Mapping):
            coverage = {**coverage, "calls": calls}
            used = coverage.get("remote", {}).get("used", 0)
        else:
            coverage, used = None, 0
        return {
            "calls": calls,
            "records": records,
            "hits": shown,
            "answer": answer,
            "raw_answer": answer,
            "coverage": coverage,
            "wayback_requests": used if isinstance(used, int) else 0,
            "queue_writes": [],
        }

    return system


def _extractive(
    app: App,
    item: Item,
    mode: str,
    limit: int,
    records: dict[str, dict[str, Any]],
    ledger: Coverage,
) -> dict[str, Any]:
    """The extractive answer as the run file's ``answer``; adds the quoted pages to ``records``."""
    from pastsearch.answer_extractive import extractive_answer

    args = {
        "question": item.question,
        "date_from": item.date_from,
        "date_to": item.date_to,
        "limit": limit,
        "mode": mode,
    }
    try:
        made = extractive_answer(
            app, item.question, item.date_from, item.date_to, mode, limit=min(limit, 100)
        )
    except ValueError:
        # The tool refused the question (too long, an unreadable window): no answer to give.
        ledger.record_call("extractive_answer", args, [])
        return _abstain()
    claims: list[dict[str, Any]] = []
    cited: list[str] = []
    for quote in (*made.period, *made.later_copies):
        if quote.text is None:  # a pointer: it names a page and quotes nothing
            continue
        record_id = quote.hit_id or f"q{quote.n}"
        if record_id not in records:
            stored = app.store.get_page(quote.page_id)
            records[record_id] = _record(
                {
                    "url": quote.url,
                    "capture_ts": quote.capture_ts,
                    "dateline": quote.dateline,
                    "date_basis": quote.date_basis,
                    "digest": stored.digest if stored is not None else None,
                    "source": stored.source if stored is not None else None,
                    "title": stored.title if stored is not None else None,
                },
                None,
            )
        cited.append(record_id)
        claims.append(
            {
                "text": quote.text,
                "section": quote.label,
                "evidence": [record_id],
                "quotes": [{"evidence": record_id, "text": quote.text}],
            }
        )
    ledger.record_call("extractive_answer", args, cited)
    return {
        "abstain": not claims,
        "premise_flag": None,
        "opening": made.opening,
        "claims": claims,
    }


def _configured(run_mode: str) -> Callable[[Item], dict[str, Any]]:
    """A system that builds one ``App`` from the configuration at its first item, and keeps it."""
    state: dict[str, Any] = {}

    def system(item: Item) -> dict[str, Any]:
        if "system" not in state:
            import atexit

            from pastsearch.app import App

            app = App()
            atexit.register(app.close)
            state["system"] = make_system(app, run_mode)
        return state["system"](item)

    return system


hits = _configured("hits")
hits.__doc__ = (
    "``make_system(App(), 'hits')``: for ``pastsearch eval run --system`` (see the module)."
)
extractive = _configured("extractive")
extractive.__doc__ = (
    "``make_system(App(), 'extractive')``: for ``pastsearch eval run --system`` (see the module)."
)
