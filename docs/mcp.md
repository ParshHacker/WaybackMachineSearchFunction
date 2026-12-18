# The MCP server

pastsearch serves its tools to AI systems over the Model Context Protocol (MCP). The MCP tools
are the same ten tools as the HTTP API (see [api.md](api.md)), made from the same registry, so
their names, descriptions and argument schemas are the same everywhere, and every tool call
returns the same envelope.

## Connecting

| | |
|---|---|
| URL | `http://127.0.0.1:8000/mcp` (the server's address followed by `/mcp`) |
| Transport | Streamable HTTP, stateless: no session, each POST is one JSON-RPC message and is judged on its own |
| Answers | JSON (`application/json`), not an event stream |
| Token | optional unless the server requires one; sent as `Authorization: Bearer <token>` |

An MCP client that takes a configuration file of servers needs one entry. This is
[examples/mcp_client.json](../examples/mcp_client.json):

```json
{"mcpServers": {"pastsearch": {"url": "http://127.0.0.1:8000/mcp"}}}
```

With a token, add it as a header in the client's configuration (most clients that speak
Streamable HTTP accept a `headers` object next to `url`):

```json
{"mcpServers": {"pastsearch": {"url": "https://pastsearch.example.org/mcp",
                               "headers": {"Authorization": "Bearer <token>"}}}}
```

A token is issued by the operator of the server (`pastsearch token create <label>`; see
[deploy.md](deploy.md)). The server refuses a token it did not issue with 401 `unauthorized`;
a wrong token is never treated as no token.

Start the demo (`pastsearch demo`, or `python -m pastsearch.mock`) to try a client against
invented data with no network.

## What a client sees

- **Server name** `pastsearch`; the server's version is the package version.
- **Instructions** for the model, sent at `initialize`:

  > pastsearch answers questions about the web's past with pointers to archived pages. Start with search_past and always give a period: date_from, date_to or both, as YYYY, YYYY-MM or YYYY-MM-DD. Every result carries a period label. P1, P2 and E are evidence from the period; P3 is a later copy of a page dated in the period, whose text may have changed; B, L and U are not evidence from the period. Quote only text a tool returned, word for word, and give each quote's replay_url (the Wayback Machine link) and capture date. Report what the coverage block says: which sources were searched and which were skipped, and why. When nothing is found, say it was not found in the sources searched, never that it did not exist. Use answer_past for a short answer with numbered quotes, trails to follow on from a result, history for the versions of one page and coverage to see what this install can search. Requests to the Internet Archive are limited to 6 per call; when a call is refused with retry_after_s, wait that long before trying again.

- **Tools**, each with a title, a description written for a model, and an input schema
  (`additionalProperties` false: an unknown argument is refused with `bad_request`). Each tool
  carries the annotations `readOnlyHint` true, `idempotentHint` false and `openWorldHint` true.
- **Results.** A tool call answers with one text block holding the envelope as JSON and the same
  envelope as `structuredContent`. An error envelope (for example `rate_limited` with
  `retry_after_s`) comes back with `isError` true; read `error.kind` and `error.retry_after_s`
  from the envelope.
- No resources and no prompts.

## Modes

Every request to `/mcp` passes the same gate as the HTTP API, and its mode is decided per
request, by the same rules (see [api.md](api.md#modes-shared-and-local)): a request is served in
local mode only on a server configured for local mode, with no forwarding header, and either
with the operator's own token or from this machine on a server that has no token configured at
all. Every other request is shared.

The tool list depends on the mode of the request that asks for it. `host_as_of` exists in
local mode only: a shared request does not see it in `tools/list`, and a shared `tools/call` of
it answers as for an unknown tool. In shared mode `fetch` returns no page text and quotes are
shorter; the descriptions below say so for each mode, exactly as the server sends them.

## Limits

One POST carries one message: a JSON-RPC batch is refused with 400 and runs nothing. Each POST
counts once against the caller's plan (the same per-minute and per-day limits as the HTTP API,
shared with it), and each tool call is metered under the route `mcp:<tool>`. The per-caller
limits of the server (calls in flight, and the daily share of requests to the archives) apply
to MCP calls as to HTTP calls. A body larger than the server's limit (`api_max_body_bytes`,
256 KiB by default) answers 413.

