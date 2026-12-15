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
- **`app.py` is added as the container:** one `Config`, one `Store` and one `Net` per process, and since M1a one `ExclusionLedger` and one licence manifest. The buckets and holds live on the `Net`, so tools and the worker share the Archive's pace only when they share it; every lane checks the same ledger and the same manifest.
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

- **`App(cfg=None, transport=None, *, clock, sleep, wall_clock)`.** `cfg` None means `load_config()`. The clocks are injectable so integration tests never sleep. `wall_clock` stamps both the store and the ledger, so their times agree.
- **`close()` closes the lanes newest first, then the `Net`, then the exclusion ledger, then the store. It runs every step even if one fails, raises the first error, and is safe to call twice.** No resource leaks on a partial failure.
- **If any part cannot be built, whatever was already opened is closed (newest first) before the error propagates.** There are no half-built apps.
- **A warning is logged while the contact is a placeholder.** The Archive asks for an identifiable User-Agent before live traffic.
- **`App.sources` is read and validated before anything is opened, and frozen (`MappingProxyType` of read-only entries).** A bad or missing manifest then opens nothing, and no lane can change another lane's licence answers. `cfg.sources_path` None means the packaged `pastsearch/data/sources.json`, read through `importlib.resources`.
- **`App.exclusions` is an `ExclusionLedger` at `cfg.ledger_path`, with the feed key from `PASTSEARCH_LEDGER_KEY` when set (`ledger.hmac_key_from_env`).** The key lives only in the environment, as the config contract requires. A key shorter than 16 bytes stops the start with a `ValueError` that does not echo it. The ledger file is created on first use, so a command that never touches exclusions never creates it.
- **`App` keeps the exclusion ledger's entry count in the store (`meta` key `ledger_entries`, `App.LEDGER_FLOOR_KEY`) and opens the ledger with it as `min_entries`.** SQLite takes a missing or zero-byte `ledger.db` for a new database, so a lost file would have lifted every exclusion without a word; now every ledger call raises `RuntimeError` until the file is restored. The count only grows (entries are never deleted), via `Store.meta_max`.
- **`App` builds no `KeyStore`.** Tokens and per-caller limits belong to the HTTP server, the only part that sees callers; building it later keeps a CLI run from opening `keys.db`.

## M1a: three project decisions

