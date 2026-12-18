# Running and deploying the server

This page is for the operator: the person who runs a pastsearch install. It covers starting the
server, what it refuses to do, tokens, modes, limits, what it keeps, and the Docker files. The
routes themselves are in [api.md](api.md), the MCP endpoint in [mcp.md](mcp.md) and the
companion page in [companion.md](companion.md).

## Starting the server

One process serves everything on one port: the companion page at `/`, the HTTP API under
`/v1/`, the OpenAPI document at `/v1/openapi.json`, the MCP endpoint at `/mcp` and the
OpenAI-compatible endpoint at `/v1/chat/completions`.

```
pastsearch serve [--host H] [--port N] [--mode shared|local] [--check]
pastsearch demo  [--host H] [--port N] [--mode shared|local] [--check]
```

`serve` and `demo` are added to the `pastsearch` command when the serving layer is merged. Until
then the same commands are:

```
python -m pastsearch.serve [--host H] [--port N] [--mode shared|local] [--check]
python -m pastsearch.mock  [--host H] [--port N] [--mode shared|local] [--check]
```

- `serve` reads the install's configuration (the YAML file named by `PASTSEARCH_CONFIG`, then
  `PASTSEARCH_<NAME>` variables; see `pastsearch/config.py`). `--host`, `--port` and `--mode`
  replace `bind_host`, `bind_port` and `mode` for this run.
- `demo` serves the same application over invented pages on example.com, example.org and
  example.net, from a temporary folder that is removed when it stops. It sends no request to
  any archive. Its defaults are `127.0.0.1`, port `8000` and shared mode.
- `--check` checks the configuration, prints the banner and stops without serving.

The exit code is 0 after the server stops (or after `--check`), and 2 when the configuration
cannot be loaded or is refused.

## What the server refuses at start

Before it binds the port, the server asks `mode.check_startup` whether the configuration is
safe. It refuses to start, prints each problem and exits with 2 when:

