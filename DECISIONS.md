# Decisions

Every default and deviation chosen so far, each with the reason in one line.
The build brief allows the team to pick a sensible default and write it down
here. Anything that cannot be undone, or that costs money or space, goes to the
operator first.

## Platform and packaging

- **Target Python 3.12, developed on 3.15.** The deployment host runs Ubuntu 24.04, which ships Python 3.12. `requires-python = ">=3.12"` and ruff's `target-version = "py312"` are set, and `tests/test_project.py` parses every file with the 3.12 grammar. One `pytest` run on a 3.12 host is still owed, because only 3.15 is installed on the dev machine.
- **Newer-but-allowed syntax:** `net.submit_in_context` uses PEP 695 generics, which are valid on 3.12 and which ruff asks for (UP047). `extract` uses possessive regex quantifiers (3.11+). The tests use `datetime.UTC` (3.11+).
- **Sync library, no asyncio.** It is easier to reason about rate limits and locks in plain threads.
- **setuptools build; the version is read from `pastsearch.__version__`.** That gives one place to bump it. `__init__.py` has no imports so the build can read it.
- **Dependency lower bounds** (httpx 0.28, warcio 1.7, trafilatura 2.0, htmldate 1.9, duckdb 1.1, pyyaml 6.0, fastmcp 4.2, wayback 0.5.1). These are conservative floors chosen at scaffold time. The suite has only been run against the newer versions in `.venv` (httpx 0.29, warcio 1.8.2, trafilatura 2.4, htmldate 1.11, duckdb 2.0.1, fastmcp 4.2.9).
- **No `readme` entry in `pyproject.toml` yet.** A missing README breaks `pip install`. Add `readme = "README.md"` when the README lands (M3).
- **A minimal `pastsearch/cli.py` in M0** (`--version`, `config`). The console script then resolves, and the operator can check paths, rates and the User-Agent before any live run. M1 adds the real commands.
- **pytest ignores urllib3's SOCKS `DependencyWarning`.** Importing trafilatura raises it, and pastsearch never uses a SOCKS proxy.
- **`.gitignore` ignores every data file** (`*.db`, `*.warc.gz`, `*.parquet`, ...) **except under `tests/fixtures/`.** Stores and archives never belong in the repository, but the offline tests need their small fixtures.
- **Test data uses reserved names only** (`.example`, `.test`, `.invalid`, `example.com`). The project may be published, and no real person or domain should appear in it.

## Architecture

- **`net.py` is added to the brief's module list as the single choke point** for every remote request. The per-answer cap, the token buckets, the offline detector, the rate-limit holds, the time-outs and the User-Agent then hold in one place.
- **`app.py` is added as the container:** one `Config`, one `Store` and one `Net` per process. The buckets and holds live on the `Net`, so tools and the worker share the Archive's pace only when they share it.
- **`models.py` (Page) and `util.py` (dates, URLs, hosts, digests)** are shared by every lane, so provenance and dates mean the same thing everywhere.
- **Lanes join `App` as lazy attributes (`functools.cached_property`) and register their clean-up with `App.on_close`.** A command that needs only the store then never builds the rest.

## Configuration (`config.py`)

- **Paths:** `archive_root=/archive/offline` and `models_root=/archive/models`, as in brief section 2. `data_root`, `warc_root` (one sub-folder per source), `delicious_root` and `wishlist_path` follow from them unless set. This keeps one root to move when the archive pool changes host.
- **Contact `contact-not-set@example.invalid`.** It is a reserved, undeliverable address until the operator gives one. `contact_is_placeholder` also treats `.invalid`, `.example`, `.localhost` and `example.com/.net/.org` as placeholders, and `App` logs a warning while it is set.
- **Rates and caps from brief section 5:** CDX 24/min, tool page fetches 2/s, worker 1/s, 6 Wayback requests per answer, 20,000 CDX rows and 50,000 fetches a day, CDX cache 7 days, availability cache 30 days, 15 s time-out, offline after 3 consecutive failures.
- **`offline_probe_seconds=30`.** While offline, one probe every 30 s is enough to notice the uplink is back without hammering a dead link.
- **`store_live=True`, `check_dead_limit=10`, `max_body_bytes=5,000,000`.** A live page is evidence too. Ten dead-link checks bound one answer's work, and 5 MB is far above any HTML page of the era.
- **Snowball defaults:** `depth_limit=2`, `per_host_daily_cap=200` and `useful_threshold=0.35` follow brief section 8, plus a polite per-host share. The deny list is the brief's (`reddit.com`, `fanfiction.net`, `archiveofourown.org`, `pinterest.*`, `facebook.com`, `twitter.com`, `x.com`). The allow list starts empty.
- **`shallow_patterns`** (`^forums?\.`, `^boards?\.`, `/viewtopic\.php`, `/showthread\.php`, `/forums?/`, `/threads?/`) are searched in the host and in the path with its query (`Config.is_shallow`). Forum threads are worth one page, never a crawl.
- **Optional lanes:** Arquivo.pt, HN and Common Crawl are on by default. SearXNG and pywb are off until a URL is given, because only those services are optional installs.
- **Precedence: defaults, then YAML (path or `PASTSEARCH_CONFIG`), then `PASTSEARCH_<FIELD>` variables.** Env text is converted to the field's type.
- **An unknown YAML key or a value of the wrong type raises `ValueError`, and a named file that does not exist raises `FileNotFoundError`.** A typo must never pass silently.
- **An empty `PASTSEARCH_*` variable counts as unset.** A blank line in a compose file then cannot wipe the deny list. A list can be cleared only in YAML.
- **`Config` validates itself when it is built** (positive rates, caps that are not negative, a threshold in 0..1, valid regexes). A bad setting then fails at start, not mid-crawl.
- **A trailing `/` is removed from `pywb_url` and `searxng_url`.** URLs are built by joining with `/`.
- **`dataclasses.replace` copies derived paths as they are.** Pass them as `None` to derive them again (this is documented in the module).

