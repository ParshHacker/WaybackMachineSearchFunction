# pastsearch

Ask the web's past by topic.

pastsearch is an open-source Python project (Apache-2.0) for people and AI systems who want to know what the web said about a subject during a span of time. It answers with dated pointers to archived pages, mostly captures in the Internet Archive's Wayback Machine, and never with a copy of the pages themselves. The Wayback Machine is keyed by address and has no full-text or topic search across its HTML captures, so pastsearch builds a dated map from topics to addresses (from directory listings, citations, links and bookmarks) and lets the archives remain the body store.

**Status, 18 December 2026.** This is an early, unfinished release, published so that anyone can use what works and carry on with what does not. On `main`, the library and the command line work, with about 5,300 offline tests passing: search across lanes, the polite Wayback Machine client, the fetch chain, ranking, timelines and short extractive answers. It has not yet sent one request to the Internet Archive or to any other outside service. The server, more lanes and the wiring of the side modules are unfinished, on the branches `track-c`, `track-d` and `wip-join`. [STATUS.md](STATUS.md) has the details, and it is the page to trust where the sections below are out of date. Why the project exists, in the maintainer's own words, is in [WHY.md](WHY.md). What this release leaves out, and what the maintainer intends for whoever carries it on, is in [LIMITS_AND_INTENT.md](LIMITS_AND_INTENT.md).

## Three dates, never merged

Every pointer keeps three dates apart, and one never upgrades another:

- **evidence date**: when a person signalled the page (a directory listing, a citation, a link, a bookmark);
- **capture time**: when an archive copied the page (a 14-digit Wayback timestamp once it is known);
- **dateline**: when the page says it was written.

A 2006 bookmark and a 2014 capture do not make the 2014 text "from 2006". From the dateline, the capture and the window asked about, code (not a model) computes a period label: P1, P2 and E count as evidence from the period, while P3, B, L and U do not. The rules are in pastsearch/dating.py.

## The absence sentence

pastsearch never says that something did not exist. When nothing is found, every answer uses this one fixed sentence, defined in pastsearch/coverage.py:

> No evidence was found in the sources searched. That is not evidence that none existed.

Each answer also carries a coverage statement written by code: which sources were searched or skipped and why, the window each covered, and the version of the exclusion ledger. When no source could be searched at all, the statement says "No source was searched." instead of the absence sentence.

## Install

You need Python 3.12 or newer and git.

```
git clone <the repository URL> pastsearch
cd pastsearch
python -m venv .venv
```

Activate the environment. On Linux or macOS:

```
. .venv/bin/activate
```

On Windows (PowerShell):

```
.venv\Scripts\Activate.ps1
```

Then install the package with its development tools (pytest and ruff):

```
pip install -e ".[dev]"
```

The quotes keep some shells from reading the brackets; `pip install -e .[dev]` is the same command. The dependencies are httpx, idna, lxml, warcio, trafilatura, htmldate, duckdb, pyyaml, fastmcp and wayback. Nothing needs a GPU. The optional entailment checker of the AI path loads transformers and torch only if they are installed and only when it is used; every test passes without them.

Check the install:

```
pastsearch --version
pastsearch config
```

`pastsearch config` prints the effective configuration as JSON, including the User-Agent that would be sent. Those two commands are the whole command line today. The search, fetch and ingest commands are being built.

## Configure

Every setting has a default, so pastsearch runs with no configuration at all. The operator (the person running an install) changes settings in three layers, where a later layer wins:

1. the defaults in pastsearch/config.py;
2. a YAML file, named with `--config PATH` or by the `PASTSEARCH_CONFIG` environment variable. An unknown key is an error, so a typo never passes silently;
3. environment variables `PASTSEARCH_<SETTING>` in upper case, such as `PASTSEARCH_CONTACT` or `PASTSEARCH_ARCHIVE_ROOT`.

Two settings matter before anything else:

