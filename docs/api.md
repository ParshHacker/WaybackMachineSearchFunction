# The HTTP API

pastsearch answers questions about the web's past with dated pointers to archived pages. This page
describes its HTTP JSON API: the envelope every tool returns, who may call and in which mode, the
limits, what the server keeps, and then every route with its parameters, one `curl` example and
the answer the demo gives to it.

Every example on this page is run by the test suite (`tests/test_docs_examples.py`) against the
demo, and its answer is compared with the one printed here. To try them yourself, start the demo
(`pastsearch demo`, or `python -m pastsearch.mock` until the command line has it): it serves the
real application on `http://127.0.0.1:8000/` over invented pages on example.com, example.org and
example.net, with no network. The demo answers as a shared server answers an anonymous caller.

The same tools are served to AI systems over MCP ([mcp.md](mcp.md)) and to people by the companion
page ([companion.md](companion.md)). The machine-readable description of every route is the
OpenAPI document at `/v1/openapi.json`. Running a server is described in [deploy.md](deploy.md).

## The envelope

Every tool route (`/v1/<tool>`), `/healthz` and `/v1/tombstones/version` answer with the same JSON
object, the envelope, with these keys in this order:

| Key | What it holds |
|---|---|
| `ok` | `true` or `false` |
| `data` | the result (its shape is given per route below), or `null` on an error |
| `error` | `null`, or `{"kind", "message", "retry_after_s"}` on an error |
| `coverage` | what was searched and what was not: each lane or source with its status (`searched`, `skipped`, `failed`, `not_enabled`, ...), the reason, the number of hits, the time it took in milliseconds (`ms`) and the period; the exclusion ledger's version; notes |
| `warnings` | short sentences the caller should pass on (for example the period used when none was given) |
| `request` | the request as the server understood it (never a token) |
| `api` | `"v1"` |
| `version` | the pastsearch version that answered |

Read `coverage`. When nothing is found, that means it was not found in the sources searched, not
that it never existed.

The HTTP status follows `error.kind`:

| `error.kind` | Status | When |
|---|---|---|
| (none, `ok` is true) | 200 | every route |
| `bad_request` | 400 | a parameter is missing, unknown or out of range; the body is over the size limit; a refused address |
| `unauthorized` | 401 | the token is missing (on a server that requires one), malformed, unknown or revoked |
| `forbidden_mode` | 403 | the request's mode may not do this: `host_as_of` in shared mode; an address on a private network in shared mode; another web site's request to a local-mode server |
| `not_found` | 404 | an unknown route; no capture of the address; a hit that is not part of a current answer |
| `excluded` | 451 | the address is in the exclusion ledger |
| `rate_limited` | 429 | this server's own limits: the caller's plan, the queue, the caller's calls in flight, the caller's daily share of requests to the archives |
| `upstream_rate_limited` | 429 | an archive asked pastsearch to slow down |
| `cap_exceeded` | 429 | one call would need more than `per_answer_cap` (6) requests to the Internet Archive |
| `budget_exhausted` | 429 | a daily allowance of requests is spent; it resets at 00:00 UTC |
| `internal` | 500 | something failed inside the server (the message holds no detail); an answer that failed its own checks is withheld this way |
| `offline` | 503 | the server's network is down, so nothing was sent |
| `archive_busy` | 503 | another pastsearch process is the one that sends requests to the Internet Archive |
| `timeout` | 504 | an upstream request timed out, or the call ran past the server's deadline |

When `error.retry_after_s` is a number, the response also carries `Retry-After` with it: wait that
many seconds before trying again.

Two exceptions: a route called with a method it does not accept answers 405 with an `Allow` header
and a `bad_request` envelope, and `/v1/openapi.json`, `/v1/models`, `/v1/chat/completions` and
`/mcp` answer in their own formats (described in their sections).

Every response carries `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`,
`X-Frame-Options: DENY`, a `Content-Security-Policy` and `Cache-Control: no-store`. Browsers from
other sites may not call the API unless the operator names their origins (`cors_origins`).

## Calling a route

Every tool has the route `/v1/<tool>`. Read-only tools accept `GET` with query parameters and
`POST` with a JSON object as the body; `verify_answer` takes `POST` only. In a query string a list
is given by repeating the name (`lanes=local&lanes=arquivo`). An unknown parameter is refused with
`bad_request`, never ignored. A body may be at most `api_max_body_bytes` (256 KiB by default).

Dates (`date_from`, `date_to`, `when`) are `YYYY`, `YYYY-MM`, `YYYY-MM-DD`, an ISO date-time in UTC
or a 14-digit Wayback timestamp. A year or month given as `date_from` means its first day, and as
`date_to` its last day: `date_to=2004` means up to 2004-12-31.

## Modes: shared and local

A server runs in one of two modes, set by the operator (`mode` in the configuration):

- **shared** (the default): other people may call it. Answers are pointers (address, capture time,
  period label, Wayback Machine link) and short quotes. No full page text, no `host_as_of`, no
  request to the live web, and no lanes whose licence does not allow serving others (Delicious,
  Hacker News).
- **local**: the operator's own machine. Everything above is allowed.

A server configured for local mode still serves each request in local mode only when the request
carries no forwarding header of any kind (`X-Forwarded-For`, `Forwarded`, `Via` and the others
listed in `pastsearch/mode.py`), and either presents the operator's own token, or comes from a
loopback address, names this machine in every `Host`, `Origin` and `Referer` header, and no token
is configured at all. Every other request is served in shared mode. The mode is decided again for
every request; nothing a caller sends can raise it.