## The tools

The titles and descriptions below are copied from the registry (`pastsearch/tools.py`); a test
checks that they match what the server sends.

### Tools in shared mode

9 tools, in the order the server lists them.

#### `search_past`: Search the web's past by topic and period

Search the web's past by topic and period. Give the topic in plain words and a period with date_from, date_to or both (YYYY, YYYY-MM or YYYY-MM-DD; a year means the whole year). Returns pointers to archived pages. Each hit has its capture time (capture_ts), the date the page gives itself (dateline), a period label and replay_url, the Wayback Machine link to give the reader. Labels: P1 dated and captured in the period; P2 captured in the period with no dateline; E written before the period and captured in it; P3 dated in the period but only a later capture is held, so the text may have changed; B captured before the period; L captured after it; U dates in conflict. Only P1, P2 and E are evidence from the period. Quote only snippet text returned here, word for word, with its link. data.answer_id with a hit_id is what trails and history take. Read coverage: it lists every source searched or skipped and why. When nothing is found, say it was not found in the sources searched, never that it did not exist. On this shared server quotes are at most 25 words and the Delicious and Hacker News lanes are not served.

#### `search`: Search this install's stored pages

Search the pages this install has already stored, by their words, with no period and no request to any archive. Use it to find a stored page again; use search_past to research a topic in a period. Returns hits in the same form as search_past and a data.answer_id for trails and history.

#### `fetch`: Look up one archived capture

Look up one archived capture of an address: title, capture time, dateline, period label and the Wayback Machine link. when picks the capture nearest that time. A Wayback replay link is read as the address and time it points to. Each call may make up to 6 requests to the Internet Archive, so fetch only pages you will use, and give the reader replay_url. On this shared server no page text is returned (text is empty) and the live web is never fetched.

#### `history`: List the versions of one address in the Wayback Machine

List the versions of one address held by the Wayback Machine: captures grouped by content, each with its first and last capture time, the number of captures and a replay link to the first. Give url, or answer_id with hit_id from a search_past or search result. date_from and date_to narrow the captures. Makes one request to the Wayback Machine's CDX API unless the answer is cached.

#### `timeline`: Count stored evidence per year or month

Count the stored evidence for a topic per year or month, split by period label, using only this install's stored pages and no request to any archive. Use it to see when a topic was written about; use search_past for the pages themselves. A bucket is counted by the first of a page's dateline, capture time and evidence date that falls in the period.

#### `trails`: Trails from one result

Follow on from one result: pages linked from it, its blogroll, other pages of the same voice and, in local mode, pages bookmarked with the same tags. A trail only ever leads to a page the same answer already returned, never to a new address. Give answer_id and hit_id from search_past or search; answers expire after 24 hours.

#### `answer_past`: Answer from the period with exact quotes

Answer a question from the period with exact quotes. data.text is a short plain-text answer: each quote is numbered and followed by its voice, dates, period label and Wayback Machine link, and the coverage statement comes last. data.answer is the same answer as structured data. Quotes are copied exactly from stored captures and checked before they are returned. The period section holds only P1, P2 and E; later copies of period pages (P3) are listed apart. When fewer than two pages give period evidence, the answer opens with "No period evidence found in what was searched." Give date_from, date_to or both; without them the period is everything up to the end of the current year. Repeat the numbered quotes and their links as given and add no claim of your own. On this shared server a quote is at most 25 words and 10 percent of its page, with one quote per page and three per voice.

#### `verify_answer`: Check an answer's quotes, dates and labels

Check an answer before relying on it. Every quote must be the exact text of the stored page it cites, not excluded, allowed in this mode, labelled and placed in the right section, within the quote limits and numbered in order. Give the answer object as answer_past returned it in data.answer. Returns report.ok and the errors by quote number; a quote that fails is dropped, never repaired. Makes no request to any archive.

#### `coverage`: What this install can search

Say what this install can search before asking: each search lane and fetch step with its status and the reason, the sources with their licences, the request budgets left today, the exclusion ledger's version, how many days this install keeps the questions it is asked (questions_kept_days; 0 means they are never stored) and the tools available in this mode. Makes no request to any archive.

### Tools in local mode

10 tools, in the order the server lists them.

