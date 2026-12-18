# The companion page

The companion is the web page a pastsearch server shows at `/`. It is for people browsing the
web's past: a map of what was written about a topic in a period, not a wall of text. You ask about
a topic and a period, and the page shows a timeline, the voices (the sites and people) that wrote
about it, and cards for the pages found. Each card opens a reading pane with the capture's facts, a
short quote and a link that opens the archived page on the Wayback Machine, where the reading
happens.

It is three static files served by the same process as the API (`pastsearch/web/index.html`,
`pastsearch/web/app.js` and `pastsearch/web/style.css`, mounted by `pastsearch/companion.py`). It
has no build step and no framework, loads nothing from any other site, and calls five routes of the
API ([api.md](api.md)). Start the demo (`pastsearch demo`, or `python -m pastsearch.mock`) and open
`http://127.0.0.1:8000/` to see it over invented pages.

## What the page shows

- **The mode line and the notice.** Whether the server is in shared or local mode, and the
  server's notice when it has one (the demo's says that everything is invented).
- **The ask box.** A topic (up to 500 characters) and a period: From, To or both, each a year
  (`2004`), a month (`2004-06`) or a day (`2004-06-15`). The page asks for a period before it
  calls: a question with neither is not sent. Example asks offered by the server appear under the
  box.
