# Decisions

Every default and deviation chosen so far, each with the reason in one line.
The build brief allows the team to pick a sensible default and write it down
here. Anything that cannot be undone, or that costs money or space, goes to the
operator first.

## Platform and packaging

- **Target Python 3.12, developed on 3.15.** The deployment host runs Ubuntu 24.04, which ships Python 3.12. `requires-python = ">=3.12"` and ruff's `target-version = "py312"` are set. `tests/test_project.py` runs ruff with `--target-version py312` over every file and fails on any `invalid-syntax` finding; that is the real guard. Its `ast.parse(feature_version=(3, 12))` check is best effort only, because on 3.15 it accepts some newer syntax (`lazy import`, unpacking in comprehensions). One `pytest` run on a 3.12 host is still owed, because only 3.15 is installed on the dev machine.
- **Newer-but-allowed syntax:** `net.submit_in_context` uses PEP 695 generics, which are valid on 3.12 and which ruff asks for (UP047). `extract` uses possessive regex quantifiers (3.11+). The tests use `datetime.UTC` (3.11+).
- **Sync library, no asyncio.** It is easier to reason about rate limits and locks in plain threads.
- **setuptools build; the version is read from `pastsearch.__version__`.** That gives one place to bump it. `__init__.py` has no imports so the build can read it.
- **`lxml` and `idna` are declared dependencies.** `extract.py` and `util.py` import them directly; before, they came only through trafilatura and httpx. A test checks that every third-party import is declared.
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
- **The Archive's limits are ceilings** (`MAX_CDX_PER_MINUTE=24`, `MAX_TOOL_FETCH_PER_SECOND=2`, `MAX_WORKER_FETCH_PER_SECOND=1`, `MAX_PER_ANSWER_CAP=6`, and the worker never faster than the tools). Slower values are allowed; faster ones raise `ValueError`, so a typo such as `240` cannot speed pastsearch up.
- **A trailing `/` is removed from `pywb_url` and `searxng_url`.** URLs are built by joining with `/`.
- **`dataclasses.replace` copies derived paths as they are.** Pass them as `None` to derive them again (this is documented in the module).

## Utilities (`util.py`)

- **`parse_date`:** a naive value means UTC. Wayback timestamps of 4 to 14 digits and whole numbers are read by their digits, never as Unix seconds. With `end=True` a partial date gives the last second of its period. A bad value gives None. Dates from old pages and from models are messy, and an exception would break an answer.
- **The year-2000 CDX timestamp repair** (a stray `00` before the month or day) is the same one the EDGI `wayback` package makes, so such captures still parse.
- **`in_window` is inclusive at both ends.** A date-only upper bound means the whole day. An upper bound at exactly midnight UTC is read as date-only. An unreadable bound matches nothing. A page is never claimed for a period on a date we could not read.
- **`url_key` ignores** scheme, `www.`, default ports, case, a trailing slash, the fragment, the order of query parameters and needless percent-escapes, and removes dot segments (`/a/../b` is `/b`, RFC 3986 5.2.4). The host is reversed as in the Wayback's own `urlkey`, so two spellings of one page meet and one site sorts together.
- **Non-ASCII hosts are encoded with IDNA 2008 and UTS #46 (the `idna` package),** as browsers and the Wayback do. The stdlib codec (IDNA 2003) maps `faß.de` to `fass.de`, which merges two different domains. The stdlib codec stays only as a fallback.
- **`unwrap_archive_url`** turns a replay link (`/web/<ts><flags>/<url>`, Arquivo.pt's `/wayback/` and `/noFrame/replay/`, pywb's `/<collection>/<ts>/<url>`) back into the address it replays. The replayed URL must carry its scheme, so an ordinary path is never taken for a replay.
- **`same_site`:** sibling subdomains are different sites, and shared hosting parents (`blogspot.com`, `livejournal.com`, `geocities.com`, ...) are never "the same site" as the blogs under them. One blog is one voice, and a dead blog that redirects to its platform has gone elsewhere.
- **`host_matches`:** a plain pattern covers the host and its subdomains. A pattern with a wildcard is a glob tried on the host and each parent domain. That is how a deny list is usually meant.