- **contact**: an e-mail address or URL where the Internet Archive can reach the operator. It goes into the User-Agent, `pastsearch/<version> (+<contact>)`. Until it is set, the User-Agent carries the reserved address `contact-not-set@example.invalid` and pastsearch logs a warning. Addresses on reserved test names (example.com, example.org, example.net, .invalid, .example, .localhost) also count as unset.
- **archive_root**: the folder that holds the store, the WARC files and the ledgers. The default, `/archive/offline`, suits the planned Linux host; on another machine set your own. The store lives in `<archive_root>/pastsearch` unless `data_root` is set.

A small YAML file might read:

```yaml
# Replace with an address or URL that reaches you. While it ends in
# .invalid, pastsearch treats the contact as unset and logs a warning.
contact: "operator@replace-me.invalid"
archive_root: "~/pastsearch-archive"
mode: shared
```

Secrets never go into the YAML file or into any setting. Two live only in the environment: `PASTSEARCH_TOKEN` (the operator's access token) and `PASTSEARCH_LEDGER_KEY` (the key that signs the exclusion feed). No setting, log line or error message ever shows their values.

Rates and caps can be lowered in the configuration but never raised above the ceilings described under "Manners toward the Internet Archive". A value above a ceiling is refused at start.

## Run the tests

From the repository root, with the environment active:

```
python -m pytest -q
python -m ruff check .
python -m ruff format --check .
```

The tests are offline and deterministic. They make no network request, use injected clocks instead of real waiting, and use invented data on example.com, example.org and example.net. No test contacts the Internet Archive or any other archive.

## Manners toward the Internet Archive

The Internet Archive says the Wayback Machine is built for human readers, and it publishes no numeric request limits. pastsearch is a public tool, so whatever its defaults allow is multiplied by every install that runs them. It is therefore built to ask the Archive for as little as possible, slowly, and to say who is asking.

What holds today, in pastsearch/net.py and pastsearch/config.py:

- **One door.** Every remote request goes through one place, `Net`. It sends the User-Agent with the operator's contact, takes no proxy from the environment, has a 15-second time-out and an overall deadline, refuses bodies above a size cap, and never retries: the caller decides what to do next.
- **Slow by default, with ceilings.** CDX lookups are paced at 24 a minute at most, page fetches at 2 a second at most (1 a second for the background worker), and one answer may send at most 6 requests to the Archive. These numbers are ceilings: a configuration may go slower, and a faster value is refused. The 24-a-minute figure comes from a third party and has not been confirmed by the Archive.
- **Every hop counts.** Redirects are followed one hop at a time, and any request that reaches archive.org is counted and paced as Archive traffic, even when it started as a link to the live web.
- **One process at a time.** A lock file lets only one process send to the Archive, so a second command beside a running server cannot double the pace.
- **Rate limits are honoured.** A 429 (or a 503 with Retry-After) holds every further request to the Archive for the time Retry-After asks, but never less than 10 seconds or more than a day, and for 60 seconds when no usable Retry-After is given. Requests that were already waiting are checked again and not sent.
- **Offline is not an emergency.** After 3 consecutive failures pastsearch treats the Archive as offline, lets one probe through every 30 seconds, and fails at once instead of hanging. A dead blog on the live web never counts as an outage.
- **Caching.** The store keeps CDX answers for 7 days and availability answers for 30, and an answer served from the cache sends nothing to the Archive.
- **The worker is off.** The background worker that could fetch pages ahead of questions is off by default (`worker_enabled: false`).
- **A daily budget of 1,000.** By default one install may send at most 1,000 requests a day to the Archive, counting CDX lookups and page fetches from tools and worker together. Today the store keeps the daily count, and the refusal once the budget is used up is being built with the retrieval stage, because no lane sends to the Archive yet. The setting has its own ceiling of 50,000.
- **Documented endpoints only.** The Wayback client being built uses only the CDX, availability and replay endpoints the Archive documents. Nothing in pastsearch calls the undocumented `/__wb/` search back ends.
- **People's browsers load playback.** Replay and calendar links are built as text for a person to open (pastsearch/linkout.py). pastsearch never fetches a link-out, and the "Save Page Now" link opens the form only, so following it can never trigger a capture.
- **Jobs on the Archive's own files.** The census, join and extraction jobs in pastsearch/topicindex are meant to run where the CDX and WARC files are. They refuse any remote input and make no network request.

What is being built with the retrieval stage: the enforced daily budget; a longer hold for a 429 with no Retry-After (15 minutes, doubling on each further 429 up to 24 hours, and a stop until the next day after the third in one day), kept across restarts; and holds for the other public archives.

What is planned: a configuration above 1,000 requests a day will refuse to start without a file recording the Archive's written permission, and `pastsearch load report` will show each install its own daily counts. Anything that enumerates a host, a prefix or a collection counts as bulk use, and pastsearch makes no bulk calls by default.

## Modes: shared and local

An install runs in one of two modes, set by the `mode` setting. The default is `shared`. The rules are in pastsearch/mode.py.

- **shared**: other people may reach the server. Answers carry pointers and short quotes only: no full stored text, no playback of stored copies, no host enumeration, nothing queued for the worker from a question, no sources whose licence keeps them on this machine (Delicious, Hacker News), no remote model, and the AI path's entailment check cannot be switched off. Withdrawn personal sites are hidden. Quotes are limited by settings (at most 25 words and 10% of a page, one per result and three per voice).
- **local**: only the operator. Full text from the operator's own store, stored-copy playback, host enumeration and the private sources are allowed, and the entailment check may be switched off.

A server configured as local still treats a request as local only when the request carries no proxy header and either presents the operator's token or, while no access token is configured at all, comes from this machine, addressed to this machine by name and not sent from another site (no foreign Origin, Referer or Sec-Fetch-Site). A request that names a proxy in a header is shared. A proxy that adds no header (a plain TCP tunnel, or a reverse proxy left at its defaults) cannot be told from the operator, so a deployment behind one must run in shared mode or configure a token: once any token exists, local mode needs the operator's own token. A bind address other than loopback needs an access token: the start-up check in pastsearch/mode.py refuses it otherwise. The server that will run that check is planned.

## Licences of data

The code is Apache-2.0 (see LICENSE and NOTICE). The data sources keep their own licences, recorded in pastsearch/data/sources.json and applied by pastsearch/licences.py. A source whose terms are unknown is refused for anything that would redistribute it.

| source | licence | may be redistributed | served in shared mode |
|---|---|---|---|
| DMOZ Open Directory | CC-BY-3.0 | yes | yes |
| Wikipedia links and citations | CC-BY-SA-4.0 | yes | yes |
| Internet Archive Wayback Machine | the Archive's terms | unknown | pointers and replay links |
| Common Crawl | its terms of use | no | pointers and capped quotes |
| Arquivo.pt | unknown | unknown | pointers and replay links |
| Delicious bookmarks (SocialBM0311) | research only | no | no |
| Hacker News | unknown | unknown | no |
| live web pages, the local store, bulk ingests | each page's own | no | pointers and capped quotes |

Page text is never exported. The open topic index exports only pointer facts (address, topic label, evidence date, source and licence), drops anything the exclusion ledger names, and refuses any source the manifest does not mark as redistributable. The terms recorded for each source still need a person to read them; until then each entry keeps `terms_checked_on` empty.

## What is in the repository

Statuses: **built** means the module and its tests are in the repository; **being built** means the retrieval stage is writing it now; **planned** means it is designed but not started.

| part | path | status |
|---|---|---|
| configuration | pastsearch/config.py | built |
| date, URL and digest helpers | pastsearch/util.py | built |
| result objects (Page, Hit) | pastsearch/models.py | built |
| the one door for remote requests | pastsearch/net.py | built |
| store: SQLite, full-text index, WARC files | pastsearch/store.py | built |
| text, dateline and link extraction | pastsearch/extract.py | built |
| application container | pastsearch/app.py | built |
| command line (`--version`, `config`) | pastsearch/cli.py | built |
| period labels | pastsearch/dating.py | built |
| coverage statements | pastsearch/coverage.py | built |
| response envelope | pastsearch/envelope.py | built |
| SURT join keys | pastsearch/surt.py | built |
| voices (who wrote a page) | pastsearch/voice.py | built |
| exclusion ledger | pastsearch/ledger.py | built |
| licence manifest and gates | pastsearch/licences.py | built |
| shared and local modes | pastsearch/mode.py | built |
| access tokens and usage limits | pastsearch/keys.py | built |
| source readers: shared row builder | pastsearch/sources/_common.py | built |
| DMOZ directory dumps | pastsearch/sources/dmoz.py | built |
| Wikipedia citations and external links | pastsearch/sources/wikipedia.py | built |
| evidence row schema and Parquet files | pastsearch/topicindex/schema.py | built |
| public topic-index export | pastsearch/topicindex/export.py | built |
| CDXJ projection for joins | pastsearch/topicindex/cdxj.py | built |
| Archive-side census and CDX join | pastsearch/topicindex/census.py | built |
| Archive-side extraction job | pastsearch/topicindex/extract_job.py | built |
| page quality (parked, soft 404, thin) | pastsearch/quality.py | built |
| crawl priority | pastsearch/priority.py | built |
| link-outs (replay, calendar, search pages) | pastsearch/linkout.py | built |
| citations (CSL-JSON, BibTeX, text) | pastsearch/cite.py | built |
| compare two captures | pastsearch/compare.py | built |
| trail files (JSON, CSV, Markdown) | pastsearch/trailfile.py | built |
| media references in old pages | pastsearch/media_extract.py | built |
| model profiles | pastsearch/ai/profile.py | built |
| client for OpenAI-compatible model servers | pastsearch/ai/llm.py | built |
| context packer and its static prompt | pastsearch/ai/packer.py | built |
| entailment check of claims | pastsearch/ai/verify.py | built |
| evaluation harness: gold set and checks | pastsearch/eval/gold.py, pastsearch/eval/checks.py | built |
| evaluation harness: metrics and recorded model answers | pastsearch/eval/metrics.py, pastsearch/eval/cassette.py | built |
| evaluation harness: runs and reports | pastsearch/eval/run.py, pastsearch/eval/report.py | built |
| open export: licence detection | pastsearch/openexport/detect.py | built |
| open export: opt-out and opt-in signals | pastsearch/openexport/signals.py | built |
| open export: near-duplicate clusters | pastsearch/openexport/cluster.py | built |
| Wayback client (CDX, availability, replay) | pastsearch/wayback.py | being built |
| fetch chain and Common Crawl | pastsearch/fetch.py, pastsearch/commoncrawl.py | being built |
| lanes (local store, Delicious, Arquivo.pt, Hacker News) | pastsearch/lanes/ | being built |
| bulk ingest of WARC and ARC files | pastsearch/bulk_ingest.py | being built |
| ranking and search | pastsearch/rank.py, pastsearch/search.py | being built |
| timelines and trails | pastsearch/timeline.py, pastsearch/trails.py | being built |
| extractive answer and citation check | pastsearch/answer_extractive.py, pastsearch/citecheck.py | being built |
| search, fetch and ingest commands | pastsearch/cli.py | being built |
| the librarian loop (plan, retrieve, select, validate, verify) | pastsearch/ai/librarian.py | planned |
| HTTP routes and MCP tools (FastMCP serving) | none yet | planned |
| companion web page | none yet | planned |
| open export gate, dry run, writer and recheck | none yet | planned |
| training | none yet | planned |

## Documentation

- [Architecture](docs/architecture.md): the modules and how data flows between them.
- [Adding a lane](docs/adding-a-lane.md): how a new source of search results will plug in.
- [Open WebUI](docs/open-webui.md): connecting a chat front end through MCP, once serving exists.
- [The librarian's static prompt](docs/policy-prompt.md): what the AI path's fixed instructions require.
- [Contributing](CONTRIBUTING.md): the rules every change follows.

The evaluation harness has its own notes in [eval/README.md](eval/README.md). The reasons behind each default are recorded in DECISIONS.md, and the history of each milestone in CHANGELOG.md.

## Licence

Apache License 2.0. See LICENSE and NOTICE.