## Utilities (`util.py`)

- **`parse_date`:** a naive value means UTC. Wayback timestamps of 4 to 14 digits and whole numbers are read by their digits, never as Unix seconds. With `end=True` a partial date gives the last second of its period. A bad value gives None. Dates from old pages and from models are messy, and an exception would break an answer.
- **The year-2000 CDX timestamp repair** (a stray `00` before the month or day) is the same one the EDGI `wayback` package makes, so such captures still parse.
- **`in_window` is inclusive at both ends.** A date-only upper bound means the whole day. An upper bound at exactly midnight UTC is read as date-only. An unreadable bound matches nothing. A page is never claimed for a period on a date we could not read.
- **`url_key` ignores** scheme, `www.`, default ports, case, a trailing slash, the fragment, the order of query parameters and needless percent-escapes. The host is reversed as in the Wayback's own `urlkey`, so two spellings of one page meet and one site sorts together.
- **`same_site`:** sibling subdomains are different sites, and shared hosting parents (`blogspot.com`, `livejournal.com`, `geocities.com`, ...) are never "the same site" as the blogs under them. One blog is one voice, and a dead blog that redirects to its platform has gone elsewhere.
- **`host_matches`:** a plain pattern covers the host and its subdomains. A pattern with a wildcard is a glob tried on the host and each parent domain. That is how a deny list is usually meant.

## Network (`net.py`)

- **Order before sending:** uplink check, rate-limit hold check, per-answer budget, token bucket wait, send. Nothing that would be refused costs budget or waits.
- **Token buckets space permits evenly with no burst.** Each caller reserves its slot under a lock and sleeps outside it. The Archive asks for a steady pace, and threads must not crowd one interval.
- **A worker page fetch waits on the 1/s worker bucket and then on the shared 2/s page bucket.** The worker never exceeds 1/s, and tools and worker together never exceed 2/s.
- **The offline detector ignores failures of kind `live`.** A dead blog is not an outage. While offline, `Offline` is raised at once, and one probe per `offline_probe_seconds` is let through (the first one that long after the flip).
- **Rate-limit holds apply only to the kinds `cdx` and `wayback_page`, and `web.archive.org` and `archive.org` share one hold.** They are one service. A 429 from Common Crawl or a live site goes back to the caller as a response.
- **A Retry-After value is clamped to between 0 s and one day, the default is 60 s, and HTTP dates are understood.** A hostile or broken header cannot stall the process for ever.
- **Nothing is ever retried.** That rule is in the brief, and the caller decides what to do next.
- **Wayback requests made with no `answer_budget` open have no per-answer cap.** The frontier worker between answers is bounded by its daily budget in the store instead. They are still counted in `wayback_requests` and still wait on the buckets.
- **A per-call time-out can shorten the configured 15 s but never lengthen it,** so no lane can hang an answer.
- **A User-Agent passed by a caller is dropped.** pastsearch always identifies itself the same way.
- **A malformed or non-http(s) URL raises `NetError` before any accounting.** A bad link says nothing about the uplink, so it spends no budget and does not count toward going offline.
- **Additive API beyond the contract:** an optional keyword `url=` on `before_request`/`after_request` (needed to key holds by host); `before_request` returns the seconds waited; `Net.status()`, `Net.held_for()`, `Uplink.failures`, `Uplink.seconds_to_probe()`; `Net` works as a context manager; `parse_retry_after()`; `answer_budget(cap=None)` means 6.