## Network (`net.py`)

- **Order before sending:** a Wayback request with no budget must say `worker=True` or `uncapped=True`; the Archive lock; the uplink (looked at, not taken); the rate-limit hold; the per-answer budget; the probe slot (taken only now); the token bucket wait; then the hold and the uplink again, because a 429 or an outage may have arrived while the request waited. A request refused after its spend gets the spend back. Nothing that would be refused costs budget, and a capped request takes no bucket slot.
- **Accounting is per request on the wire.** `Net.get` follows redirects itself, one hop at a time, and every hop goes through `before_request`. A short-timestamp replay that answers 302 therefore costs two spends and two bucket slots, as the brief's property test counts them.
- **The kind of a request comes from its target.** Anything sent to `archive.org` or a subdomain is `cdx` (paths `/cdx...` and `/wayback/available`) or `wayback_page`, whatever kind the caller named. A "live" GET on a replay link, or a dead site that redirects to its Wayback copy, is still capped, paced and held. A redirect that leaves the Archive is `other`.
- **Each `Net.get` has an overall deadline equal to its time-out** (all hops and bodies, bucket waits excluded), on top of httpx's per-read time-out, and refuses a body over `max_body_bytes` (`NetError` with `timed_out` or `too_large`). A trickle that keeps every read under 15 s still ends. An overlong exchange counts as an infrastructure failure (not for `live`); an oversized body does not, because the far end answered.
- **The httpx client ignores proxy variables (`trust_env=False`).** An inherited `ALL_PROXY` must not reroute the Archive traffic, and a SOCKS one made the client fail to build. A proxy, if ever needed, becomes an explicit setting.
- **One process at a time sends to the Archive (`ArchiveLock`).** `App` gives its `Net` an exclusive, non-blocking lock on `data_root/archive.lock` (`fcntl.flock` on Linux, `msvcrt.locking` on Windows), taken at the first Wayback request and released on close or process death. A second process raises `ArchiveBusy` instead of sending, so two processes never double the pace. Brief §5 asks for one process for all Wayback traffic; the buckets and holds live in one `Net`.
- **Token buckets space permits evenly with no burst.** Each caller reserves its slot under a lock and sleeps outside it. The Archive asks for a steady pace, and threads must not crowd one interval.
- **A worker page fetch waits on the 1/s worker bucket and then on the shared 2/s page bucket.** The worker never exceeds 1/s, and tools and worker together never exceed 2/s.
- **The offline detector ignores failures of kind `live`.** A dead blog is not an outage. While offline, `Offline` is raised at once, and one probe per `offline_probe_seconds` is let through (the first one that long after the flip). A `live` request never takes the probe slot, because its failure would neither confirm nor end the outage.
- **Consecutive failures flip the uplink only when they involve the Archive, two or more hosts, or a request whose host is unknown.** One dead third-party service (a stopped SearXNG, an Arquivo.pt outage) is not an uplink outage and must not stop the Wayback lane. This narrows the contract's "3 consecutive failures"; see the contract changes below.
- **Rate-limit holds apply only to the kinds `cdx` and `wayback_page`, and `web.archive.org` and `archive.org` share one hold.** They are one service. A 429 from Common Crawl or a live site goes back to the caller as a response.
- **A rate-limit hold lasts at least 10 s (`MIN_RETRY_AFTER`) and at most a day.** A missing, unreadable, zero or negative `Retry-After` (an HTTP date already past) means the default, 60 s. An HTTP date is measured against the response's own `Date` header, so local clock skew does not shorten it. A 429 always means a real pause, and a hostile header cannot stall the process for ever. `after_request(retry_after=...)` applies the same floor.
- **Nothing is ever retried.** That rule is in the brief, and the caller decides what to do next.
- **A Wayback request with no `answer_budget` open is a programming error (`RuntimeError`) unless it passes `worker=True` (the frontier worker, bounded by its daily budget) or `uncapped=True`.** A thread started without `submit_in_context` then fails loudly in the tests instead of silently escaping the cap. Uncapped requests are still counted in `wayback_requests` and still wait on the buckets.
- **A per-call time-out can shorten the configured 15 s but never lengthen it,** so no lane can hang an answer.
- **A User-Agent passed by a caller is dropped.** pastsearch always identifies itself the same way.
- **A malformed or non-http(s) URL raises `NetError` before any accounting.** A bad link says nothing about the uplink, so it spends no budget and does not count toward going offline.
- **Additive API beyond the contract:** an optional keyword `url=` on `before_request`/`after_request` (needed to key holds by host and to derive the kind); `uncapped=` on `get` and `before_request`; `before_request` returns the seconds waited; `Net(..., archive_lock=)`, `Net.archive_lock`, `ArchiveLock`, `ArchiveBusy`; `archive_kind()`; `AnswerBudget.refund()`; `NetError.too_large`; `Uplink.generation`, `state()`, `probe_due()`, `take_probe()`, `went_offline_since()`, `record_failure(host=None)`; `Net.status()`, `Net.held_for()`, `Uplink.failures`, `Uplink.seconds_to_probe()`; `Net` works as a context manager; `parse_retry_after(..., now=)`, `MIN_RETRY_AFTER`; `answer_budget(cap=None)` means 6.

