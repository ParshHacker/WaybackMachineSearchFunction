"""Ask pastsearch's OpenAI-compatible endpoint one question, plain and streamed.

Start the demo first (``pastsearch demo``, or ``python -m pastsearch.mock``), then run
``python examples/openai_chat.py``. The model ``pastsearch-extractive`` involves no
language model: it answers with exact quotes from stored pages of the period, each with
its Wayback Machine link, and ends with the coverage statement.

The period goes in the ``pastsearch`` extension field of the request body. Without it the
server uses everything up to the end of the current year.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

BASE_URL = "http://127.0.0.1:8000"
MODEL = "pastsearch-extractive"
QUESTION = "How did people keep a sourdough starter alive?"
PERIOD = {"date_from": "2003", "date_to": "2006"}


def request_body(*, stream: bool) -> dict[str, Any]:
    """The chat request: one user message, the model, the period in the extension field."""
    return {
        "model": MODEL,
        "messages": [{"role": "user", "content": QUESTION}],
        "stream": stream,
        "pastsearch": dict(PERIOD),
    }


def read_stream(lines: list[str]) -> tuple[str, list[dict[str, Any]]]:
    """The text joined from the ``data:`` lines of a server-sent event stream, and the chunks.

    Raises ValueError when the stream does not end with ``data: [DONE]``.
    """
    chunks: list[dict[str, Any]] = []
    done = False
    for line in lines:
        if not line.startswith("data: "):
            continue
        payload = line[len("data: ") :]
        if payload == "[DONE]":
            done = True
            break
        chunks.append(json.loads(payload))
    if not done:
        raise ValueError("the stream ended without data: [DONE]")
    text = "".join(
        choice["delta"].get("content", "")
        for chunk in chunks
        for choice in chunk.get("choices", [])
    )
    return text, chunks


def main(http: httpx.Client | None = None) -> dict[str, Any]:
    """Post one non-streaming and one streaming chat request and return both results.

    Returns {"completion": <the chat.completion object>, "streamed_text": <the joined
    pieces>, "chunks": <the chat.completion.chunk objects>}. ``http`` is an HTTP client to
    use instead of making one (the tests pass Starlette's TestClient on the demo). Raises
    httpx.HTTPStatusError on an error status (the body is then an OpenAI-shaped error).
    """
    own = http is None
    client = httpx.Client(timeout=120.0, trust_env=False) if http is None else http
    url = f"{BASE_URL}/v1/chat/completions"
    try:
        response = client.post(url, json=request_body(stream=False))
        response.raise_for_status()
        completion = response.json()
        print(completion["choices"][0]["message"]["content"])

        with client.stream("POST", url, json=request_body(stream=True)) as streamed:
            streamed.raise_for_status()
            text, chunks = read_stream(list(streamed.iter_lines()))
        print(f"\n(streamed {len(chunks)} chunks, {len(text)} characters)")
    finally:
        if own:
            client.close()
    return {"completion": completion, "streamed_text": text, "chunks": chunks}


if __name__ == "__main__":
    main()
