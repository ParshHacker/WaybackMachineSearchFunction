"""Ask a pastsearch server about rain barrels before 2005, with the Python client.

Start the demo first (``pastsearch demo``, or ``python -m pastsearch.mock`` before the
CLI has the command), then run ``python examples/python_client.py``. Everything the demo
returns is invented; against a real server the same code returns real pointers.

``main`` asks, in order: what the server can search (coverage), the topic in a period
(search_past), where to go next from the first hit (trails), the versions of that page
(history) and a short answer with exact quotes (answer_past). It prints a short summary
and returns the five envelopes by name. An error envelope is raised as an exception of
``pastsearch.client`` (for example ``RateLimitedError``, with ``retry_after_s``).
"""

from __future__ import annotations

from typing import Any

import httpx

from pastsearch.client import DEFAULT_BASE_URL, Client

QUESTION = "rain barrels"
DATE_TO = "2004"


def main(http: httpx.Client | None = None) -> dict[str, Any]:
    """Run the five calls against the server at DEFAULT_BASE_URL and return their envelopes
    under the keys coverage, search_past, trails, history and answer_past.

    ``http`` is an HTTP client to use instead of making one (the tests pass Starlette's
    TestClient on the demo). Raises the client's ApiError subclasses on an error envelope,
    and ValueError when the search finds no hit (there is then nothing to follow).
    """
    with Client(DEFAULT_BASE_URL, http=http) as client:
        coverage = client.coverage()
        print(f"mode: {coverage['data']['mode']}; tools: {', '.join(coverage['data']['tools'])}")

        found = client.search_past(QUESTION, date_to=DATE_TO)
        hits = found["data"]["hits"]
        print(f"{len(hits)} pages for {QUESTION!r} up to {DATE_TO}:")
        for hit in hits[:5]:
            print(f"  {hit['label']}  {hit['capture_ts']}  {hit['title'] or hit['url']}")
            print(f"      {hit['replay_url']}")
        if not hits:
            raise ValueError("no hit to follow; see the coverage block of the search_past envelope")

        first = hits[0]
        answer_id = found["data"]["answer_id"]
        trails = client.trails(answer_id, first["hit_id"])
        print(f"trails from the first page: {len(trails['data']['trails'])}")

        history = client.history(answer_id=answer_id, hit_id=first["hit_id"])
        print(f"versions of the first page: {len(history['data']['versions'])}")

        answer = client.answer_past(QUESTION, date_to=DATE_TO)
        print()
        print(answer["data"]["text"])

    return {
        "coverage": coverage,
        "search_past": found,
        "trails": trails,
        "history": history,
        "answer_past": answer,
    }


if __name__ == "__main__":
    main()