A request that another web site makes through the operator's browser (a link, an image, a form on
a page the operator visits) is refused by a local-mode server with 403 `forbidden_mode` ("local
mode does not answer requests made by other web sites"): browsers mark such requests with a
`Sec-Fetch-Site` header other than `same-origin` or `none`. The `coverage` tool says which mode
the caller got, and which tools that mode has.

## Tokens, plans and metering

A token is optional unless the server requires one (`require_token`). Send it as
`Authorization: Bearer <token>`. Tokens are issued by the operator (`pastsearch token create
<label>`, see [deploy.md](deploy.md)). A token the server did not issue, or a revoked one, is
refused with 401 `unauthorized` and `WWW-Authenticate: Bearer realm="pastsearch"`; it is never
treated as no token.

Every caller has a plan with a limit per minute and per day, counted across every route, the MCP
endpoint and the chat endpoint together, before any work is done. Past a limit the answer is 429
`rate_limited` ("too many requests for this caller's plan; wait retry_after_s seconds") with
`Retry-After`. A caller with no token is on the `anonymous` plan, counted by its network (the /24
of an IPv4 address or the /48 of an IPv6 address, kept only as a daily pseudonym). The default
plans:

| Plan | Per minute | Per day |
|---|---|---|
| `anonymous` | 30 | 2000 |
| `free` | 60 | 10000 |
| `research` | 120 | 50000 |
| `commercial` | 300 | 200000 |
| `operator` | no limit | no limit |

The operator's token, and a local-mode request without a token, are on the `operator` plan.

Usage is counted per token, plan, UTC day and route: calls, results and requests to the archives.
No question, query, address or token is part of the count.

## Limits per caller

Besides the plan, the server keeps each caller other than the operator to two more limits, so that
one caller cannot hold the queue or spend the install's whole daily allowance of requests to the
Internet Archive (`daily_wayback_requests`, 1000 by default):

| Setting | Default | Refusal |
|---|---|---|
| `api_caller_concurrency` | 4 | calls of one caller in flight at once; the next is 429 `rate_limited` "too many of your requests are running at once; wait for one to finish" |
| `api_caller_upstream_per_day` | 100 | requests to the Internet Archive one caller may cause in a UTC day, through `search_past`, `fetch`, `history` and `host_as_of`; once used, those four answer 429 `rate_limited` "your share of today's requests to the archives is used up; it resets at 00:00 UTC", with `retry_after_s` until midnight UTC. 0 turns this limit off |

The other six tools read only the install's own store and keep answering. A caller is a token, or
with no token the caller's network as above.

## Throughput

**One server serves one tool call at a time.** Every call that reads or writes the install's store
runs on one worker thread, so calls queue: at most `api_queue_max` (32 by default) waiting or
running, and the next one gets 429 `rate_limited` ("the server is busy; try again in a moment")
with `Retry-After: 1`. Each call must finish within `api_deadline_seconds` (90 by default) of when
it was queued, or the caller gets 504 `timeout`. A slow call holds the queue: a `search_past`
whose remote lane times out takes up to 15 seconds, and requests to the Internet Archive are paced
for the whole process. Answers of the chat endpoint run on their own 8 threads and wait on the
same worker; a ninth chat request at once gets 429 with `Retry-After: 1`. More throughput means
more server processes over separate data folders.

## What this server keeps

- **Questions.** The question of each `search_past` call is kept in the install's own store for
  `asks_retention_days` days (30 by default), for the operator's review, in both modes, unless the
  operator sets `asks_retention_days` to 0, in which case no question is written. The `coverage`
  tool reports the number as `questions_kept_days` (the demo keeps none: 0). The other tools and
  the chat endpoint keep no question.
- **Answers.** The pages each `search_past` and `search` answer returned are kept for 24 hours
  under its `answer_id`, so that `trails` and `history` can follow a hit by its `hit_id`.
- **Usage.** Counts per token, plan, day and route, with no question text (see above).
- **Logs.** No log line holds a question, a query, an address from a caller, a header value or a
  token. The server's access log is off, because it would print query strings.

## Addresses that are refused

- In both modes, an address with a dot segment (`/./` or `/../`, written out or percent-encoded),
  a backslash or a control character is refused with 400 `bad_request` ("that address cannot be
  looked up"). Such an address, appended to an archive's own address, could be turned by the HTTP
  client into a request for another endpoint of that archive.
- In shared mode, an address on a private network (`localhost`, a name under a private suffix
  such as `.local` or `.internal`, a single-label name, an IP address that is not global, and the
  short, whole-number and octal forms of IPv4) is refused with 403 `forbidden_mode` ("addresses on
  private networks are looked up in local mode only").
- A shared server never fetches an address from the live web: it looks addresses up only in the
  archives (the Internet Archive, Common Crawl, Arquivo.pt) and in its own store.

## The routes

### `/healthz`

`GET /healthz`. Whether the server is up. Not gated, not metered, no parameters.

```sh
curl -s 'http://127.0.0.1:8000/healthz'
```

```json
{
  "ok": true,
  "data": {
    "status": "ok"
  },
  "error": null,
  "coverage": null,
  "warnings": [],
  "request": null,
  "api": "v1",
  "version": "<version>"
}
```

### `/v1/openapi.json`

`GET /v1/openapi.json`. The OpenAPI 3.1 document of every route, made from the same registry as
the routes themselves. Not gated, not metered. It is a plain JSON document, not an envelope; the
answer below is shortened.

```sh
curl -s 'http://127.0.0.1:8000/v1/openapi.json'
```

```json
{
  "openapi": "3.1.0",
  "info": {
    "title": "pastsearch",
    "...": "..."
  },
  "...": "..."
}
```

### `/v1/search_past`

`GET` or `POST /v1/search_past`. Search the web's past by topic and period. Give `date_from`,
`date_to` or both. Each hit carries the address, its capture time, the date the page gives itself
(`dateline`), a period label, its voice (the site or person that wrote it) and `replay_url`, the
Wayback Machine link. `data` holds `answer_id`, `query`, `window`, `hits`, `voices` (the hosts that
wrote about the topic), `timeline` (hits per year by period label), `dead_pages` and
`archived_of_dead`.

The period labels: P1 and P2 are evidence written in the period (P1 dated by the page itself, P2 by
its capture), E was written before the period, P3 is a later copy of a page dated in the period
(its text may have changed), and B, L and U are not evidence from the period.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `query` | text | required | The topic in plain words, for example "rain barrels". At most 500 characters. |
| `date_from` | text | none | Start of the period, inclusive: YYYY, YYYY-MM, YYYY-MM-DD, an ISO date-time in UTC or a 14-digit Wayback timestamp. A year or month means its first day. |
| `date_to` | text | none | End of the period, inclusive, in the same forms. A year or month means its last day: 2005 means up to 2005-12-31. |
| `limit` | integer | `30` | How many results to return, 1 to 100. |
| `lanes` | list of local, delicious, arquivo, hn | none | Search only these lanes. Default: every lane of this install. delicious and hn are served in local mode only. |
| `rank_mode` | text (gated, brief) | `"gated"` | gated: period evidence first and weak matches dropped. brief: no floor, and later copies of period pages (P3) rank above pages written before the period (E). |

```sh
curl -s 'http://127.0.0.1:8000/v1/search_past?query=rain+barrels&date_to=2004&limit=3'
```

```json
{
  "ok": true,
  "data": {
    "answer_id": "aiyxicaavi73itc2s2g7adzz2kd",
    "query": "rain barrels",
    "window": {
      "from": null,
      "to": "2004-12-31"
    },
    "hits": [
      {
        "url": "http://members.example.net/~rainlady/update.html",
        "host": "members.example.net",
        "title": "My Rain Barrel Page: 2003 update",
        "snippet": "2003 update: I now have four barrels joined with short hoses along the back of the garage, so when the first one fills the",
        "source": "local",
        "capture_ts": "2003-04-11T19:22:33Z",
        "dateline": "2003-03-09",
        "date_basis": "dateline",
        "replay_url": "https://web.archive.org/web/20030411192233/http://members.example.net/~rainlady/update.html",
        "digest": "ZQ4LY4NKRVIOZZNWA7EESKLPFQBMNLQ7",
        "n_users": null,
        "relevance": null,
        "lanes": [
          "local"
        ],
        "lane": "local",
        "score": 2.0,
        "evidence_date": null,
        "evidence_basis": null,
        "evidence_count": 0,
        "label": "P1",
        "voice": "members.example.net/rainlady",
        "hit_id": "hedfny5jiv35z5pne",
        "extra": {
          "page_id": 35
        }
      },
      "..."
    ],
    "voices": [
      {
        "voice": "members.example.net/rainlady",
        "kind": "personal",
        "hits": 2,
        "labels": {
          "P1": 2
        }
      },
      {
        "voice": "gardenclub.example.org",
        "kind": "unknown",
        "hits": 1,
        "labels": {
          "P1": 1
        }
      }
    ],
    "timeline": [
      {
        "start": "1998",
        "total": 1,
        "counts": {
          "P1": 1,
          "P2": 0,
          "E": 0,
          "P3": 0,
          "B": 0,
          "L": 0,
          "U": 0
        }
      },
      "..."
    ],
    "dead_pages": [],
    "archived_of_dead": []
  },
  "error": null,
  "coverage": {
    "lanes": {
      "arquivo": {
        "status": "searched",
        "reason": "",
        "hits": 0,
        "ms": null,
        "window": {
          "from": null,
          "to": "2004-12-31"
        },
        "retry_after_s": null
      },
      "delicious": {
        "status": "not_enabled",
        "reason": "not served in shared mode (licence)",
        "hits": null,
        "ms": null,
        "window": null,
        "retry_after_s": null
      },
      "hn": {
        "status": "not_enabled",
        "reason": "not served in shared mode (licence)",
        "hits": null,
        "ms": null,
        "window": null,
        "retry_after_s": null
      },
      "live_check": {
        "status": "not_enabled",
        "reason": "the demo has no live web",
        "hits": null,
        "ms": null,
        "window": null,
        "retry_after_s": null
      },
      "local": {
        "status": "searched",
        "reason": "",
        "hits": 3,
        "ms": null,
        "window": {
          "from": null,
          "to": "2004-12-31"
        },
        "retry_after_s": null
      }
    },
    "hits": 3,
    "window": {
      "from": null,
      "to": "2004"
    },
    "remote": {
      "used": 0,
      "left_undone": 0,
      "undone": []
    },
    "exclusions": {
      "version": "6df0aa893c6224fb",
      "...": "..."
    },
    "evidence_thin": false,
    "notes": [
      {
        "kind": "terms",
        "text": "Arquivo.pt: terms of use not yet read by a person"
      }
    ],
    "calls": []
  },
  "warnings": [],
  "request": {
    "tool": "search_past",
    "query": "rain barrels",
    "window": {
      "from": null,
      "to": "2004-12-31"
    },
    "limit": 3,
    "lanes": null,
    "mode": "shared",
    "rank_mode": "gated"
  },
  "api": "v1",
  "version": "<version>"
}
```

The same search with `POST` and a JSON body, for another topic:

```sh
curl -s -X POST -H 'Content-Type: application/json' \
  -d '{"query": "pinhole cameras", "date_from": "2009", "date_to": "2009", "limit": 2}' \
  'http://127.0.0.1:8000/v1/search_past'
```

```json
{
  "ok": true,
  "data": {
    "answer_id": "ahtd3pyehrcf2xyc34sgoa5t5j6",
    "hits": [
      {
        "url": "http://lightleaks.example.net/2009/04/26/pinhole-day-results/",
        "title": "Pinhole day: what everyone made",
        "capture_ts": "2009-06-11T08:17:33Z",
        "dateline": "2009-04-26",
        "label": "P1",
        "voice": "lightleaks.example.net",
        "replay_url": "https://web.archive.org/web/20090611081733/http://lightleaks.example.net/2009/04/26/pinhole-day-results/",
        "hit_id": "hd32q6qmh6jcw3mlk",
        "...": "..."
      },
      "..."
    ],
    "...": "..."
  },
  "error": null,
  "...": "..."
}
```

### `/v1/search`

`GET` or `POST /v1/search`. This install's stored pages by their words, with no period and no
request to any archive. `data` holds `answer_id`, `query` and `hits`, in the same form as
`search_past`.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `query` | text | required | The topic in plain words, for example "rain barrels". At most 500 characters. |
| `limit` | integer | `20` | How many results to return, 1 to 100. |

```sh
curl -s 'http://127.0.0.1:8000/v1/search?query=sourdough&limit=3'
```

```json
{
  "ok": true,
  "data": {
    "answer_id": "at34kbm5bocsq5voctia6ukj3os",
    "query": "sourdough",
    "hits": [
      {
        "url": "http://www.example.com/recipes/sourdough-starter",
        "host": "example.com",
        "title": "Sourdough Starter From Scratch",
        "snippet": "Day five is when most starters go quiet. Keep feeding; it is not dead.",
        "source": "local",
        "capture_ts": "2011-10-22T05:44:17Z",
        "dateline": "2011-09-14",
        "date_basis": "dateline",
        "replay_url": "https://web.archive.org/web/20111022054417/http://www.example.com/recipes/sourdough-starter",
        "digest": "RKHXH2BBQJJMSROBEJJCJE4ABK6O2C5Z",
        "n_users": null,
        "relevance": null,
        "lanes": [
          "local"
        ],
        "lane": "local",
        "score": 1.0,
        "evidence_date": null,
        "evidence_basis": null,
        "evidence_count": 0,
        "label": "P1",
        "voice": "example.com",
        "hit_id": "hh2esi55eqvaleilr",
        "extra": {
          "page_id": 33
        }
      },
      "..."
    ]
  },
  "error": null,
  "coverage": {
    "lanes": {
      "local": {
        "status": "searched",
        "reason": "",
        "hits": 3,
        "ms": null,
        "window": {
          "from": null,
          "to": null
        },
        "retry_after_s": null
      }
    },
    "...": "..."
  },
  "...": "..."
}
```

### `/v1/fetch`

`GET` or `POST /v1/fetch`. One archived capture of an address: the one nearest `when`, else the
newest. `data` holds `page` (the capture's facts and its `replay_url`), `text`, `fetched_via` (the
step that found it), `truncated`, `label`, `notes` and `page_id`. The stored text is returned in
local mode only; in shared mode `text` is empty and `notes` says so. Open `replay_url` to read the
page on the Wayback Machine.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `url` | text | required | The page's address (http or https). A Wayback Machine replay link is also accepted. |
| `when` | text | none | The capture time wanted, in the forms of date_from. The capture nearest it is used; without it, the newest. A 14-digit timestamp names one exact capture. |
| `max_chars` | integer | `20000` | Most characters of stored text to return (local mode only). |

```sh
curl -s 'http://127.0.0.1:8000/v1/fetch?url=http://members.example.net/~rainlady/update.html&when=2003-04'
```

```json
{
  "ok": true,
  "data": {
    "page": {
      "url": "http://members.example.net/~rainlady/update.html",
      "host": "members.example.net",
      "title": "My Rain Barrel Page: 2003 update",
      "snippet": "2003 update: I now have four barrels joined with short hoses along the back of the garage, so when the first one fills the",
      "source": "local",
      "capture_ts": "2003-04-11T19:22:33Z",
      "dateline": "2003-03-09",
      "date_basis": "dateline",
      "replay_url": "https://web.archive.org/web/20030411192233/http://members.example.net/~rainlady/update.html",
      "digest": "ZQ4LY4NKRVIOZZNWA7EESKLPFQBMNLQ7",
      "n_users": null,
      "relevance": null,
      "lanes": [
        "local"
      ]
    },
    "text": "",
    "fetched_via": "local",
    "truncated": false,
    "label": "E",
    "notes": [
      "full text is shown in local mode only"
    ],
    "page_id": 35
  },
  "error": null,
  "coverage": {
    "lanes": {
      "local": {
        "status": "searched",
        "reason": "",
        "hits": 1,
        "ms": null,
        "window": null,
        "retry_after_s": null
      }
    },
    "hits": 1,
    "window": {
      "from": "2003-04",
      "to": "2003-04"
    },
    "...": "..."
  },
  "...": "..."
}
```

### `/v1/history`

`GET` or `POST /v1/history`. The versions of one address in the Wayback Machine: each distinct
content (`digest`) with its first and last capture and how many captures share it. Give `url`, or
`answer_id` with `hit_id` from a `search_past` or `search` answer of the last 24 hours.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `url` | text | none | The page's address. Give url, or answer_id with hit_id. |
| `answer_id` | text | none | data.answer_id of a search_past or search result (answers expire after 24 hours). |
| `hit_id` | text | none | hit_id of one hit of that answer. |
| `date_from` | text | none | Start of the period, inclusive: YYYY, YYYY-MM, YYYY-MM-DD, an ISO date-time in UTC or a 14-digit Wayback timestamp. A year or month means its first day. |
| `date_to` | text | none | End of the period, inclusive, in the same forms. A year or month means its last day: 2005 means up to 2005-12-31. |
| `limit` | integer | `200` | Most capture rows to read, 1 to 10000. |

By the ids of the first hit of the `search_past` example above:

```sh
curl -s 'http://127.0.0.1:8000/v1/history?answer_id=aiyxicaavi73itc2s2g7adzz2kd&hit_id=hedfny5jiv35z5pne'
```

```json
{
  "ok": true,
  "data": {
    "url": "http://members.example.net/~rainlady/update.html",
    "window": {
      "from": null,
      "to": null
    },
    "versions": [
      {
        "digest": "ZQ4LY4NKRVIOZZNWA7EESKLPFQBMNLQ7",
        "first_ts": "20030411192233",
        "last_ts": "20050719064512",
        "captures": 2,
        "statuscode": "200",
        "length": 2842,
        "replay_url": "https://web.archive.org/web/20030411192233/http://members.example.net/~rainlady/update.html"
      }
    ]
  },
  "error": null,
  "coverage": {
    "lanes": {
      "wayback": {
        "status": "searched",
        "reason": "",
        "hits": 1,
        "...": "..."
      }
    },
    "...": "..."
  },
  "...": "..."
}
```

By address, with `POST`:

```sh
curl -s -X POST -H 'Content-Type: application/json' \
  -d '{"url": "http://gardenclub.example.org/newsletter/2000-spring.html"}' \
  'http://127.0.0.1:8000/v1/history'
```

```json
{
  "ok": true,
  "data": {
    "url": "http://gardenclub.example.org/newsletter/2000-spring.html",
    "window": {
      "from": null,
      "to": null
    },
    "versions": [
      {
        "digest": "AZYPXCZ7FXNME4ANURUS3N6G265NXZJK",
        "first_ts": "20010305142210",
        "last_ts": "20020305142210",
        "captures": 2,
        "statuscode": "200",
        "length": 7652,
        "replay_url": "https://web.archive.org/web/20010305142210/http://gardenclub.example.org/newsletter/2000-spring.html"
      }
    ]
  },
  "error": null,
  "...": "..."
}
```

### `/v1/host_as_of`

`GET` or `POST /v1/host_as_of`. A host's captured pages in a period, from the Wayback Machine's
index. **Local mode only**: a shared server answers 403 `forbidden_mode`, as the demo does here.
In local mode `data` holds `host`, `window`, `captures` (one capture row per page) and `complete`
(false when `max_pages` cut the list short). Give `date_from`, `date_to` or both.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `host` | text | required | A bare host name, such as www.example.com: no scheme, path or port. |
| `date_from` | text | none | Start of the period, inclusive: YYYY, YYYY-MM, YYYY-MM-DD, an ISO date-time in UTC or a 14-digit Wayback timestamp. A year or month means its first day. |
| `date_to` | text | none | End of the period, inclusive, in the same forms. A year or month means its last day: 2005 means up to 2005-12-31. |
| `max_pages` | integer | `500` | Most pages to list, 1 to 500. |

```sh
curl -s 'http://127.0.0.1:8000/v1/host_as_of?host=members.example.net&date_from=2003&date_to=2003'
```

```json
{
  "ok": false,
  "data": null,
  "error": {
    "kind": "forbidden_mode",
    "message": "host_as_of runs in local mode only",
    "retry_after_s": null
  },
  "coverage": null,
  "warnings": [],
  "request": {
    "tool": "host_as_of",
    "mode": "shared"
  },
  "api": "v1",
  "version": "<version>"
}
```

### `/v1/timeline`

`GET` or `POST /v1/timeline`. Stored evidence on a topic counted per year or month, by period
label: one bucket per year (or month) with its `total` and its `counts` per label.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `query` | text | required | The topic in plain words, for example "rain barrels". At most 500 characters. |
| `date_from` | text | none | Start of the period, inclusive: YYYY, YYYY-MM, YYYY-MM-DD, an ISO date-time in UTC or a 14-digit Wayback timestamp. A year or month means its first day. |
| `date_to` | text | none | End of the period, inclusive, in the same forms. A year or month means its last day: 2005 means up to 2005-12-31. |
| `grain` | text (year, month) | `"year"` | One bucket per year or per month. |
| `limit` | integer | `500` | Most stored pages to count, 1 to 500. |

```sh
curl -s 'http://127.0.0.1:8000/v1/timeline?query=sourdough&date_from=2003&date_to=2005'
```

```json
{
  "ok": true,
  "data": {
    "query": "sourdough",
    "window": {
      "from": "2003-01-01",
      "to": "2005-12-31"
    },
    "grain": "year",
    "buckets": [
      {
        "start": "2003",
        "total": 0,
        "counts": {
          "P1": 0,
          "P2": 0,
          "E": 0,
          "P3": 0,
          "B": 0,
          "L": 0,
          "U": 0
        }
      },
      {
        "start": "2004",
        "total": 1,
        "counts": {
          "P1": 1,
          "P2": 0,
          "E": 0,
          "P3": 0,
          "B": 0,
          "L": 0,
          "U": 0
        }
      },
      {
        "start": "2005",
        "total": 1,
        "counts": {
          "P1": 1,
          "P2": 0,
          "E": 0,
          "P3": 0,
          "B": 0,
          "L": 0,
          "U": 0
        }
      }
    ]
  },
  "error": null,
  "coverage": {
    "lanes": {
      "local": {
        "status": "searched",
        "reason": "",
        "hits": 2,
        "ms": null,
        "window": null,
        "retry_after_s": null
      }
    },
    "hits": 2,
    "window": {
      "from": "2003",
      "to": "2005"
    },
    "...": "..."
  },
  "...": "..."
}
```

### `/v1/trails`

`GET` or `POST /v1/trails`. Where to go next from one hit of an answer: pages it links to
(`outlink`), pages of its blogroll (`blogroll`), other pages of the same voice (`same_voice`) and,
in local mode, pages bookmarked together with it (`co_tagged`). Each trail has a `kind`, a `url`,
the `hit_id` when the page is part of the same answer, and a `note`.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `answer_id` | text | required | data.answer_id of a search_past or search result (answers expire after 24 hours). |
| `hit_id` | text | required | hit_id of one hit of that answer. |
| `limit` | integer | `20` | Most trails to return, 1 to 100. |

```sh
curl -s 'http://127.0.0.1:8000/v1/trails?answer_id=aiyxicaavi73itc2s2g7adzz2kd&hit_id=hedfny5jiv35z5pne&limit=3'
```

```json
{
  "ok": true,
  "data": {
    "answer_id": "aiyxicaavi73itc2s2g7adzz2kd",
    "hit_id": "hedfny5jiv35z5pne",
    "trails": [
      {
        "kind": "outlink",
        "url": "http://gardenclub.example.org/newsletter/2000-spring.html",
        "hit_id": "h6e6ihlbttofianbr",
        "note": "linked from the page"
      },
      {
        "kind": "outlink",
        "url": "http://members.example.net/~rainlady/barrels.html",
        "hit_id": "hjrr32hac2npcmat6",
        "note": "linked from the page"
      }
    ]
  },
  "error": null,
  "coverage": {
    "lanes": {},
    "...": "..."
  },
  "...": "..."
}
```

### `/v1/answer_past`

`GET` or `POST /v1/answer_past`. A short answer from the period with numbered exact quotes. No
language model is involved: each quote is copied from a stored capture of a page from the period
and checked against it before the answer leaves (an answer that fails its own check is withheld
with 500 `internal`). `data.text` is the answer as text, ending with the coverage statement;
`data.answer` is the same as structured data, and `data.validation` is the check's report.

Without a period the server uses everything up to the end of the current year and says so in
`warnings`. On a shared server each page is quoted at most once.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `question` | text | required | The question in plain words. At most 500 characters. |
| `date_from` | text | none | Start of the period, inclusive: YYYY, YYYY-MM, YYYY-MM-DD, an ISO date-time in UTC or a 14-digit Wayback timestamp. A year or month means its first day. |
| `date_to` | text | none | End of the period, inclusive, in the same forms. A year or month means its last day: 2005 means up to 2005-12-31. |
| `limit` | integer | `30` | Most stored pages to quote from, 1 to 100. |

```sh
curl -s -X POST -H 'Content-Type: application/json' \
  -d '{"question": "How did people feed a sourdough starter?", "date_from": "2003", "date_to": "2006"}' \
  'http://127.0.0.1:8000/v1/answer_past'
```

```json
{
  "ok": true,
  "data": {
    "answer": {
      "question": "How did people feed a sourdough starter?",
      "window": {
        "from": "2003-01-01",
        "to": "2006-12-31"
      },
      "mode": "shared",
      "opening": null,
      "period": [
        {
          "n": 1,
          "hit_id": "hy3jsxqxrohw7wza3",
          "page_id": 27,
          "url": "http://crumbandcrust.example.com/archives/2004/03/feeding_the_starter.html",
          "text": "Feeding the starter\nMarch 12, 2004\n\nThree people have asked this week how I",
          "start": 0,
          "end": 75,
          "label": "P1",
          "voice": "crumbandcrust.example.com",
          "voice_basis": "voice_key",
          "dateline": "2004-03-12",
          "capture_ts": "2004-06-11T17:12:09Z",
          "date_basis": "dateline",
          "replay_url": "https://web.archive.org/web/20040611171209/http://crumbandcrust.example.com/archives/2004/03/feeding_the_starter.html",
          "note": ""
        },
        "..."
      ],
      "later_copies": [],
      "notes": [],
      "...": "..."
    },
    "text": "Period evidence\n[1] \"Feeding the starter March 12, 2004 Three people have asked this week how I\" (crumbandcrust.example.com, dated 2004-03-12 (dateline), captured 2004-06-11T17:12:09Z, P1) https://web.archive.org/web/20040611171209/http://crumbandcrust.example.com/archives/2004/03/feeding_the_starter.html\n[2] \"Bakers' corner: keeping a starter alive February 20, 2005 Every month somebody posts\" (bakersclub.example.org, dated 2005-02-20 (dateline), captured 2005-05-03T10:41:27Z, P1) https://web.archive.org/web/20050503104127/http://bakersclub.example.org/corner/2005-02.html\n\nSearched: local (3 hits, 2003-01-01 to 2006-12-31).\nPeriod asked about: 2003 to 2006.\nExclusion ledger: version 6df0aa893c6224fb, active 0, by_origin (none), by_reason (none), entries 0, lifted 0, newest_added_at unknown, version 6df0aa893c6224fb.",
    "validation": {
      "ok": true,
      "errors": [],
      "dropped": []
    }
  },
  "error": null,
  "coverage": {
    "lanes": {
      "local": {
        "status": "searched",
        "reason": "",
        "hits": 3,
        "ms": null,
        "window": {
          "from": "2003-01-01",
          "to": "2006-12-31"
        },
        "retry_after_s": null
      }
    },
    "...": "..."
  },
  "warnings": [],
  "request": {
    "tool": "answer_past",
    "question": "How did people feed a sourdough starter?",
    "date_from": "2003",
    "date_to": "2006",
    "limit": 30,
    "mode": "shared"
  },
  "...": "..."
}
```

### `/v1/verify_answer`

`POST /v1/verify_answer` only. Checks an answer's quotes, dates and labels against the stored
pages: give `data.answer` of an `answer_past` result, unchanged. `data.report` holds `ok`, `errors`
(each with the rule it broke) and `dropped`.

Limits: an answer may carry at most 100 quotes (else 400 "the answer has too many quotes to check
in one call"). On a shared server an answer may cite each page only as often as `answer_past`
itself does, once by default (`quotes_per_result`; else 400 "on a shared server an answer may
cite each page only as often as answer_past does"). In plain words: a check says whether a quote
is the exact stored text at the place it names, so on a shared server this route confirms or
denies one quote per page per call, inside the caller's rate limits, and never shows stored text.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `answer` | object | required | The answer exactly as answer_past returned it in data.answer: question, window, mode, opening, period, later_copies, notes, coverage. |

```sh
curl -s -X POST -H 'Content-Type: application/json' \
  -d '{"answer": {"question": "How were pinhole cameras made?", "window": {"from": "2009-01-01", "to": "2009-12-31"}, "mode": "shared", "opening": null, "period": [{"n": 1, "hit_id": "hd32q6qmh6jcw3mlk", "page_id": 24, "url": "http://lightleaks.example.net/2009/04/26/pinhole-day-results/", "text": "Pinhole day: what everyone made\nApril 26, 2009\n\nThank you to everyone who took part", "start": 0, "end": 83, "label": "P1", "voice": "lightleaks.example.net", "voice_basis": "voice_key", "dateline": "2009-04-26", "capture_ts": "2009-06-11T08:17:33Z", "date_basis": "dateline", "replay_url": "https://web.archive.org/web/20090611081733/http://lightleaks.example.net/2009/04/26/pinhole-day-results/", "note": ""}, {"n": 2, "hit_id": "h5x7vbhfmloepxtub", "page_id": 23, "url": "http://obscura.example.net/rooms.html", "text": "A camera obscura is a pinhole camera you can stand inside.", "start": 41, "end": 99, "label": "P2", "voice": "obscura.example.net", "voice_basis": "voice_key", "dateline": null, "capture_ts": "2009-03-04T09:22:15Z", "date_basis": "capture", "replay_url": "https://web.archive.org/web/20090304092215/http://obscura.example.net/rooms.html", "note": ""}], "later_copies": [], "notes": [], "coverage": {"lanes": {"local": {"status": "searched", "reason": "", "hits": 2, "ms": null, "window": {"from": "2009-01-01", "to": "2009-12-31"}, "retry_after_s": null}}, "hits": 2, "window": {"from": "2009", "to": "2009"}, "remote": null, "exclusions": {"version": "6df0aa893c6224fb", "freshness": {"active": 0, "by_origin": {"archive": 0, "observed": 0, "operator": 0, "other": 0, "partner": 0}, "by_reason": {"legal": 0, "observed_403": 0, "observed_vanished": 0, "operator": 0, "owner_request": 0, "personal_withdrawn": 0, "robots": 0}, "entries": 0, "lifted": 0, "newest_added_at": null, "version": "6df0aa893c6224fb"}}, "evidence_thin": false, "notes": [], "calls": []}}}' \
  'http://127.0.0.1:8000/v1/verify_answer'
```

```json
{
  "ok": true,
  "data": {
    "report": {
      "ok": true,
      "errors": [],
      "dropped": []
    }
  },
  "error": null,
  "...": "..."
}
```

### `/v1/coverage`

`GET` or `POST /v1/coverage`. What this install can search, for the caller's mode: `mode` and its
`capabilities`, each search lane and fetch step with its status and the reason, every source with
its licence and whether it may be served on a shared server, the budgets left today, the
exclusion ledger's version, `questions_kept_days` (how many days a `search_past` question is kept;
0 means none is kept), the `tools` of this mode, and, on the demo, a `notice` and `examples`. No
parameters. The answer below is shortened.

```sh
curl -s 'http://127.0.0.1:8000/v1/coverage'
```

```json
{
  "ok": true,
  "data": {
    "mode": "shared",
    "capabilities": {
      "full_text": false,
      "host_as_of": false,
      "stored_playback": false,
      "queue_from_questions": false,
      "private_lanes": false,
      "remote_models": false,
      "verify_required": true
    },
    "lanes": [
      {
        "name": "local",
        "status": "ready",
        "reason": "",
        "remote": false
      },
      {
        "name": "delicious",
        "status": "not_enabled",
        "reason": "not served in shared mode (licence)",
        "remote": null
      },
      "..."
    ],
    "fetch_steps": [
      {
        "name": "live",
        "status": "not_enabled",
        "reason": "local mode only"
      },
      {
        "name": "wayback",
        "status": "ready",
        "reason": ""
      },
      "..."
    ],
    "sources": [
      {
        "id": "arquivo",
        "name": "Arquivo.pt",
        "licence": "unknown",
        "licence_url": null,
        "redistributable": "unknown",
        "commercial_ok": "unknown",
        "serve_shared": true,
        "terms_checked_on": null
      },
      "..."
    ],
    "budgets": {
      "per_answer_cap": 6,
      "wayback_requests_left_today": 0,
      "cdx_rows_left_today": 20000,
      "fetches_left_today": 50000,
      "lane_requests_left_today": {
        "wayback": 0,
        "ia_items": 100,
        "arquivo": 500,
        "hn": 500,
        "commoncrawl": 500
      },
      "holds": {},
      "offline": false
    },
    "exclusions": {
      "version": "6df0aa893c6224fb",
      "...": "..."
    },
    "questions_kept_days": 0,
    "tools": [
      "search_past",
      "search",
      "..."
    ],
    "notice": "Demo: every page, date and result here is invented (example.com, example.org and example.net). Nothing is fetched from any archive.",
    "examples": [
      {
        "query": "rain barrels",
        "date_from": null,
        "date_to": "2004"
      },
      {
        "query": "pinhole cameras",
        "date_from": "2009",
        "date_to": "2009"
      },
      {
        "query": "sourdough starters",
        "date_from": "2003",
        "date_to": "2006"
      }
    ]
  },
  "error": null,
  "...": "..."
}
```

### `/v1/tombstones/version`

`GET /v1/tombstones/version`. The version and freshness of this install's exclusion ledger (the
list of addresses that are never served, for example at an owner's request), so that a caller can
tell whether two answers were made under the same exclusions. No parameters.

```sh
curl -s 'http://127.0.0.1:8000/v1/tombstones/version'
```

```json
{
  "ok": true,
  "data": {
    "version": "6df0aa893c6224fb",
    "freshness": {
      "version": "6df0aa893c6224fb",
      "entries": 0,
      "active": 0,
      "...": "..."
    }
  },
  "...": "..."
}
```

## The OpenAI-compatible endpoint

Programs and chat front ends that speak the OpenAI chat completions protocol can ask pastsearch
directly. These two routes answer in that protocol's shapes, not in envelopes, and errors come as
`{"error": {"message", "type", "param", "code"}, "x_pastsearch": <the error envelope>}`, where
`type` is the envelope's `error.kind`. They pass the same gate, plan limits and queue as the tools.
How to set up a front end is in
[examples/openai_frontend.md](../examples/openai_frontend.md).

### `/v1/models`

`GET /v1/models`. The models served to the caller's mode. `pastsearch-extractive` is served in both
modes by default (`openai_extractive_modes`); `pastsearch-librarian`, the model-driven guide, is
served in local mode only once it is built (`openai_librarian_modes`).

```sh
curl -s 'http://127.0.0.1:8000/v1/models'
```

```json
{
  "object": "list",
  "data": [
    {
      "id": "pastsearch-extractive",
      "object": "model",
      "created": 0,
      "owned_by": "pastsearch"
    }
  ]
}
```

### `/v1/chat/completions`

`POST /v1/chat/completions`. The model `pastsearch-extractive` answers the last user message with
`answer_past`: numbered exact quotes, each with its voice, dates, period label and Wayback Machine
link, then the coverage statement. No language model is involved, and earlier messages are not
used. The envelope behind the answer is in `x_pastsearch`.

The period goes in the extension field `pastsearch`: `{"date_from": ..., "date_to": ...,
"limit": ...}`, each optional, in the forms of `answer_past`. Without it the server uses
`answer_past`'s default period, everything up to the end of the current year, and says so in
`x_pastsearch.warnings`. The question text is never read for dates.

| Field | Meaning |
|---|---|
| `model` | `pastsearch-extractive` (or another model listed by `/v1/models`) |
| `messages` | the conversation; the last message with role `user` is the question (text, or text parts) |
| `stream` | `true` for server-sent events, default `false` |
| `stream_options` | `{"include_usage": true}` adds a usage chunk to a stream |
| `pastsearch` | the period and limit, as above |

Other fields of the protocol that change nothing here (such as `temperature`) are accepted and
ignored; a field the server does not know is refused with 400.

```sh
curl -s -X POST -H 'Content-Type: application/json' \
  -d '{"model": "pastsearch-extractive", "messages": [{"role": "user", "content": "How did people feed a sourdough starter?"}], "pastsearch": {"date_from": "2003", "date_to": "2006"}}' \
  'http://127.0.0.1:8000/v1/chat/completions'
```

```json
{
  "id": "<id>",
  "object": "chat.completion",
  "created": 0,
  "model": "pastsearch-extractive",
  "choices": [
    {
      "index": 0,
      "message": {
        "role": "assistant",
        "content": "Period evidence\n[1] \"Feeding the starter March 12, 2004 Three people have asked this week how I\" (crumbandcrust.example.com, dated 2004-03-12 (dateline), captured 2004-06-11T17:12:09Z, P1) https://web.archive.org/web/20040611171209/http://crumbandcrust.example.com/archives/2004/03/feeding_the_starter.html\n[2] \"Bakers' corner: keeping a starter alive February 20, 2005 Every month somebody posts\" (bakersclub.example.org, dated 2005-02-20 (dateline), captured 2005-05-03T10:41:27Z, P1) https://web.archive.org/web/20050503104127/http://bakersclub.example.org/corner/2005-02.html\n\nSearched: local (3 hits, 2003-01-01 to 2006-12-31).\nPeriod asked about: 2003 to 2006.\nExclusion ledger: version 6df0aa893c6224fb, active 0, by_origin (none), by_reason (none), entries 0, lifted 0, newest_added_at unknown, version 6df0aa893c6224fb."
      },
      "logprobs": null,
      "finish_reason": "stop"
    }
  ],
  "usage": {
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "total_tokens": 0
  },
  "x_pastsearch": {
    "ok": true,
    "data": {
      "text": "Period evidence\n[1] \"Feeding the starter March 12, 2004 Three people have asked this week how I\" (crumbandcrust.example.com, dated 2004-03-12 (dateline), captured 2004-06-11T17:12:09Z, P1) https://web.archive.org/web/20040611171209/http://crumbandcrust.example.com/archives/2004/03/feeding_the_starter.html\n[2] \"Bakers' corner: keeping a starter alive February 20, 2005 Every month somebody posts\" (bakersclub.example.org, dated 2005-02-20 (dateline), captured 2005-05-03T10:41:27Z, P1) https://web.archive.org/web/20050503104127/http://bakersclub.example.org/corner/2005-02.html\n\nSearched: local (3 hits, 2003-01-01 to 2006-12-31).\nPeriod asked about: 2003 to 2006.\nExclusion ledger: version 6df0aa893c6224fb, active 0, by_origin (none), by_reason (none), entries 0, lifted 0, newest_added_at unknown, version 6df0aa893c6224fb.",
      "...": "..."
    },
    "...": "..."
  }
}
```

With `"stream": true` the same answer comes as server-sent events: `chat.completion.chunk` objects,
the last of which carries `x_pastsearch`, then `data: [DONE]`. The answer is complete before the
first piece is sent. (The last chunk is shortened here.)

```sh
curl -s -X POST -H 'Content-Type: application/json' \
  -d '{"model": "pastsearch-extractive", "stream": true, "messages": [{"role": "user", "content": "How did people feed a sourdough starter?"}], "pastsearch": {"date_from": "2003", "date_to": "2006"}}' \
  'http://127.0.0.1:8000/v1/chat/completions'
```

```text
data: {"id":"<id>","object":"chat.completion.chunk","created":0,"model":"pastsearch-extractive","choices":[{"index":0,"delta":{"role":"assistant","content":""},"logprobs":null,"finish_reason":null}]}

data: {"id":"<id>","object":"chat.completion.chunk","created":0,"model":"pastsearch-extractive","choices":[{"index":0,"delta":{"content":"Period evidence\n[1] \"Feeding the starter March 12, 2004 Three people have asked this week how I\" (crumbandcrust.example.com, dated 2004-03-12 (dateline), captured 2004-06-11T17:12:09Z, P1) https://web.archive.org/web/20040611171209/http://crumbandcrust.example.com/archives/2004/03/feeding_the_starter.html\n"},"logprobs":null,"finish_reason":null}]}

data: {"id":"<id>","object":"chat.completion.chunk","created":0,"model":"pastsearch-extractive","choices":[{"index":0,"delta":{"content":"[2] \"Bakers' corner: keeping a starter alive February 20, 2005 Every month somebody posts\" (bakersclub.example.org, dated 2005-02-20 (dateline), captured 2005-05-03T10:41:27Z, P1) https://web.archive.org/web/20050503104127/http://bakersclub.example.org/corner/2005-02.html\n\nSearched: local (3 hits, 2003-01-01 to 2006-12-31).\nPeriod asked about: 2003 to 2006.\n"},"logprobs":null,"finish_reason":null}]}

data: {"id":"<id>","object":"chat.completion.chunk","created":0,"model":"pastsearch-extractive","choices":[{"index":0,"delta":{"content":"Exclusion ledger: version 6df0aa893c6224fb, active 0, by_origin (none), by_reason (none), entries 0, lifted 0, newest_added_at unknown, version 6df0aa893c6224fb."},"logprobs":null,"finish_reason":null}]}

data: {"id":"<id>","object":"chat.completion.chunk","created":0,"model":"pastsearch-extractive","choices":[{"index":0,"delta":{},"logprobs":null,"finish_reason":"stop"}],"x_pastsearch":{"ok":true,"...":"..."}}

data: [DONE]

```

## Errors

Every error is an envelope with `ok` false and `error` set; the status follows `error.kind` (see
[The envelope](#the-envelope)). Messages never repeat what the caller sent. Some examples from the
demo:

A search with no period:

```sh
curl -s 'http://127.0.0.1:8000/v1/search_past?query=rain+barrels'
```

```json
{
  "ok": false,
  "data": null,
  "error": {
    "kind": "bad_request",
    "message": "give at least one of date_from and date_to",
    "retry_after_s": null
  },
  "coverage": null,
  "warnings": [],
  "request": {
    "tool": "search_past",
    "mode": "shared"
  },
  "api": "v1",
  "version": "<version>"
}
```

An unknown parameter:

```sh
curl -s 'http://127.0.0.1:8000/v1/search?query=sourdough&colour=red'
```

```json
{
  "ok": false,
  "error": {
    "kind": "bad_request",
    "message": "unknown parameter colour",
    "retry_after_s": null
  },
  "...": "..."
}
```

An address with a dot segment, refused in both modes:

```sh
curl -s 'http://127.0.0.1:8000/v1/fetch?url=http://www.example.com/../../save/http://www.example.net/'
```

```json
{
  "ok": false,
  "error": {
    "kind": "bad_request",
    "message": "that address cannot be looked up",
    "retry_after_s": null
  },
  "...": "..."
}
```

An address on a private network, on a shared server:

```sh
curl -s 'http://127.0.0.1:8000/v1/fetch?url=http://192.168.1.10/'
```

```json
{
  "ok": false,
  "error": {
    "kind": "forbidden_mode",
    "message": "addresses on private networks are looked up in local mode only",
    "retry_after_s": null
  },
  "...": "..."
}
```

A method the route does not accept (405, with `Allow: POST`):

```sh
curl -s 'http://127.0.0.1:8000/v1/verify_answer'
```

```json
{
  "ok": false,
  "error": {
    "kind": "bad_request",
    "message": "this route does not accept that method",
    "retry_after_s": null
  },
  "...": "..."
}
```

A token the server did not issue (401, with `WWW-Authenticate`):

```sh
curl -s -H 'Authorization: Bearer this-token-was-never-issued' 'http://127.0.0.1:8000/v1/coverage'
```

```json
{
  "ok": false,
  "error": {
    "kind": "unauthorized",
    "message": "the token is not valid or was revoked",
    "retry_after_s": null
  },
  "...": "..."
}
```

A model that is not served (404, in the OpenAI shape):

```sh
curl -s -X POST -H 'Content-Type: application/json' \
  -d '{"model": "gpt-4o", "messages": [{"role": "user", "content": "How did people feed a sourdough starter?"}]}' \
  'http://127.0.0.1:8000/v1/chat/completions'
```

```json
{
  "error": {
    "message": "that model is not served here in this mode",
    "type": "not_found",
    "param": null,
    "code": "not_found"
  },
  "...": "..."
}
```

### Failures on demand (demo only)

So that client authors can test how they handle failures, the demo fails on purpose when a request
carries the header `X-Pastsearch-Demo-Fail` with one of `lane_down`, `upstream_rate_limited`,
`budget_exhausted` or `timeout`. On `fetch`, `history` and `host_as_of` it answers with that error; on
`search_past` the `arquivo` lane reports the failure in `coverage` while the other lanes still
answer. An unknown value is 400. A real server ignores the header.

```sh
curl -s -H 'X-Pastsearch-Demo-Fail: upstream_rate_limited' 'http://127.0.0.1:8000/v1/fetch?url=http://members.example.net/~rainlady/update.html&when=2003'
```

```json
{
  "ok": false,
  "error": {
    "kind": "upstream_rate_limited",
    "message": "archive.org asked pastsearch to slow down. Try again in about 900 s.",
    "retry_after_s": 900
  },
  "...": "..."
}
```

## See also

- `/v1/openapi.json`: the machine-readable description of every route and data shape.
- [mcp.md](mcp.md): the same tools over the Model Context Protocol.
- [companion.md](companion.md): the web page for people at `/`.
- [deploy.md](deploy.md): running a server, its settings and its limits.
