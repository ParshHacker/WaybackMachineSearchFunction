# Examples

Small, runnable examples of calling a pastsearch server. Each one is run by the test suite
(`tests/test_docs_examples.py`) against the demo, so they keep working as the code changes.

## Start the demo

The demo serves the real application over invented pages on example.com, example.org and
example.net. It needs no network and no data of your own, and it fetches nothing from any
archive.

```
pastsearch demo
```

Until the `demo` command is added to the command line, the same server starts with:

```
python -m pastsearch.mock
```

It listens on `http://127.0.0.1:8000/`. Open that address in a browser to see the companion
page, or run the examples below from another terminal, in the repository root.

## The examples

| File | What it shows | Run it with |
|---|---|---|
| [curl.sh](curl.sh) | the HTTP API with curl: health, coverage, search_past by GET and by POST, search, timeline, answer_past, the OpenAI-compatible endpoint and the OpenAPI document | `sh examples/curl.sh` |
| [python_client.py](python_client.py) | the Python client (`pastsearch.client.Client`): coverage, search_past, trails and history of the first hit, answer_past | `python examples/python_client.py` |
| [openai_chat.py](openai_chat.py) | the OpenAI-compatible endpoint with plain `httpx`, one answer without streaming and one streamed | `python examples/openai_chat.py` |
| [mcp_client.json](mcp_client.json) | the configuration an MCP client needs to reach the server's MCP endpoint at `/mcp` | see [docs/mcp.md](../docs/mcp.md) |
| [openai_frontend.md](openai_frontend.md) | how to point a local model front end at the OpenAI-compatible endpoint | read it |

Every answer of the HTTP API is an envelope with the same keys: `ok`, `data`, `error`,
`coverage`, `warnings`, `request`, `api` and `version`. Read `coverage`: it says which
sources were searched, which were skipped and why. When nothing is found, that means it was
not found in the sources searched, not that it never existed.

The routes, their parameters and real answers from the demo are in
[docs/api.md](../docs/api.md).