## Store (`store.py`)

- **Additive columns beyond brief section 7:**
  - `pages`: `depth`, `seeded`, `useful` and `origin_replay_url`, which the snowball and honest replay links need.
  - `queue`: `when_ts`, `question` and `note`.
  - New tables: `links` (outlinks and blogroll, unique per page and kind) and `meta` (small JSON values such as the last worker run).
- **FTS5 uses the tokenizer `porter unicode61 remove_diacritics 2` with BM25 weights of 2.0 for title and 1.0 for text, and relevance = −bm25** (higher is better). Stemming suits the mostly English pages, accent folding helps every language, and a title match means more.
- **Every query word is quoted and the words are joined with OR** (`fts_query`), so user and model text can never raise an FTS5 syntax error.
- **Dates are stored normalised:** `capture_ts` as `YYYY-MM-DDTHH:MM:SSZ` and the dateline as `YYYY-MM-DD`. The effective date `coalesce(dateline, capture_ts)` then compares as text in SQL. When a window is given, undated pages are left out.
- **WARC files:**
  - Each record is its own gzip member, so any record can be read from its offset alone and pywb can index the day files directly (`wb-manager add <coll> <warc_root>/<source>/YYYY/MM/DD.warc.gz`).
  - A new day file starts with a `warcinfo` record, without a host name.
  - The day is the UTC day of writing, and `WARC-Date` is the time of the capture.
  - Records also carry `X-Pastsearch-Source` and `X-Pastsearch-Origin-Replay-URL`, and header values are cleaned to one line so a newline cannot forge a header.
  - Content-Encoding, Transfer-Encoding and Content-Length are dropped from the stored HTTP headers, because the stored payload is decoded.
- **Live pages are stored under `warc/live/` when `store_live` is on.** The store files a record under `page.source`, so live captures never mix with Wayback copies. M2's `fetch` honours `store_live`.
- **Every write runs in `BEGIN IMMEDIATE` with the WARC append inside the transaction.** The WARC file is fsynced before the commit and cut back if the database write fails. The SQLite write lock also serialises appends from the server and the worker.
- **Digests are stored as bare upper-case base32, and a `sha1:` prefix is accepted.** That is the form the Wayback CDX uses.
- **A page with no raw bytes and no digest is keyed by the SHA-1 of its text** (this is the contract). Two URLs with identical or empty text therefore collapse into one row. Lanes must pass `raw` or a digest and must not store empty text-only pages.
- **`raw` with no `capture_ts` means "captured now".** A WARC record needs a WARC-Date, and a live fetch is a capture of today.
- **With `pywb_url` set, `replay_url` is the pywb link only for pages that have a WARC record.** Only those can replay locally. Other pages keep the archive's own link.
- **`host_fetches_today` counts pages of that host stored today (UTC).** There is no fetch log yet. If failed fetches should count toward the per-host cap, M4 adds one.
- **`enqueue`:** "already known" means the exact URL is in the queue in any state. A higher score on a waiting row also takes the new reason, depth, `when_ts` and question, because those earned the score. An unreadable `when_ts` or an empty URL raises `ValueError`.
- **`meta` values are JSON, so types survive a round trip. A cached JSON `null` reads as a miss,** so cache an empty list instead.
- **`Store(cfg, clock=time.time)` takes an injectable clock** for the UTC day, `added_at` and cache ages. Tests then control midnight and TTLs.
- **`Store.locate(digest)`** returns `dict(id, warc_path, warc_offset)`. It was added during integration because `Page` carries the digest but no row id, and `fetch` (offline path) needs the text and the WARC record of a page found with `find_capture`.
- **Also added:** `read_warc_record_at(path, offset)`, `fts_query()`, `QUEUE_STATES`, `LINK_KINDS`, and `Store` as a context manager. `read_warc_record` refuses a relative path that leaves `warc_root`.
- **SQLite WAL is not reliable over NFS.** When the archive pool moves to an NFS mount, keep `pastsearch.db` (`data_root`) on a local disk. The WARC files can live on the pool.

## Extraction (`extract.py`)