## Store (`store.py`)

- **Additive columns beyond brief section 7:**
  - `pages`: `depth`, `seeded`, `useful` and `origin_replay_url`, which the snowball and honest replay links need.
  - `queue`: `when_ts`, `question` and `note`.
  - New tables: `links` (outlinks and blogroll, unique per page and kind), `meta` (small JSON values such as the last worker run), `captures` (other sightings of a stored payload) and `host_fetches` (fetch attempts per host and UTC day). Schema version 2.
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
  - The cut-back runs before `ROLLBACK`, while the write lock is still held; after it another process could append behind us and lose its record.
  - Nothing is undone once `COMMIT` has returned, even if an exception (a Ctrl-C) arrives right after it.
  - The committed length of each day file is kept in `meta` (`warc_end:<path>`) in the same transaction, and every append first cuts the file back to it. A record torn by a kill or a power cut, or written but never committed, therefore never sits between two good records, where it would stop pywb's sequential indexer. A day file with no recorded length (an older store) is read once with warcio to find its last whole record.
- **Digests are stored as bare upper-case base32, and a `sha1:` prefix is accepted.** That is the form the Wayback CDX uses.
- **A text-only page with no digest is stored with none (NULL; SQLite's UNIQUE allows many).** It is the same page only when its `url_key` and text are. Before, its digest was the SHA-1 of its text, so two URLs with identical or empty text collapsed into one row. Contract change, below.
- **A known payload records its sighting.** When the digest is already stored, `add_page` writes no WARC record, page row or links, but notes the new URL or capture time in `captures`. `find_capture` matches sightings too (a mirror URL, an earlier capture), and the search window uses the earliest known capture when there is no dateline; the Page then reports that capture. Without this, adding a 2012 capture before the identical 2005 one lost the 2005 date for good. Contract change, below.
- **A text-only row is completed when its body arrives.** If a stored row with the same digest has no WARC record (a search snippet stored with the archive's digest) and `raw` is given, the row gets the body, its WARC record, the text, capture time and source, and `created` is True. `has_digest` counts only rows whose body is stored, so the fetch rule ("never fetch a digest the store already has") never skips a body we lack.
- **`raw` with no `capture_ts` means "captured now" only for sources that are not archives** (`live`, `local`, ...). For `wayback`, `commoncrawl` and `arquivo` (`ARCHIVE_SOURCES`) a missing or unreadable capture time raises `ValueError`, because the archive's capture date is the evidence and "now" would be a false one.
- **A dateline later than the end of the capture's day is dropped** (and `date_basis` worked out again), the same rule `extract` applies. A page cannot have been written after it was crawled.
- **With `pywb_url` set, `replay_url` is the pywb link only for pages that have a WARC record.** Only those can replay locally. Other pages keep the archive's own link.
- **`host_fetches_today` reads a per-host, per-UTC-day counter that `record_fetch(host)` adds to.** The fetch path calls `record_fetch` for every attempt, live or archived, stored, duplicate or failed, so a host that answers every URL with the same parked page still reaches `per_host_daily_cap`. Before, it counted pages stored, and a duplicate body is never stored. Contract change, below.
- **`enqueue`:** "already known" means the exact URL is in the queue in any state. A higher score on a waiting row also takes the new reason, depth, `when_ts` and question, because those earned the score. An unreadable `when_ts` or an empty URL raises `ValueError`.
- **`meta` values are JSON, so types survive a round trip. A cached JSON `null` reads as a miss,** so cache an empty list instead.
- **`Store(cfg, clock=time.time)` takes an injectable clock** for the UTC day, `added_at` and cache ages. Tests then control midnight and TTLs.
- **`Store.locate(digest)`** returns `dict(id, warc_path, warc_offset)`. It was added during integration because `Page` carries the digest but no row id, and `fetch` (offline path) needs the text and the WARC record of a page found with `find_capture`.
- **Also added:** `read_warc_record_at(path, offset)`, `fts_query()`, `QUEUE_STATES`, `LINK_KINDS`, `ARCHIVE_SOURCES`, `record_fetch()`, and `Store` as a context manager.
- **`read_warc_record` checks a relative path as written, without resolving links:** an absolute path, `..` or a drive (`:`) is refused. A source folder that is a symlink (or a Windows junction) to another disk keeps working; resolving it made every record under it unreadable. `stats()` follows symlinked folders too (each real folder once).
- **A cache row stamped more than 60 s in the future counts as expired.** After the clock steps back, old rows must not stay fresh for the TTL plus the step.
- **SQLite WAL is not reliable over NFS.** When the archive pool moves to an NFS mount, keep `pastsearch.db` (`data_root`) on a local disk. The WARC files can live on the pool.

## Extraction (`extract.py`)

- **Title:** trafilatura's title is used unless it is only a piece of the page's `<title>`, in which case the full `<title>` is used. On old blogs the single `<h1>` is the blog's name.
- **Text:** `include_links=True` is passed as the brief says, but the Markdown `[anchor](url)` is cut back to the anchor. Addresses live in `outlinks` and would only add noise to search and snippets.
- **Blog comments are left out of the stored text** (`include_comments=False`). A comment can be written years after the post, and the whole text is dated by the post's dateline, so a 2014 comment would be searchable as 2009 opinion. If comments are wanted later, they need their own rows, dated by the capture or by the comment's own date.
- **A stdlib-parser fallback is used when trafilatura finds nothing, and failures of trafilatura or htmldate are never fatal.** Old pages are broken in every way.
- **`decode_html`:**
  - A BOM wins over the header and the `<meta>` tag, and ISO-8859-1, latin1 and ASCII decode as windows-1252, as in browsers. Pages labelled latin-1 were written in windows-1252.
  - UTF-7, mbcs/oem and bytes-to-bytes codecs are refused, and a `<meta>` naming UTF-16 means UTF-8. This is for safety and for the same result on every OS.
- **Outlinks:** `<area href>` and `<frame src>` count, links back to the page itself are dropped, and de-duplication uses `url_key`. Framed sites of the 1990s keep all their content in frames.
- **Archive replay links are unwrapped to the address they replay** (absolute or relative), and links that still point at `archive.org` or `arquivo.pt` are dropped. A rewritten replay (Arquivo, pywb, a Wayback fetch without `id_`) otherwise gave garbage outlinks, and a frontier "live" fetch of a web.archive.org link would have skipped the Wayback manners. A page whose own URL is a replay link is read as the page it replays.
- **Blogroll:** classes on `<html>` and `<body>` are ignored, and layout flags such as `has-sidebar` don't count. These avoid calling a whole page a sidebar.
  - A matching element that contains the main content (an `<article>` or `<main>`, or an id or class such as `post`, `entry-content`, `hentry`, `content`, `post-412`) is a layout wrapper (`content-sidebar-wrap`, `layout-with-sidebar`), not a link list. Otherwise every off-site link in the post became a blogroll "friend".
- **Dateline:** the upper bound is the end of the capture's UTC day, a capture time in the future is treated as now, and the date comes only from `htmldate.find_date(original_date=True, extensive_search=False)` on the parsed tree. A post can be crawled the day it went up, and htmldate would download a string that looks like a URL.
  - `extensive_search=False` deviates from the brief's literal call, whose htmldate default is True. With it on, a page with no structured date got the earliest date or bare year in its body text ("Back in 1998 I had a Nokia" gave 1998-01-01, a copyright line gave its year), stored as a dateline.
  - Known limit: when the capture predates the post, htmldate may still take a month-only date from the URL path (`/2009/05/` gives 2009-05-01).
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
- **M2 `wayback_client`:** wrapped calls through the EDGI package follow their own redirects; pass each hop's URL to `before_request`/`after_request`, or fetch mementos with `Net.get`, which accounts for every hop itself.
- **M2 `fetch`:** pass `http_status`, `http_headers` (the list of pairs from httpx) and `capture_ts` for every remote capture. Use `Store.locate` to reach the text and WARC record of a stored capture. Call `Store.record_fetch(url)` for every fetch attempt, whatever its outcome. Handle `NetError.too_large` (skip the page, or note it).
- **Tools (M1–M3):** open `answer_budget(cfg.per_answer_cap)` at the top of every tool call, and use `submit_in_context` for thread fan-out so threads share the cap (a Wayback request outside a budget now raises `RuntimeError`).
- **M1/M3 CLI:** a CLI tool command (`search-past`, `fetch`, `history`, `host-as-of`) must call the running server's HTTP API when it is up. When the server holds the Archive lock, a CLI `App` gets `ArchiveBusy` on its first Wayback request; it should then go through the server, or answer from the local store and say so in the coverage line.
- **M5 lanes:** a per-service "down" state (keyed by host, like the holds), so a dead SearXNG or Arquivo.pt skips only its own lane instead of costing a time-out on every call. The uplink already ignores a single dead service.
- **M4 frontier:**
  - Run the worker as a thread of the `serve` process, sharing `App.net`. That is how brief section 5's single process-wide bucket holds.
  - A stand-alone `pastsearch worker` beside `serve` gets `ArchiveBusy` from the Archive lock; it should exit with a clear message, or wait and retry later (never in a tight loop).
  - Pass `worker=True` on every Wayback request of the worker, CDX included, and `record_fetch` on every fetch.
- **M3 README:**
  - pywb indexing of the day files.
  - The SQLite-over-NFS caution.
  - The Wayback site search has no public API, so it is skipped.
  - The `readme` entry in `pyproject.toml`.
- **The operator:** supply the User-Agent contact before any live run, and run `pytest` once on the 3.12 deployment host.

## Contract changes from the M0 review

The team contract allows the smallest change a fix needs; these are they.

- **`Net.get` / `before_request`:** the kind of a request to `archive.org` comes from its host and path, not from the caller; redirects are accounted hop by hop; a Wayback request with no open budget needs `worker=True` or the new `uncapped=True`, else `RuntimeError`.
- **`Uplink`:** consecutive failures flip it only when they involve the Archive, at least two hosts, or an unknown host; `live` requests never take the probe slot.
- **Retry-After:** holds last at least 10 s; zero, negative or past values mean 60 s.
- **`Store.add_page`:** a text-only page with no digest gets none (not the SHA-1 of its text); a known payload records its new URL or capture time in `captures` (no WARC record, page row or links); a text-only row with the same digest is completed with the body; archive sources need a capture time; a dateline after the capture is dropped.
- **`Store.has_digest`:** true only when the body (a WARC record) is stored.
- **`Store.host_fetches_today`:** reads the fetch counter that `record_fetch` adds to, not the pages stored.
- **`Config`:** the Archive's rates and the per-answer cap are ceilings.