- **Questions are no longer written into WARC files.** Patron privacy (DESIGN section 2, invariant 9): a WARC file is kept for ever, copied, indexed by pywb and may be shared, so a question in its headers would outlive any retention promise. The question now goes to the `asks` table, kept `asks_retention_days` days (default 30; 0 records nothing) and purged when the store opens and at least hourly while it stays open (since the M1a review); page and sighting rows only point at it. This reverses section 7 of the original brief, which stored the question with each capture.
- **By default one install sends at most 1,000 requests a day to the Archive (`daily_wayback_requests=1000`), and the frontier worker is off (`worker_enabled=False`).** pastsearch is a public tool, so its defaults are multiplied by every install that runs them, and the Archive has not confirmed any rate (DESIGN invariant 7). The operator can raise both in their own configuration, up to the ceilings (`MAX_DAILY_WAYBACK_REQUESTS=50000`, the per-second and per-minute ceilings of M0).
- **Local mode from another machine needs the operator's token, and nothing proxied is ever local.** A reverse proxy or a tunnel in front of 127.0.0.1 would otherwise turn a public deployment into "local", with full text and stored playback for everyone. So `mode.request_mode` grants "local" only to a request with no forwarding header that comes from a loopback address or presents the operator's token, and `mode.check_startup` refuses a non-loopback bind without a token. A loopback bind needs no token for the operator's own machine (the M1a assignment; DESIGN invariant 6 asked for a token even there). Since the M1a review an unauthenticated loopback request is local only when its `Host` (and `Origin`, if any) also name this machine, which shuts out DNS rebinding and cross-site requests from the operator's browser. A plain TCP tunnel (`ssh -R`, socat, a stream proxy) adds no header and stays undetectable: such a deployment must run shared or set a token (review finding privacy-licence-05, declined as a code change because this decision is the assignment's).

## M1a: the shared vocabulary

- **The vocabulary is fixed in code and tested:** modes (`config.MODES`, which `mode.py` and `voice.py` import), period labels (`dating.PERIOD_ORDER`, which `models.PERIOD_LABELS` is), lane statuses (`coverage.LANE_STATUSES`) and error kinds (`envelope.ERROR_KINDS`). One definition each, so modules cannot drift apart.
- **DESIGN invariant 8's lane statuses `out_of_range` and `policy_excluded` are not added.** A lane whose data does not reach the window reports `not_enabled` with a reason saying so, and a lane refused by licence reports `not_enabled` with the reason `licence` (as DESIGN section 2, invariant 5 itself writes it). The fixed list stays the one every engineer built against.
- **The absence sentence is "No evidence was found in the sources searched. That is not evidence that none existed."** (`coverage.ABSENCE_SENTENCE`), not invariant 8's shorter wording. It says plainly that absence of evidence is not evidence of absence.
- **The envelope keys are `api` and `version`** (DESIGN section 4 wrote `api_version`). The assignment's names won; `api` is the API version (`"v1"`) and `version` is the package version.
- **The coverage record is `coverage.Coverage` and the exclusion ledger is `ledger.ExclusionLedger`.** The code spec called the coverage class `Ledger`; two different "ledgers" would be confused.

## Configuration additions (`config.py`, M1a)

- **New fields:** `mode`, `bind_host`, `bind_port`, `require_token`, `daily_wayback_requests`, `worker_enabled`, `asks_retention_days`, `external_warc_roots`, `ledger_path`, `keys_db_path`, `sources_path`, `plans`, the quote limits (`quote_max_words=25`, `quote_max_fraction=0.10`, `quotes_per_result=1`, `quotes_per_voice=3`), `recheck_days=30`, the lane paces (`arquivo_per_second`, `hn_per_second`, `commoncrawl_per_second`, all 1.0) and `enable_delicious`. Plain values, so each module can be tested without a `Config`.
- **`ledger_path` and `keys_db_path` derive from `data_root`** (`ledger.db`, `keys.db`), like the other derived paths. One folder holds every database of an install.
- **`daily_wayback_requests` has a ceiling of 50,000 and the other archives' paces one of 5 per second.** Like the Archive's own limits, a typo can slow pastsearch down but never speed it up.
- **`plans` is read from YAML only and replaces the default mapping as a whole;** `PASTSEARCH_PLANS` is refused. A nested mapping cannot be written in one variable, and merging would hide which limits are in force. Every plan has exactly `per_minute` and `per_day` (whole numbers, 0 = unlimited), and `anonymous` and `operator` must exist.
- **`bind_is_loopback` is strict:** 127.0.0.0/8, `::1` and `localhost` only. `0.0.0.0`, `::`, IPv4-mapped addresses and `*.localhost` are not loopback, so a doubtful value never unlocks local mode. Config only checks that `mode` is `shared` or `local`; granting local mode is `mode.py`'s job.
- **`mode` is trimmed and lower-cased before it is checked.** `LOCAL` is an obvious intent; the stored value is always exactly `shared` or `local`.
- **A YAML syntax error is reported as the file, line and column only, never PyYAML's text, and not chained (M1a review).** PyYAML quotes the offending line, which may hold a secret pasted there by mistake.
- **`PASTSEARCH_TOKEN` and `PASTSEARCH_LEDGER_KEY` are environment-only secrets:** no `Config` field, refused in YAML (the error names the key, never the value), never in a repr or error. A secret in a config file ends up in backups and screenshots.
- **`external_warc_roots` is split on `os.pathsep` in the environment** (`:` on Linux, `;` on Windows). A comma can be part of a folder name; the path separator is how `PATH` already works.
- **New types are checked strictly** (integers must be `int`, not `bool` or `float`; rates must be finite numbers). A typo fails at start.
- **`Config.sources_file`** names the manifest in use (the packaged one when `sources_path` is None), so `pastsearch config` can show it.

## Dating (`dating.py`)

- **The design's 3x4 period table is stored verbatim, and `period_label` takes the weakest cell a straddling date could fall in.** A dateline or capture known only to the month or year, or a day cut by a mid-day bound, must never be claimed for the stronger label.
- **Only readings where the page was written no later than it was copied count.** That is the rule that makes the design's U cells unreachable, and it is applied to every straddling case.
- **A missing capture gives U, whatever the dateline.** P3 would claim that a later copy is held when none is.
- **Window bounds follow `util.in_window` and the store exactly** (blank bound open, an upper bound is the end of the period it names, midnight means the whole day, whole seconds). One window rule everywhere.
- **A window bound that is unreadable, or a window that ends before it starts, raises `ValueError`; bad page dates never raise and give U.** The window is the caller's request, the page dates are messy evidence.
- **`INTERVAL_BASES` includes `post`,** so a `Hit`'s evidence basis (`bookmark`, `listing`, `citation`, `post`) carries into `Interval.basis` unchanged.
- **`interval_for` reads `evidence_date` with `evidence_basis` (as `models.Hit` names them), `first_bookmarked`, `url_date`, and a Hit's `capture_ts` and dateline through `hit.page`.** An evidence date without a basis is ignored and an unknown basis raises. A dateline later than the capture's day is ignored, as the store and `extract` drop it.
- **`label_text` adds one warning per weak signal** (a bookmark shows only that the page existed then, not what it said). The code spec asks that "bookmark 2006 + capture 2014" stays L or P3 with a warning.

## Coverage (`coverage.py`)

- **`Coverage(clock=time.monotonic)` records lanes, calls, notes, the window, remote requests and the ledger's version and freshness; `to_dict` has a fixed key order and lanes sorted by name.** Coverage is written by code from what actually ran (invariant 8), and a fixed order makes it diffable.
- **`timed(lane)` swallows every `PastsearchError` and records the matching skip; any other exception marks the lane `error` with reason "internal error" and is raised again; `BaseException`s pass untouched.** An upstream failure is a coverage fact; a bug or bad input must stay loud.
- **Several marks on one lane add hits and milliseconds, and a skip is never hidden by a later `searched`.** A partly searched lane must not look complete. A lane registered but never marked comes out as `error` with "no outcome was recorded".
- **Statements of non-existence ("did not exist", "no longer exists", "non-existent", ...) are refused at write time with `ValueError`, and `render_coverage` refuses a hand-made record holding one.** Not found is never not existed (invariant 8).
- **`Coverage.exclusions` takes `ExclusionLedger.freshness()` as it is (M1a review): a freshness key starting with `by_` may hold one level of counts (short lower-case keys to whole numbers), which `render_coverage` writes as `by_reason (personal_withdrawn 1, ...)`, non-zero counts only.** Before, the call invariants 4 and 8 require raised `ValueError` on every request.
- **`thin_evidence(n, threshold=2)` is a method that sets or clears the `evidence_thin` note, and `to_dict` carries a boolean `evidence_thin`.** The latest call wins, so a recount cannot leave a stale note.
- **`render_coverage` writes one sentence per line in a fixed order and falls back to English for other languages;** newlines in text are collapsed so a reason cannot add a line.

## Envelope (`envelope.py`)

- **One shape for success and failure: `ok, data, error, coverage, warnings, request, api, version`, in that order.** A caller (a person, a program or a model) parses one structure.
- **Only `ValueError` text (one line, at most 500 characters) and the text of classes that declare `error_kind` are shown; every other exception gets a fixed message.** Exception text can hold URLs, paths, query text or secrets.
- **`UnicodeError` and `json.JSONDecodeError` map to `internal`, not `bad_request`.** They come from reading upstream data, not from the caller's arguments.
- **A `NetError` that did not time out maps to `internal` with a fixed message.** Its text holds the URL.
- **An exception class may declare `error_kind` (and `retry_after_s`) to map to a shared kind,** so other modules' errors reach the right kind without `envelope.py` importing them. `store.StoredRecordUnreadable` (no record at a stored offset, or a stored external root no longer configured) declares `internal`: it is a `ValueError`, but it describes the store's own data, and its message names no file or folder (the path rides on its `path` attribute for the operator's logs). Before the M1a review those were plain `ValueError`s and reached a remote caller as `bad_request` with an absolute path. `store.ExternalRootMissing` deliberately declares none, because its message names a folder of the operator's. A plain `ValueError` from deeper in the stack still shows its text as `bad_request`; modules must not put paths in ValueError text that a route can reach.
- **`retry_after_s` is whole seconds, rounded up, and the HTTP status table is fixed** (`excluded` is 451, `upstream_rate_limited` and the budget kinds 429, `offline` and `archive_busy` 503). A caller can wait without reading the message.

## Join keys (`surt.py`)

- **`urlkey_guess` is a clean-room canonicaliser written from documented behaviour; the AGPL `surt` package is never imported.** The project is Apache-2.0.
- **Every rule the Archive may not share is one named constant, read at call time** (`LOWERCASE_PATH_AND_QUERY`, `STRIP_SESSION_IDS`, `DEFAULT_PORTS`, ...). None was checked against the live service, so each must be easy to change.
- **Paths and queries are lower-cased (`LOWERCASE_PATH_AND_QUERY = True`) and escapes come out lower-case.** The Archive's documented canonicaliser options lower-case both, and a guess that kept case would miss every mixed-case URL. `ledger.py` lower-cases prefixes and keys to match; if this constant is ever turned off, those `.lower()` calls must go too.
- **`urlkey_from_cdx` copies a CDX row's key byte for byte and refuses an unsplit line or the JSON header row.** A resolved key must never be recomputed or "fixed".
- **`join_keys(url, cdx_row=None)` gives `{url, urlkey_guess, urlkey, resolved, canonicaliser}`; the URL always travels with the guess** (join contract level 1), so the Archive can recompute the key with its own canonicaliser.
- **`surt_prefix_matches` matches only at boundaries: `com,example)/foo` and `com,example)/foo/` cover the key and anything after `/` or `?`, never `/foobar`; `com,example,` covers every subdomain; `com,example)` exactly that host and port.** An exclusion must never reach a sibling that shares its letters.
- **`util.url_key` stays the store's identity and is never used for export keys.** The two differ (www2, ports per scheme, escapes, session ids), and DESIGN section 3.1 forbids the "SURT-ish" key in exports.
- **`tests/fixtures/surt_pairs.txt` holds 77 pairs in 20 rule groups, derived from documented behaviour and labelled so.** Recorded keys from the live service would need a request we never make.

## Voices (`voice.py`)

- **The platform rules are one data table (`PLATFORM_RULES`); the first row whose host pattern matches decides.** New platforms are a row, not code.
- **Members of one-person hosting platforms (GeoCities, FortuneCity, Angelfire, Tripod and `members.*` hosts, `~user` folders, LiveJournal-family journals, blogspot, wordpress.com, tumblr, typepad) are `personal`; everything unsure is `unknown`.** `visibility` hides withdrawn voices only when they are personal, so calling these `unknown` would show a person's withdrawn blog in shared mode.
- **`organisation` and `media` come only from a card (an explicit `voice_kind` or a DMOZ-style directory path), never from a top-level domain.** A `.edu` or `.gov` host is a weak signal, and guessing it would need non-reserved test hosts.
- **Every spelling of one LiveJournal or blogspot address gives one key** (`NAME.livejournal.com`, `NAME.blogspot.com`). Three results per voice must count the person once.
- **`visibility`: a withdrawn personal voice is hidden in shared mode always, and in local mode unless `show_withdrawn_pointers` is True (then `pointer_only`); `closed=True` is never a withdrawal.** A host that shut down did not take anything back.
  - **Since the M1a review an explicit withdrawal wins over a closed host.** A record says how its withdrawal is known in `withdrawal_source`: `explicit` (the default when missing, so a doubt hides) or `inferred` (only from the page being gone). Only an inferred withdrawal gives way to `closed=True`, because every page of a closed host is gone. Before, `closed=True` showed a GeoCities author's explicit withdrawal in shared mode. Whoever infers a withdrawal from absence must set `withdrawal_source="inferred"`.
- **`show_withdrawn_pointers` is not a `Config` field yet.** No route calls `visibility` in M1a; the safe default (hidden) holds until the reading pane needs the switch, and then the field is added with its tests.

## Exclusion ledger (`ledger.py`)

- **Its own SQLite file (`ledger.db`, WAL, schema 2 in `PRAGMA user_version`) with two insert-only tables, `entries` and `lifts`; triggers refuse UPDATE and DELETE, and `synchronous=FULL`.** Every decision stays readable, and writes are rare while losing an exclusion is costly. Schema 2 (M1a review) adds `entries.exact`; a schema-1 file is upgraded in place and its entries keep their prefix reach (exact 0).
- **The defaults are `surt.urlkey_guess` and `surt.surt_prefix_matches`, imported at first use.** The integration test runs the ledger with them end to end, including `purge` against a real `Store`.
- **Prefixes and keys are compared in lower case; a prefix the matcher cannot read is refused when it is added.** A stored prefix can then never make `is_excluded` raise later.
- **A SURT prefix is stored in the canonical form of the keys (M1a review).** Every key the ledger tests comes from `urlkey_guess`, which drops `www`/`wwwN` labels and default ports, sorts the query, collapses `//` and lower-cases; a prefix copied from Heritrix (`com,example,www)/private`) was stored, counted and exported, yet never matched. Now the host is read back into a URL, keyed, and the key stored, keeping two spellings the matcher reads alike as the operator wrote them (a bare `host)`, and a trailing `/` on a path). A domain prefix ending in a `www` label and a host written with dots (`example.com)/`, except an IPv4 address) are refused with `ValueError`.
- **An `observed_vanished` entry is exact: it covers the URL's own key, not what lies under it (M1a review).** One capture missing from a CDX answer says nothing about the rest of the folder or host; before, an empty answer for a home page excluded the whole host for all time. An `observed_403` entry still covers what lies under the URL, as an operator's prefix does. The partner feed writes an exact entry like any other, so a partner reads it wider, never narrower.
- **An unknown or unreadable capture time matches every range; one known only to the year or month (`"2009"`, `"2009-07"`) is covered when any part of that period is (M1a review).** A bad date must never let a row through, and a partial one is the same doubt (`dating` takes the weakest reading for the same reason).
- **`filter` drops rows with no usable URL (fail closed); the matcher `purge` hands the store says False for them.** Serving needs proof a row is outside every exclusion; deleting needs a positive match.
- **A replay link is checked as itself and as the page it replays.** An exclusion must hold whichever form a lane returns. Since the M1a review a link on an archive host whose replayed URL has no scheme (`https://web.archive.org/web/2009/example.com/a`, which the Wayback Machine accepts) is read as `http://` plus the rest; `util.unwrap_archive_url` still requires the scheme everywhere else.
- **A missing, emptied or older `ledger.db` fails closed when its owner knows the count (M1a review).** `ExclusionLedger(min_entries=, on_count=)`: the file must hold at least `min_entries` entries when it is opened, else every call raises `RuntimeError`; `on_count` receives the entry count after the open and after every write, outside the ledger's lock (the store calls the ledger under its own lock during `purge`), and its failures are logged, never raised. `App` keeps the count in the store.
- **`observe_cdx(url, status, rows, *, held=())`: a 403 adds `observed_403`; a 2xx with no rows adds `observed_vanished` only when `held` lists captures the store held in the queried range; repeats return the open entry's id.** The ledger cannot know on its own what was seen before, and a capture missing from a non-empty answer may only be outside the query's window or limit.
- **Entries are bucketed by their first two SURT host labels, and the cache reloads only when `PRAGMA data_version` or the ledger's own write says so.** `is_excluded` runs for every row of every lane.
- **The partner feed holds only `{prefix_hmac, from_ts, to_ts}` per active entry, sorted; the key comes from `PASTSEARCH_LEDGER_KEY`, must be at least 16 bytes, and lives only in a closure.** Whoever holds the key can test membership; without it nobody can tell which prefixes are listed, and the key never reaches a file, repr or error. The feed does not hide (corrected in the M1a review, which found the old wording "reveals nothing" too strong): the number of lines, each line's time range in clear, and which lines share one prefix (the same digest). The format is unchanged; if ranges ever become sensitive they need their own encryption under a per-prefix key.
- **`version()` is a 16-hex-digit hash of the counts, latest ids and newest time; `freshness()` counts active entries by reason and by origin class only.** Every instance on one file agrees, and neither leaks a prefix or an origin's free text.
- **`needs_recheck` (shared mode only) reads `checked_at`, then `added_at`, then `stored_at`; no readable time, or one more than 60 s in the future, needs a re-check; exactly `recheck_days` old does not.** Same clock-skew tolerance as the store's cache.
- **The ledger never claims to mirror the Archive's exclusions.** The Archive publishes no exclusion feed; the ledger holds only what the operator was told and what pastsearch observed.

## Licences (`licences.py`, `pastsearch/data/sources.json`)

- **The manifest is a top-level object `{schema_version: 1, about, sources: {id: entry}}`; unknown fields at either level, and `redistributable: "yes"` with licence `unknown`, raise `ValueError` naming the field.** The manifest is written by a person; a typo must not pass.
- **Every doubt refuses: an unknown source, licence or row source is not redistributable and not served in shared mode; only `serve_local` lets everything through.** Only the operator sees local answers.
- **`gate` drops a merged row if any lane in its `lanes` is not allowed.** A merged row may carry fields from every lane (`n_users` comes from Delicious).
- **Since the M1a review `gate` also reads a row's `lane` (a `models.Hit` and `Hit.to_dict()` name their lane there), reads a Hit object through its `page`, and counts a row holding `n_users` or `evidence_basis: "bookmark"` as a Delicious row.** Before, a Delicious, HN or SearXNG hit on a Wayback page passed the shared and export gates with its bookmark data, and every Hit object was dropped (a Hit has no `source`). A Hit's `lane` must therefore be a source id in the manifest (`local` for the store's own full-text lane), or the hit is refused in shared mode and export.
- **`lane_allowed(lane, mode)` takes a source id; a lane not in the manifest (`fts`, `cards`, ...) is refused in shared mode with reason `licence`.** Later lanes are named by their source id, or gate their rows with `gate(rows, "serve_shared")`.
- **SearXNG is `serve_shared: false`.** Its results come from third-party engines whose terms nobody has checked.
- **Wayback is licence `custom`, `redistributable: "unknown"`, so `gate(rows, "export")` drops Wayback rows** until somebody reads the Archive's terms and updates the manifest.
- **Delicious is not redistributable and not served in shared mode; HN is held back; DMOZ is CC-BY-3.0; Wikipedia CC-BY-SA-4.0 for link facts; Common Crawl text is never redistributed.** These are the facts in research/BRIEF_CORRECTIONS.md and DESIGN invariant 5.
- **`terms_checked_on` is null everywhere.** Nobody has read each source's terms yet; the field records when a person does.
- **`scrub_identifiers` drops per-person keys (`user_id`, `author`, `email`, `ip`, ...) at any depth, ignoring case and punctuation.** Ingest keeps what a page said, not who a bookmarker was. The M1a review added plural and other common spellings (`users`, `user_ids`, `authors`, `owner`, `creator`, `dc:creator`, `first_name`, `last_name`, `surname`, ...) and drops list items that name a person by value (`author_<name>`, as in every Algolia HN `_tags`). A bare `name` key is kept: it names sites and tags as often as people. A per-source allow-list of the fields ingest keeps would be stronger; that is for the lanes that ingest (M5).
- **The packaged manifest is shipped as package data and read through `importlib.resources`.** It then loads from an installed wheel, not only from the source tree.

## Modes (`mode.py`)

- **`mode.py` works on plain values and imports no web framework.** The routes, the MCP tool list, the reading pane and the worker can all use it.
- **Besides `Forwarded`, `X-Forwarded-For`, `X-Forwarded-Host` and `X-Real-IP`, any `X-Forwarded-*`, `Via`, `X-Original-Forwarded-For`, `X-Client-IP`, `X-Cluster-Client-IP`, `True-Client-IP`, `CF-Connecting-IP` and `Fastly-Client-IP` header forces shared, even when empty.** Headers can only take local mode away, never grant it.
- **An IPv4-mapped loopback peer (`::ffff:127.0.0.1`) counts as loopback; names such as `localhost` or Starlette's `testclient` do not.** A dual-stack socket reports the former; a name is not an address.
- **An unauthenticated loopback request is local only when every `Host` is `localhost` or a loopback address (any port) and every `Origin`, if present, is too; no `Host` at all counts as this machine (M1a review).** DNS rebinding sends the attacker's name as `Host`, and a cross-site request from the operator's browser carries its own `Origin` (`null` counts as foreign). The operator's token still grants local mode from any `Host`, as long as no forwarding header is present.
- **`check_startup` reports a public bind without a token, local mode on such a bind, `require_token` with no token, and an unknown mode.** The server refuses to start rather than serve in a mode nobody intended.
- **`Caps` is a frozen dataclass of seven booleans; `capabilities(mode)` is the table invariant 6 describes.** One place decides what each mode may do.

## Tokens and usage (`keys.py`)

- **Its own SQLite file (`keys.db`, WAL) with `tokens` (SHA-256 of each token, label, plan, created, revoked) and `usage` (counts per token id, plan, UTC day and route).** A token is shown once and never stored in clear.
- **The usage key includes the plan.** The operator and anonymous callers both have id 0, and their counts must not merge.
- **The operator's token (from `PASTSEARCH_TOKEN`, passed in by the caller) must be at least 32 characters and is compared as a SHA-256 digest in constant time.** A short token is guessable; the error never repeats it.
- **Anonymous callers are counted by an HMAC of their /24 (IPv4) or /48 (IPv6) prefix, with a random key held in memory and replaced at each UTC midnight; a missing or non-IP client shares one bucket.** No address or prefix is ever stored, and yesterday's pseudonyms cannot be linked to today's.
  - **The minute window carries over midnight (M1a review).** The old key and windows stay in memory for 60 s after the rotation; a caller's first call after midnight takes over its last minute of calls (not its day count). Before, a caller could make `per_minute` calls just before midnight and `per_minute` more just after.
- **Limits are a sliding 60-second window and a UTC day, kept in memory per process; refused calls are not counted; `retry_after_s` is a whole number of seconds, at least 1.** Abuse control, not billing; a restart resets them.
- **`meter` and `check_limits` accept only a route named in a fixed list: `keys.ROUTES` (the DESIGN section 4 routes, `/mcp` and `mcp:<tool>` for each MCP tool), or the list a server passes as `KeyStore(routes=...)` (M1a review).** A shape check (no `?`, `#`, white space, non-ASCII, at most 200 characters) let caller text ride in a path segment (`/v1/search_past/<question>`) into `keys.db` for good. Error messages name the fault, never the refused value (a route, a client address, a token passed by mistake).
- **At most 100,000 anonymous pseudonyms are tracked, the least recently seen forgotten first.** A flood of addresses cannot exhaust memory.
- **A token whose plan was removed still authenticates, with the `anonymous` limits.** Removing a plan must not lock callers out or grant them more.

## Store, schema 3 (`store.py`)

- **The schema change (version 2 to 3):** a new `asks` table (id, asked_at, tool, question); `ask_id` on `pages` and `captures`; `wayback_requests` in `budget`; a new `warc_roots` table. `pages.question` and `captures.question` stay as always-NULL columns, so a migrated file and a new one have the same columns.
- **Migration runs in one `BEGIN IMMEDIATE` transaction; each distinct (question, added_at) becomes one ask; a failure leaves the version-2 file untouched; a file newer than this pastsearch raises `RuntimeError` and is not written.** An upgrade must never half-happen or downgrade.
- **`PRAGMA secure_delete=ON`, and a `PRAGMA wal_checkpoint(TRUNCATE)` after every purge that removed something (M1a review).** Purged questions and pages are overwritten instead of lingering in free pages. `secure_delete` cleans only the database file: the WAL keeps the old page images until its frames are overwritten, and a passive or automatic checkpoint does not truncate it (the earlier wording "until the next checkpoint" was wrong). The TRUNCATE checkpoint waits for readers up to the busy time-out and logs a warning if it still cannot finish.
- **Asks are purged when the store opens and again at least once an hour while it stays open, on the next read or write of question text; readers (`asks.get`, `recent`, `count`, `next_queued`'s `question`) never return a question older than the retention in between (M1a review).** The spec said "retention enforced on startup", but a `serve` process stays up for months. `asks.purge(0)` deletes every ask and queued question whatever their time stamps; any other purge also forgets those stamped more than 60 s in the future (the cache's clock-skew slack), so a clock stepped back cannot keep them past the retention.
- **`queue.question` follows the asks retention:** not stored when it is 0, cleared by `Asks.purge`. Otherwise the frontier would keep question text for ever.
- **`add_page` takes `ask_id=`, so one request records one ask and links many pages; an `ask_id` that is not on record links nothing.** A page row keeps the first ask it was linked to.
- **The retention cut-off is inclusive, and ask and root ids are never reused (AUTOINCREMENT).** A stale `ask_id` can never point at a newer question.
- **`budget_spend(..., *, wayback_requests=0)` and `budget_remaining()["wayback_requests"]` (never below 0); every amount must be an `int`.** The daily Archive cap needs a persisted count, and a float was silently truncated before.
- **`Store.purge(match) -> {pages, captures, links, warc_records_orphaned, queue, cache_rows}` runs in one transaction; a matching page takes its links, FTS entry and sightings with it; a matching sighting goes alone. WARC bytes stay in the day files.** Rewriting a day file would move every offset after it and break pywb's index; nothing points at the orphaned records.
  - **Since the M1a review it also deletes frontier queue rows whose URL matches (asked with capture time None) and cached answers whose key or JSON holds a matching `http(s)://` address (also None: a cached answer is cheap to fetch again).** Before, `next_queued` and `cache_get` still returned excluded URLs, with the question that queued them.
- **`Store.meta_max(key, n)` raises a whole number in `meta` and never lowers it, in one transaction.** For floors such as the ledger's entry count.
- **A `:` in a file name under an external root is refused only on Windows (an alternate data stream there); a drive-like first part (`C:x`) is refused everywhere (M1a review).** On Linux, the deployment target, a colon is an ordinary character and WARC tools put ISO times in names. `_safe_rel(..., windows=)` makes both rules testable on either system; the end-to-end POSIX test is skipped on Windows.
- **External WARC/ARC roots are indexed in place: `register_warc_root` accepts only a folder in or under `cfg.external_warc_roots` (lexical check, links not followed); rows store `@<root id>/<relative path>`; a missing folder raises `ExternalRootMissing` on read, never on open.** The operator's collections are never copied, moved or written, and an unplugged disk does not stop the store.
- **`add_indexed_page` needs a readable `capture_ts`, counts as having a body, and never gets a local pywb link.** A record in an archive file always carries its date, and pywb indexes only `warc_root`.
- **`bulk` joins `ARCHIVE_SOURCES`, and every file is read with `ArchiveIterator(arc2warc=True)`.** ARC files then read like WARC files.
- **`stats()` adds `external_pages`, `external_roots`, `external_roots_missing` and `asks` (a count, never text).**
- **`tests/fixtures/tiny.warc.gz` was regenerated by `make_tiny_warc.py` without the question header.** The fixture must match its generator.
- **Day files written before schema 3 may still hold `X-Pastsearch-Question` headers, and the store never rewrites them.** Offsets and pywb indexes would break; removing them needs a separate rewrite-and-reindex tool (open item for the operator).

## Models (`models.py`)

- **`Hit(page, lane, score, evidence_date, evidence_basis, evidence_count, label, voice, hit_id, extra)` with validation and a JSON-ready `to_dict` (the page's fields plus the hit's).** One page as one lane found it, with the three dates kept apart.
- **`PERIOD_LABELS` and `PERIOD_EVIDENCE_LABELS` are `dating.PERIOD_ORDER` and `dating.PERIOD_EVIDENCE` themselves (imported, not copied).** One definition; `dating` imports only `util`, so there is no cycle.
- **`EVIDENCE_BASES = (bookmark, listing, citation, post)`; `url_date` is not one.** An address date is not a human signal; `dating` reads it from its own field.
- **`evidence_date` must be readable by `util.parse_date` but is kept as given; a blank string means None; `extra` must be a JSON-ready dict and is deep-copied in and out.**
- **`SOURCES` gains `dmoz`, `wikipedia` and `bulk`, appended.** Existing names keep their places.
- **`Hit.extra` is put through `licences.scrub_identifiers` when the Hit is made and again in `to_dict` (M1a review).** A lane that copies an upstream row into `extra` (an HN hit with its `author` and `_tags`) must not publish who wrote or saved it. `models` now imports `licences` (which imports only `config`), so there is no cycle.

## Integration (M1a)

- **`pastsearch config` prints paths inside lists (`external_warc_roots`) as POSIX strings and adds `sources_file` and `bind_is_loopback`.** It crashed on a non-empty list of paths.
- **`pyproject.toml` declares `[tool.setuptools.package-data] "pastsearch.data" = ["*.json"]`.** Without it the manifest is left out of the wheel. `tests/test_project.py` copies the files a wheel would hold (by the pyproject rules) and loads the manifest from that copy with `python -I`, and fails if any non-Python file in the package is not declared. A real wheel build was not run: the dev venv has no build backend, and nothing is downloaded.
- **The ledger's test `FakeStore` reports `warc_records_orphaned`, as the real `Store.purge` does,** and the tests that skipped while `surt.py` and `Store.purge` were missing no longer skip.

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
- **M2 `wayback_client` (from M1a):**
  - Call `store.budget_spend(wayback_requests=1)` for every request sent to the Archive (CDX, timemap, page; tools and worker), and refuse with `budget_exhausted` (coverage: `skipped_budget`) once `store.budget_remaining()["wayback_requests"]` is 0. Until then the 1,000-a-day default is recorded but not enforced, because no lane sends to the Archive yet.
  - On every complete (not truncated) CDX answer call `app.exclusions.observe_cdx(url, status, rows, held=[...])`, with the capture times the store held for that URL inside the queried range; run `app.exclusions.filter(rows)` before merging; use `needs_recheck(record, mode, cfg.recheck_days)` before showing a stored quote in shared mode.
  - DESIGN invariant 7 asks that a `daily_wayback_requests` above 1,000 refuse to start without an `archive_permission.json`; that gate is not built yet (Config allows up to the 50,000 ceiling).
- **Tools (M1–M3, from M1a):** call `store.asks.record(question, tool=...)` once per request and pass its id (None when retention is 0) as `ask_id` to every `add_page`; build answers with `envelope.ok`/`from_exception` and a `Coverage`; gate rows with `licences.gate(rows, "serve_shared", app.sources)` in shared mode and name lanes by their source id for `lane_allowed`.
- **Server (M3):** build `KeyStore(cfg.keys_db_path, cfg.plans, operator_token=os.environ.get(TOKEN_ENV))`; refuse to start when `mode.check_startup(cfg, keys.tokens_configured())` reports problems; per request, authenticate the bearer token, take `request_mode(...)` (pass every header, `Host` and `Origin` included), `capabilities(mode)`, `check_limits` (answer `rate_limited` with `Retry-After`), and `meter` with the matched route's name from `keys.ROUTES` (never the request path; a new route is added to `ROUTES` or passed as `KeyStore(routes=...)`). With `require_token` on, a request without a valid token gets `unauthorized`. Add the end-to-end test DESIGN invariant 6 asks for: a proxied request (TestClient with a forwarding header) is refused local mode.
- **M1 CLI (from M1a):** commands to review and purge asks (`store.asks.recent`, `store.asks.purge`), to register and list external WARC roots (`store.register_warc_root`, `store.warc_roots`), and to add, lift, export and purge exclusions (`app.exclusions`). From the M1a review: a deliberate "start a new exclusion ledger" command must also clear the store's `ledger_entries` floor, or the App refuses the new, empty file.
- **Lanes (M2-M5, from the M1a review):** name a Hit's `lane` by its source id in the manifest (`local` for the store's full-text lane), or `licences.gate` refuses the hit in shared mode and export. A lane that infers a withdrawal from a page being gone sets `withdrawal_source="inferred"`. Store an ask's or a sighting's evidence without per-person fields; `Hit.extra` is scrubbed anyway.
- **Bulk-ingest lane (from M1a):** walk external WARC/ARC files with warcio (`arc2warc=True`), take offsets from `ArchiveIterator.get_record_offset()`, and call `store.add_indexed_page(page, text, root_id=..., rel_path=..., offset=...)` with a `capture_ts` and, when available, the payload digest.
- **Reading pane (M3, from M1a):** add `show_withdrawn_pointers: bool = False` to `Config` when the pane calls `voice.visibility`, and pass `{"show_withdrawn_pointers": cfg.show_withdrawn_pointers}`.
- **The operator:** supply the User-Agent contact before any live run, and run `pytest` once on the 3.12 deployment host.
- **The operator (from M1a):** day files written before schema 3 may hold `X-Pastsearch-Question` headers; removing them needs a rewrite-and-reindex tool, which is not built. Read each source's terms and fill in `terms_checked_on` (and Wayback's `redistributable`) in `sources.json`. Set `PASTSEARCH_LEDGER_KEY` (at least 16 bytes) before exporting the partner feed.

## Contract changes from the M0 review

The team contract allows the smallest change a fix needs; these are they.

- **`Net.get` / `before_request`:** the kind of a request to `archive.org` comes from its host and path, not from the caller; redirects are accounted hop by hop; a Wayback request with no open budget needs `worker=True` or the new `uncapped=True`, else `RuntimeError`.
- **`Uplink`:** consecutive failures flip it only when they involve the Archive, at least two hosts, or an unknown host; `live` requests never take the probe slot.
- **Retry-After:** holds last at least 10 s; zero, negative or past values mean 60 s.
- **`Store.add_page`:** a text-only page with no digest gets none (not the SHA-1 of its text); a known payload records its new URL or capture time in `captures` (no WARC record, page row or links); a text-only row with the same digest is completed with the body; archive sources need a capture time; a dateline after the capture is dropped.
- **`Store.has_digest`:** true only when the body (a WARC record) is stored.
- **`Store.host_fetches_today`:** reads the fetch counter that `record_fetch` adds to, not the pages stored.
- **`Config`:** the Archive's rates and the per-answer cap are ceilings.

## Contract changes in M1a

- **`Store.add_page`:** the question is never written into the WARC record or onto the row; it is recorded in `asks` and linked by `ask_id`; new keyword `ask_id=`.
- **`Store.budget_spend` / `budget_remaining`:** new keyword-only `wayback_requests`, and a `wayback_requests` key in the remaining budget; every amount must be an `int`.
- **`Store.has_digest`:** true also for rows indexed in an external WARC or ARC file (their body is stored, in the operator's file).
- **`Store` schema 3** (see the Store section above), with an in-place migration from version 2.
- **`models.SOURCES`:** `dmoz`, `wikipedia` and `bulk` appended. `store.ARCHIVE_SOURCES` gains `bulk`.
- **`App`:** new attributes `exclusions` and `sources`; `close()` also closes the ledger.
- **`cli.config_as_dict`:** new keys `sources_file` and `bind_is_loopback`.

## Contract changes from the M1a review

The fixes the M1a reviewers' findings needed; each is the smallest change its finding allowed.

- **`ExclusionLedger`:** a SURT prefix is stored in canonical form (a domain prefix ending in `www` and a dotted host are refused); `observed_vanished` entries are exact (`LedgerEntry.exact`, schema 2); a partly known capture time is covered when any part of its period is; a replay link without the replayed URL's scheme is unwrapped; new keyword arguments `min_entries` and `on_count`.
- **`Coverage.exclusions`:** a `by_*` freshness key may hold one level of counts.
- **`Store.purge`:** also deletes matching queue rows and cache rows; the report gains `queue` and `cache_rows`. New `Store.meta_max`. `Asks.purge(0)` deletes every ask whatever its stamp; other purges also forget rows stamped more than 60 s ahead; the asks retention is applied hourly while the store is open and by every reader; a purge ends with a TRUNCATE checkpoint.
- **`Store.read_warc_record` / `read_warc_record_at`:** no record at the offset, or a root no longer configured, raises `StoredRecordUnreadable` (a `ValueError`, error kind `internal`, no path in its message). `_safe_rel` refuses `:` inside a name only on Windows.
- **`App`:** `LEDGER_FLOOR_KEY`; the ledger is opened with the store's floor.
- **`KeyStore`:** routes come from a fixed list (`keys.ROUTES`, new keyword `routes=`); the minute window carries over midnight; error messages never repeat the refused value.
- **`mode.request_mode`:** an unauthenticated loopback request needs a loopback `Host` (and `Origin`, if any) to be local.
- **`voice.visibility`:** new record field `withdrawal_source` (`WITHDRAWAL_SOURCES`); only an inferred withdrawal gives way to `closed=True`.
- **`licences.gate`:** reads a row's `lane`, a Hit through its `page`, and Delicious-only fields; `scrub_identifiers` drops more keys and `author_<name>` list items.
- **`models.Hit`:** `extra` is scrubbed of per-person identifiers.
- **`config.load_config`:** a YAML syntax error names only the file, line and column.