- **What happens to questions.** Under the ask box, one sentence from the server's
  `questions_kept_days` (reported by the `coverage` route): "This server does not store the
  questions it is asked." when it is 0; "This server keeps the questions it is asked for N days,
  for the operator's review." when it is more; and "This server may keep the questions it is
  asked." when the server did not say. A server keeps the question of each search for
  `asks_retention_days` days unless its operator sets 0 (see [deploy.md](deploy.md#questions)).
- **The summary line**, written by the page from the results, not by a model: "N pages from M
  voices; K are evidence from the period (P1, P2, E)."
- **Coverage, always visible** after an ask: one line per source (lane) with its status in words
  (searched, offline, daily budget spent, request cap reached, not enabled, not ingested yet, timed
  out, failed, cooling down, rate limited) and the reason, the period covered, the number of
  requests made to the Internet Archive for this answer, the exclusion ledger's version and the
  server's notes. When nothing is found the page says: "No evidence was found in the sources
  searched. That is not evidence that none existed."
- **The timeline.** One bar per year, split by period label, with a legend. Choosing a year asks
  again for that year alone; "Show the whole period" goes back.
- **Voices.** One row per voice with its kind, how many pages it has and their labels. Choosing a
  voice shows only its cards (no new call); "Show all voices" resets.
- **Cards**, grouped by period label (the default) or by voice, optionally only pages with their
  own dateline. Each card shows the title (else the address), the host, the period label as a
  badge with its words, the dates with what each is ("captured", "dated"), the lanes that found it,
  the short quote, and the evidence when there is some. "Read" opens the pane.
- **The reading pane.** The capture's facts (address, capture time, the page's own date and what it
  rests on, the period label in words), the snippet as a short quote labelled with its capture
  date, and the link "Open on the Wayback Machine", which opens the capture in a new tab. In local
  mode the pane also shows the stored copy held on this machine, as text in a scrolling block
  ("Shown in part" when it was cut). "List versions" asks the Wayback Machine once for the
  versions of the page; "Trails" lists where to go next (pages it links to, its blogroll, other
  pages of the same voice), and a trail to a page of the current results opens its card.
- **Copy citation** in the pane, and "Copy opened pages as citations" in the path strip, which
  lists the pages opened so far. A citation reads: title, address, "Archived copy captured
  YYYY-MM-DD HH:MM UTC by the Internet Archive's Wayback Machine (period label ...)", the Wayback
  Machine link and "Accessed" with the day's UTC date.
- **Pages gone from the live web** (local mode only), with archived copies of them when known.
- **Errors** in plain words with the wait when the server gives one ("Try again in N s"); the
  question stays in the box.

The period labels in words: P1 "dated and captured in the period"; P2 "captured in the period, no
date on the page"; E "written before the period, captured in it"; P3 "dated in the period, later
capture: text may have changed"; B "captured before the period"; L "captured after the period"; U
"dates conflict or cannot be read".

## The calls it makes

The page calls the API through one function and only with `GET`, sending no token. Its five calls
are listed in one block of `pastsearch/web/app.js` (between the markers `API_CALLS:BEGIN` and
`API_CALLS:END`), which a test checks against the OpenAPI document:

| Call | When | Parameters |
|---|---|---|
| `/v1/coverage` | when the page starts: the mode, the lanes, the notice, the example asks, `questions_kept_days` | none |
| `/v1/search_past` | each ask, and each choice of a year on the timeline | `query`, `date_from`, `date_to`, `limit` (30) |
| `/v1/fetch` | opening a card in local mode only, for the stored copy | `url`, `when` (the capture's 14-digit time), `max_chars` (20000) |
| `/v1/history` | "List versions" | `answer_id`, `hit_id` |
| `/v1/trails` | "Trails" | `answer_id`, `hit_id`, `limit` (20) |

In shared mode the reading pane is built from the search result itself, with no call. The page's
calls pass the same gate and limits as any other caller's; the page files themselves are not gated
or counted.

## Privacy

- **No request to any other site.** The page loads only its own three files and calls only its
  own server. It has no fonts, images, scripts or styles from elsewhere and asks for no favicon.
  The server sends a strict Content-Security-Policy with it (`default-src 'self'`, no inline
  script, `connect-src 'self'`, `frame-src 'none'`, `frame-ancestors 'none'`), and the page carries
  the same policy in a meta tag.
- **The Wayback Machine is opened only when you click.** Nothing is loaded from the Internet
  Archive until you choose "Open on the Wayback Machine"; it then opens in a new tab, with
  `noopener` and `noreferrer`, so the Archive is not told which page sent you. Every link the page
  makes starts with `https://web.archive.org/web/`. A page's live address is shown as text, never
  as a link.
- **No referrer** is sent with any request (`Referrer-Policy: no-referrer`, and a meta tag).
- **Nothing is kept in the browser.** The page uses no cookies and no browser storage; a reload
  starts afresh.
- **Archived text is shown as text.** Every title, snippet, address, note and stored copy is
  inserted as text, never as HTML, so a hostile archived page cannot run anything in the page. No
  archived page is framed inside the companion.
- **On the server.** The server may keep questions, as the sentence under the ask box says; it
  counts usage per route with no question text, and writes no question to its logs. See
  [api.md](api.md#what-this-server-keeps).

## Keyboard and screen readers

Everything can be done from the keyboard:

- `/` moves to the ask box (a switch at the foot of the page turns this key off);
- Tab and Shift+Tab move between controls, with visible focus rings; the first control skips to
  the results;
- on the timeline the arrow keys (and Home, End) move between years, and Enter or Space chooses
  one;
- Esc closes the reading pane, and focus returns to the card that opened it;
- focus moves to new content when it arrives.

The page has one main heading, every input has a label, and replies are announced once through a
polite status region. Below 1100 pixels wide the reading pane covers the window and the page behind
it is made inert. The page follows the system's light or dark setting and its reduced-motion
setting.

## Changed from the prototype

The page started from a prototype written against an imagined API. Where the prototype expected
something the real API does not give, the page was changed, not the API:

1. The guide (`POST /v1/guide`): its replies, actions and trails. The summary line and the trails
   route take its place; the extractive answer stays an API, MCP and OpenAI-compatible feature.
2. `GET /v1/hosts`: voices come from the `voices` of `search_past`.
3. `GET /v1/capture` and the local copy route: the pane is built from the hit in shared mode and
   from `fetch` in local mode; there is no `/v1/local/` route.
4. Playback inside the page (framing): `frame-src 'none'`; the Wayback Machine opens in a new tab.
5. `timeline_window` (counts outside the asked period) and the rule that the count per year equals
   the hits per year: the timeline covers the asked period only.
6. Cursor paging and answer ids made by the page: answer ids come from the server and expire after
   24 hours.
7. The 14-digit `capture_ts`, `voice_key`, `first_bookmarked`, `tags` and `n_users` of the
   prototype's page object: the API gives an ISO `capture_ts`, `voice`, `evidence_date` with
   `evidence_basis`, and (local mode only) `extra.tags` and `n_users`.
8. The lane statuses `out_of_range` and `policy_excluded`: the API uses the statuses of
   `pastsearch/coverage.py`.
9. The prototype's controls that simulated failures (no framing, offline, cooldown, failure): the
   demo's `X-Pastsearch-Demo-Fail` header replaces them for API callers (see
   [api.md](api.md#failures-on-demand-demo-only)).
10. The `Referer` origin on Wayback Machine links: links now send no referrer.