- the bind address is not a loopback address and no token is configured ("a public bind
  requires a token"): anyone who can reach the port could use the server and spend the
  install's daily allowance of requests to the Internet Archive;
- the mode is local on such a bind without a token ("local mode on a non-loopback bind requires
  a token"): local mode would then rest on nothing;
- `require_token` is on and no token is configured: nobody could call.

A token here is the operator's own token (`PASTSEARCH_TOKEN` in the environment, at least 32
characters) or an issued token that is not revoked. When the bind is the problem, the server
also prints: "pastsearch: bind to 127.0.0.1, or set PASTSEARCH_TOKEN (at least 32 characters)
in the environment".

## The banner

On start the server prints what it is doing. For the demo:

```
pastsearch <version>: serving http://127.0.0.1:8000/ in shared mode
  companion http://127.0.0.1:8000/   API http://127.0.0.1:8000/v1/   OpenAPI http://127.0.0.1:8000/v1/openapi.json   MCP http://127.0.0.1:8000/mcp   OpenAI-compatible http://127.0.0.1:8000/v1/chat/completions
  switched off: full page text (local mode only), host_as_of (local mode only), live web fetch (local mode only), Delicious and Hacker News lanes (licence; local mode only), frontier worker, CORS, model pastsearch-librarian
  tokens: operator token not set, 0 issued token(s) live; require_token off
  questions: not stored (asks_retention_days is 0)
  demo: every page and result here is invented; nothing is fetched from any archive
```

The lines say the address and mode, where each endpoint is, what is switched off and why, how
many tokens are live (never a token itself), and whether questions are kept (see
[Questions](#questions)). A local-mode server adds one more line, a warning: "local mode: a
request that reaches this port from this machine with no forwarding header is served as the
operator; never put a proxy or a tunnel in front of a local-mode server".

## Tokens

There are two kinds of token, both sent as `Authorization: Bearer <token>`:

- **The operator's own token**, `PASTSEARCH_TOKEN` in the server's environment, at least 32
  characters. Make one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. It
  is compared as a SHA-256 digest in constant time and is never stored, printed or logged. It
  gives local mode on a local-mode server from anywhere (see [api.md](api.md#modes-shared-and-local)).
- **Issued tokens**, one per caller (a person, a program, a front end), each with a plan:

```
pastsearch token create LABEL [--plan free|research|commercial]
pastsearch token list
pastsearch token revoke ID
pastsearch token usage YYYY-MM
```

The `token` commands are added to the `pastsearch` command when the serving layer is merged.
Until then, `pastsearch.serve` has the same helpers:

```
python -c "from pastsearch import serve; from pastsearch.config import load_config; print(serve.token_create(load_config(), 'front-end')['token'])"
```

A new token is shown once and only its hash is kept; `list` shows ids, labels, plans and dates,
never a token. Revoking takes effect at the next request. `usage` gives, per token, plan and
route, the number of calls, results and requests to the archives in a month; it never holds a
question or an address.

A token the server did not issue, or one that was revoked, is refused with 401. It is never
treated as "no token".

## Local mode is for one machine

A server configured with `mode: local` serves a request in local mode (full page text,
`host_as_of`, the live web, the Delicious and Hacker News lanes) only when the request carries
no forwarding header of any kind (`Forwarded`, `Via`, `X-Real-IP`, any `X-Forwarded-*` and the
others listed in `pastsearch/mode.py`, even an empty one), and either

- it presents the operator's own token, or
- no token is configured at all, and the request comes from a loopback address and names this
  machine in every `Host`, `Origin` and `Referer` header.

Every other request is served in shared mode. Once any token exists (the operator's or an
issued one), only the operator's token gives local mode.

So a request that reaches the port from this machine with no forwarding header is the operator.
A tunnel, or a reverse proxy that is not set to add `X-Forwarded-For` (nginx's `proxy_pass` alone
adds none, and sends the upstream's own name as `Host`), makes every remote caller look like
that. The server cannot see the difference. **A server reached through a proxy or a tunnel runs
in shared mode** (`mode: shared`), or at least has a token configured, so that loopback alone no
longer gives local mode.

A request made by another web site through the operator's browser (a link, an image, a form on
a page the operator visits) is refused in local mode with 403 `forbidden_mode`: the browser marks
such a request with a `Sec-Fetch-Site` header other than `same-origin` or `none`, and the server
refuses it when it has no `Origin` header and no operator token. The residual: a browser too old
to send `Sec-Fetch-Site`.

## Reverse proxies and `trusted_proxies`

A server open to the internet belongs behind a reverse proxy. The proxy must add
`X-Forwarded-For`, and `trusted_proxies` must name the address the proxy's connections come
from (an address or a network; default `127.0.0.1`). uvicorn then reads the real client's
address from that header, so the anonymous plan's limits and the per-caller limits count each
real client (by its /24 or /48 network, never stored as an address). The forwarding header
stays in the request, so every proxied request is served in shared mode.

In the compose deployment every connection arrives from the Docker network's gateway address,
not 127.0.0.1: until `trusted_proxies` names that address or network, all anonymous callers
share one limit and one per-caller share, because they all appear as one address.

## Limits

**Plans.** Every caller has a plan with a limit per minute and per day (0 means none), counted
across every route, the MCP endpoint and the chat endpoint together. The defaults:

| Plan | Per minute | Per day | Who |
|---|---|---|---|
| `anonymous` | 30 | 2000 | callers with no token, counted by network prefix (/24 or /48) |
| `free` | 60 | 10000 | issued tokens, by default |
| `research` | 120 | 50000 | issued tokens |
| `commercial` | 300 | 200000 | issued tokens |
| `operator` | 0 | 0 | the operator's token, and local mode without a token |

They are set under `plans:` in the YAML file. Past a limit a caller gets 429 `rate_limited`
with `Retry-After`, before any work is done.

**The serving settings.** These are added to the configuration when the serving layer is merged
(keys of the YAML file, or `PASTSEARCH_<NAME>` variables such as `PASTSEARCH_API_QUEUE_MAX`, lists
comma-separated); until then the defaults apply.

| Setting | Default | What it bounds |
|---|---|---|
| `api_queue_max` | 32 | tool calls waiting or running; the next caller gets 429 `rate_limited` ("the server is busy; try again in a moment") with `Retry-After: 1` |
| `api_caller_concurrency` | 4 | calls in flight for one caller other than the operator; the next gets 429 ("too many of your requests are running at once; wait for one to finish") |
| `api_caller_upstream_per_day` | 100 | requests to the Internet Archive one caller other than the operator may cause in a UTC day, through `search_past`, `fetch`, `history` and `host_as_of`; 0 turns it off |
| `api_connection_max` | 200 | connections and tasks uvicorn holds at once (`limit_concurrency`); past it uvicorn itself answers 503 with a plain-text body |
| `api_max_body_bytes` | 262144 | the size of a request body; a larger one is 400 (413 on `/mcp`) |
| `api_deadline_seconds` | 90 | the time one call may take from when it was queued; then 504 `timeout` |
| `cors_origins` | none | origins allowed to call from a browser; empty means CORS is off |
| `openai_extractive_modes` | shared, local | modes in which the model `pastsearch-extractive` is served |
| `openai_librarian_modes` | local | modes in which the model `pastsearch-librarian` is served, once it is built |
| `trusted_proxies` | 127.0.0.1 | addresses whose `X-Forwarded-For` uvicorn believes |

`api_caller_upstream_per_day` protects `daily_wayback_requests`, the install's own daily
allowance of requests to the Wayback Machine (1000 by default): without it, one anonymous caller
inside its plan's limits could spend the whole day's allowance in a few minutes with `fetch`.
Once a caller has used its share, those four tools answer it with 429 ("your share of today's
requests to the archives is used up; it resets at 00:00 UTC") until midnight UTC, while the
other six tools, which read only this install's store, keep answering. The share is checked
before a call and counted after it, so a caller can pass it by at most what its calls in flight
spend (`api_caller_concurrency` times `per_answer_cap`, 24 by default).

uvicorn alone bounds neither the connections of one client nor slow requests. A server open to
the internet belongs behind a reverse proxy that limits connections per client and cuts slow
requests, with `trusted_proxies` naming that proxy.

The daily allowances of the other lanes and of CDX rows (`daily_cdx_rows`) are shared by all
callers of a server. They are enforced by the retrieval code, not shared out per caller.

## Throughput

**One server serves one tool call at a time.** Every call that touches the install's store runs
on one worker thread, so calls queue: at most `api_queue_max` (32) waiting or running. A slow
call holds the queue: a `search_past` whose remote lane times out takes up to 15 seconds, and
requests to the Internet Archive are paced for the whole process (the CDX, availability and
timemap APIs at 24 a minute, page fetches at 2 a second). The chat endpoint's answers run on
their own 8 threads and wait on the same worker; a ninth chat request at once gets 429 with
`Retry-After: 1`. Raising throughput means running more processes against separate data roots;
the Archive's pace is per process by design.

## Not a proxy

A shared server never fetches an address a caller names from the live web. In shared mode:

- the live web step of `fetch` and the check of live pages in `search_past` do not run;
- the server reaches only the archive services: `archive.org` and its subdomains,
  `index.commoncrawl.org`, `data.commoncrawl.org` and `arquivo.pt`;
- an address on a private network (`localhost`, a private suffix such as `.local`, a
  single-label name, an IP address that is not global, the short and whole-number forms of IPv4)
  is refused with 403 before anything is looked up;
- in both modes, an address with a dot segment (`/./` or `/../`, written out or percent-encoded),
  a backslash or a control character is refused with 400, because the HTTP client would collapse
  it into a request for another endpoint of web.archive.org;
- every shared answer is checked before it leaves for rows of sources that may not be served on a
  shared server, and withheld (500 `internal`) if it has any.

The residual: a redirect issued by one of those archive services is followed one hop at a time,
each hop counted and paced by its own host. The server never follows an address a caller
supplied, but the network layer has no list of allowed hosts of its own: the guarantee rests on
which calls the serving layer makes, and on the tests that prove it with a transport that fails
on any other host.

## Logs

uvicorn's access log is off, because it would print query strings, and a query string can hold a
question. The `httpx`, `httpcore`, `fastmcp` and `mcp` loggers are held at WARNING or above,
because `httpx` logs the full address of every request at INFO, and the search lanes put the
question into such addresses. pastsearch's own log lines name tools, routes, modes, statuses,
error kinds, exception types, counts and durations, never a question, an address from a caller,
a header value or a token.

## Questions

`search_past` keeps the question of each call in the install's own store for
`asks_retention_days` days (30 by default), for the operator's review, in every mode. With
`asks_retention_days: 0` no question is written. The other tools, the chat endpoint and the
logs keep no question; usage is counted per route with no question text.

The server says what it does:

- the banner prints either "questions: not stored (asks_retention_days is 0)" or "questions:
  each search_past question is kept N day(s) in this install's store for the operator's review;
  set asks_retention_days: 0 to store none";
- the `coverage` tool reports the number as `questions_kept_days`;
- the companion page shows it to every visitor next to the ask box.

The example configuration for the container, `deploy/config.example.yaml`, sets
`asks_retention_days: 0`. A shared server should keep it at 0 unless its users are told
otherwise. A plain `pastsearch serve` on a shared configuration keeps questions for 30 days unless
the operator sets 0.

## Docker

The image has not been built on the machine where this was written: Docker is not available there.
The files are checked by the test suite (they parse, and every path, option and setting they name
exists), but they have not been run.

| File | What it is |
|---|---|
| `deploy/Dockerfile` | Python 3.12 slim, a non-root user (uid 10001), the package installed from the repository, `python -m pastsearch.serve` as the command, a health check on `/healthz` |
| `deploy/compose.yaml` | one service, published on `127.0.0.1:8000` only, shared mode, frontier worker off, named volumes for the data (`/data`) and the exclusion ledger (`/ledger`), a read-only root file system, no new privileges, every capability dropped |
| `deploy/.env.example` | the environment: `PASTSEARCH_TOKEN`, `PASTSEARCH_CONTACT` and `PASTSEARCH_LEDGER_KEY`, all empty |
| `deploy/config.example.yaml` | the settings, mounted read-only at `/config/config.yaml`; questions not kept, Hacker News and Delicious lanes off; the serving settings commented out until the merge |

To run it:

1. Copy `deploy/.env.example` to `deploy/.env` (never commit it) and fill in
   `PASTSEARCH_TOKEN` (at least 32 characters) and `PASTSEARCH_CONTACT` (how the Internet
   Archive can reach the operator; it is sent in the User-Agent of every request).
2. Read `deploy/config.example.yaml` and change what the install needs.
3. From the `deploy` folder: `docker compose up -d --build`.

Inside the container the server binds `0.0.0.0`, which it treats as a public bind, so it refuses to
start without `PASTSEARCH_TOKEN`. The compose file publishes the port on 127.0.0.1 only; to serve
others, put a reverse proxy in front (see [Reverse proxies and
`trusted_proxies`](#reverse-proxies-and-trusted_proxies)).
