"""The local lane: full-text search over what the store already holds.

It reads the store's full-text index (pages fetched, ingested from bulk
collections or saved earlier) for the question's words in the question's
window, and returns one ``models.Hit`` per stored page, best match first.
Every hit carries the store row id in ``extra["page_id"]``, through which the
answer and trails read the text, and the declared bulk input the page came
from in ``extra["input_id"]`` when it has one.

``Page.source`` stays as stored (``wayback``, ``live``, ``bulk`` and so on);
``finish_hits`` later checks both that source and the lane ``local`` against
the licence gate.

The lane never sends a request: it does not touch ``app.net``, ever. It needs
no clock either; the tool that runs it times it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pastsearch.lanes import LaneResult, check_search_args, result_from_exception
from pastsearch.models import Hit
from pastsearch.net import PastsearchError
from pastsearch.util import DateLike

if TYPE_CHECKING:
    from pastsearch.app import App

__all__ = ["LocalLane"]


class LocalLane:
    """The ``local`` search lane (source id ``local``; not remote).

    Built with the app (``LocalLane(app)``); it keeps the app and reads only
    ``app.store``.
    """

    name = "local"
    source_id = "local"
    remote = False

    def __init__(self, app: App) -> None:
        """Keep ``app``; nothing is read or opened here."""
        self._app = app

    def available(self, app: App) -> tuple[bool, str]:
        """Always ``(True, "")``: the store is always there, if perhaps empty."""
        return True, ""

    def search(self, query: str, date_from: DateLike, date_to: DateLike, limit: int) -> LaneResult:
        """The stored pages that match ``query`` in the window, best first, at most ``limit``.

        Raises ``ValueError`` for a query that is empty after strip or over
        500 characters, a ``limit`` outside 1..500, or a bad window
        (``lanes.check_search_args``). Otherwise returns a ``LaneResult``
        with status ``"searched"`` and ``window`` the pair of dates of
        ``Window.to_dict()``. Each hit is ``Hit(page, lane="local",
        score=page.relevance or 0.0, extra={"page_id": id})``, with
        ``"input_id"`` added when the row names its input. The window rules
        and the query syntax are the store's (``Store.search_fts_ids``): a
        page is in the window when its dateline or its capture time is. A
        ``PastsearchError`` becomes a ``LaneResult`` via
        ``result_from_exception``. No request is ever sent.
        """
        text, window, count = check_search_args(query, date_from, date_to, limit)
        store = self._app.store
        try:
            rows = store.search_fts_ids(text, count, window.raw_from, window.raw_to)
            hits: list[Hit] = []
            for page_id, page in rows:
                extra: dict[str, Any] = {"page_id": page_id}
                info = store.page_info(page_id)
                if info is not None and info["input_id"] is not None:
                    extra["input_id"] = info["input_id"]
                hits.append(Hit(page=page, lane="local", score=page.relevance or 0.0, extra=extra))
        except PastsearchError as exc:
            return result_from_exception(exc)
        bounds = window.to_dict()
        return LaneResult(hits, "searched", window=(bounds["from"], bounds["to"]))