#### `search_past`: Search the web's past by topic and period

Search the web's past by topic and period. Give the topic in plain words and a period with date_from, date_to or both (YYYY, YYYY-MM or YYYY-MM-DD; a year means the whole year). Returns pointers to archived pages. Each hit has its capture time (capture_ts), the date the page gives itself (dateline), a period label and replay_url, the Wayback Machine link to give the reader. Labels: P1 dated and captured in the period; P2 captured in the period with no dateline; E written before the period and captured in it; P3 dated in the period but only a later capture is held, so the text may have changed; B captured before the period; L captured after it; U dates in conflict. Only P1, P2 and E are evidence from the period. Quote only snippet text returned here, word for word, with its link. data.answer_id with a hit_id is what trails and history take. Read coverage: it lists every source searched or skipped and why. When nothing is found, say it was not found in the sources searched, never that it did not exist. In local mode the Delicious and Hacker News lanes may run, and pages gone from the live web are listed in dead_pages with archived copies in archived_of_dead.

#### `search`: Search this install's stored pages

Search the pages this install has already stored, by their words, with no period and no request to any archive. Use it to find a stored page again; use search_past to research a topic in a period. Returns hits in the same form as search_past and a data.answer_id for trails and history.

#### `fetch`: Look up one archived capture

Look up one archived capture of an address: title, capture time, dateline, period label and the Wayback Machine link. when picks the capture nearest that time. A Wayback replay link is read as the address and time it points to. Each call may make up to 6 requests to the Internet Archive, so fetch only pages you will use, and give the reader replay_url. In local mode up to max_chars characters of the stored text are returned, and a page asked for with no past date may be fetched from the live web.

#### `history`: List the versions of one address in the Wayback Machine

List the versions of one address held by the Wayback Machine: captures grouped by content, each with its first and last capture time, the number of captures and a replay link to the first. Give url, or answer_id with hit_id from a search_past or search result. date_from and date_to narrow the captures. Makes one request to the Wayback Machine's CDX API unless the answer is cached.

#### `host_as_of`: List a host's captured pages in a period

List the pages of one host captured in a period, with one request to the Wayback Machine's CDX API and at most max_pages pages. Give a bare host name and at least one of date_from and date_to. complete is false when the list was cut at max_pages. Available in local mode only.

#### `timeline`: Count stored evidence per year or month

Count the stored evidence for a topic per year or month, split by period label, using only this install's stored pages and no request to any archive. Use it to see when a topic was written about; use search_past for the pages themselves. A bucket is counted by the first of a page's dateline, capture time and evidence date that falls in the period.

#### `trails`: Trails from one result

Follow on from one result: pages linked from it, its blogroll, other pages of the same voice and, in local mode, pages bookmarked with the same tags. A trail only ever leads to a page the same answer already returned, never to a new address. Give answer_id and hit_id from search_past or search; answers expire after 24 hours.

#### `answer_past`: Answer from the period with exact quotes

Answer a question from the period with exact quotes. data.text is a short plain-text answer: each quote is numbered and followed by its voice, dates, period label and Wayback Machine link, and the coverage statement comes last. data.answer is the same answer as structured data. Quotes are copied exactly from stored captures and checked before they are returned. The period section holds only P1, P2 and E; later copies of period pages (P3) are listed apart. When fewer than two pages give period evidence, the answer opens with "No period evidence found in what was searched." Give date_from, date_to or both; without them the period is everything up to the end of the current year. Repeat the numbered quotes and their links as given and add no claim of your own.

#### `verify_answer`: Check an answer's quotes, dates and labels

Check an answer before relying on it. Every quote must be the exact text of the stored page it cites, not excluded, allowed in this mode, labelled and placed in the right section, within the quote limits and numbered in order. Give the answer object as answer_past returned it in data.answer. Returns report.ok and the errors by quote number; a quote that fails is dropped, never repaired. Makes no request to any archive.

#### `coverage`: What this install can search

Say what this install can search before asking: each search lane and fetch step with its status and the reason, the sources with their licences, the request budgets left today, the exclusion ledger's version, how many days this install keeps the questions it is asked (questions_kept_days; 0 means they are never stored) and the tools available in this mode. Makes no request to any archive.