- **Title:** trafilatura's title is used unless it is only a piece of the page's `<title>`, in which case the full `<title>` is used. On old blogs the single `<h1>` is the blog's name.
- **Text:** `include_links=True` is passed as the brief says, but the Markdown `[anchor](url)` is cut back to the anchor. Addresses live in `outlinks` and would only add noise to search and snippets.
- **Blog comments are appended after the main text.** Comments on old blogs are period opinion too.
- **A stdlib-parser fallback is used when trafilatura finds nothing, and failures of trafilatura or htmldate are never fatal.** Old pages are broken in every way.
- **`decode_html`:**
  - A BOM wins over the header and the `<meta>` tag, and ISO-8859-1, latin1 and ASCII decode as windows-1252, as in browsers. Pages labelled latin-1 were written in windows-1252.
  - UTF-7, mbcs/oem and bytes-to-bytes codecs are refused, and a `<meta>` naming UTF-16 means UTF-8. This is for safety and for the same result on every OS.
- **Outlinks:** `<area href>` and `<frame src>` count, links back to the page itself are dropped, and de-duplication uses `url_key`. Framed sites of the 1990s keep all their content in frames.
- **Blogroll:** classes on `<html>` and `<body>` are ignored, and layout flags such as `has-sidebar` don't count. These avoid calling a whole page a sidebar.
- **Dateline:** the upper bound is the end of the capture's UTC day, a capture time in the future is treated as now, and the date comes only from `htmldate.find_date(original_date=True)` on the parsed tree. A post can be crawled the day it went up, and htmldate would download a string that looks like a URL.
  - Known limits: when the capture predates the post, htmldate may take a month-only date from the URL path (`/2009/05/` gives 2009-05-01), and it can read a copyright line as a date.
- **`lang`** is the declared language, else a small English-word check (`en` or None). `py3langid` is not installed.
- **`looks_parked` needs a score of 3 from several signals, and a page over 500 words is never parked.** A false alarm hides a real page, while a miss only costs a fetch.
- **Callers that have HTTP headers call `decode_html(raw, content_type)` and pass the text to `extract`.** `extract` on bytes has no Content-Type to go on.

## App (`app.py`)

- **`App(cfg=None, transport=None, *, clock, sleep, wall_clock)`.** `cfg` None means `load_config()`. The clocks are injectable so integration tests never sleep.
- **`close()` closes the lanes newest first, then the `Net`, then the store. It runs every step even if one fails, raises the first error, and is safe to call twice.** No resource leaks on a partial failure.
- **If the `Net` cannot be built, the store is closed before the error propagates.** There are no half-built apps.
- **A warning is logged while the contact is a placeholder.** The Archive asks for an identifiable User-Agent before live traffic.

## Tests

- **Shared fixtures (`cfg`, `clock`, `store`, `make_net`) are in `tests/conftest.py`, and the plain classes (`FakeClock`, `FakeServer`, `fail_with`) are in `tests/helpers.py`.** pytest advises against importing `conftest.py` directly.
- **No test touches the network.** HTTP goes through `httpx.MockTransport`, the extraction tests refuse every socket, and clocks are fake, so nothing sleeps.

## Open items for later milestones

- **M2 `wayback_client`:**
  - Wrap each call to the `wayback` package in `net.before_request(kind, worker, url=...)` and `net.after_request(kind, ok, retry_after=...)`.
  - Turn the package's own retries off.
  - On `WaybackRetryError`, call `after_request(kind, ok=True, retry_after=err.retry_after or 60)` and raise `RateLimited`.
- **M2 `wayback_client`/`fetch`:**
  - A redirect followed by httpx is two HTTP requests but one budget spend. Fetch mementos with `follow_redirects=False` and re-issue each hop through `Net.get`, so that every request the brief's property test counts in the mock is spent.
  - Enforce `cfg.max_body_bytes` in `Net`, which reads whole bodies today.
- **M2 `fetch`:** pass `http_status`, `http_headers` (the list of pairs from httpx) and `capture_ts` for every remote capture. Use `Store.locate` to reach the text and WARC record of a stored capture.
- **Tools (M1–M3):** open `answer_budget(cfg.per_answer_cap)` at the top of every tool call, and use `submit_in_context` for thread fan-out so threads share the cap.
- **M4 frontier:**
  - Run the worker as a thread of the `serve` process, sharing `App.net`. That is how brief section 5's single process-wide bucket holds.
  - A stand-alone `pastsearch worker` must not run beside `serve` (for example, a lock file).
- **M3 README:**
  - pywb indexing of the day files.
  - The SQLite-over-NFS caution.
  - The Wayback site search has no public API, so it is skipped.
  - The `readme` entry in `pyproject.toml`.
- **The operator:** supply the User-Agent contact before any live run, and run `pytest` once on the 3.12 deployment host.
