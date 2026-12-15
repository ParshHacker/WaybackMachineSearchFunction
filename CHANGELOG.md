# Changelog

## M1a: shared contracts

The contracts every later lane, tool and route builds on. Still no lane talks to a real service, and every test is offline.

- `pastsearch/dating.py`: period labels P1, P2, E, P3, B, L, U from a page's dateline, its capture and the asked window, by the design's table. Straddling dates take the weakest label they could have. Also `weakest`, `label_text` with warnings for weak signals, and `Interval`/`interval_for` for the date a record speaks for.
- `pastsearch/coverage.py`: `Coverage`, the per-request record of lanes searched or skipped (fixed status words), windows, calls, notes, remote requests and the exclusion ledger's version. `render_coverage` writes it as sentences, with the fixed absence sentence, and refuses any statement that something did not exist.
- `pastsearch/envelope.py`: one response shape for every route and tool (`ok`, `data`, `error`, `coverage`, `warnings`, `request`, `api`, `version`), the fixed error kinds with their HTTP statuses, and `from_exception`, which never shows an unexpected exception's text.
- `pastsearch/surt.py`: a clean-room SURT canonicaliser (`urlkey_guess`), byte-for-byte keys from CDX rows (`urlkey_from_cdx`), boundary-safe prefix matching and `join_keys` for exports, with a documented fixture of 77 URL-to-key pairs.
- `pastsearch/voice.py`: one key per voice (per GeoCities address, LiveJournal, blog, `~user` folder), a conservative voice kind, and the visibility rule that hides withdrawn personal voices in shared mode.
- `pastsearch/ledger.py`: `ExclusionLedger`, an append-only SQLite ledger of SURT-prefix exclusions with time ranges, lifts, observed CDX exclusions, row filtering, purge of the store, shared-mode re-checks, version and freshness, and a keyed-HMAC partner feed.
- `pastsearch/licences.py` and `pastsearch/data/sources.json`: the per-source licence manifest and the gates for export and shared serving, plus removal of per-person identifiers at ingest.
- `pastsearch/mode.py`: the shared and local modes, the capability table, startup checks, and the rule that a proxied request is never local.
- `pastsearch/keys.py`: hashed access tokens, per-plan limits per minute and per day, anonymous callers counted by a daily-keyed HMAC of their address prefix, and usage counts that never hold query text or addresses.
- `pastsearch/config.py`: the deployment, budget, privacy, quote and lane settings (mode, bind address, token requirement, 1,000 Archive requests a day, worker off, question retention, external WARC roots, ledger, keys and manifest paths, plans), with ceilings and strict types. Secrets stay in the environment.
- `pastsearch/store.py` (schema 3):
  - Questions leave the WARC files and page rows for an `asks` table with a retention period, migrated in place from schema 2.
  - A daily count of Archive requests.
  - `Store.purge(match)` for exclusions.
  - External WARC and ARC files indexed where they lie.
- `pastsearch/models.py`: `Hit`, one page as one lane found it, with its evidence date and period label; new sources `dmoz`, `wikipedia` and `bulk`.
- Integration:
  - `App` now holds the exclusion ledger (`App.exclusions`, key from `PASTSEARCH_LEDGER_KEY`) and the frozen licence manifest (`App.sources`), and closes everything it opened, also when it fails part-way.
  - The manifest ships as package data and is checked to load from an installed copy.
  - `pastsearch config` no longer crashes on external WARC roots.
  - `models` and `mode` reuse the labels and modes of `dating` and `config`.
  - An end-to-end ledger test runs the real canonicaliser and a real store.
- `DECISIONS.md` records each module's decisions, the schema change, and three project decisions: no questions in WARC files, a 1,000-a-day Archive default with the worker off, and no local mode for proxied requests or other machines without the operator's token.

Tests: **1916 passed** (`python -m pytest -q`, Python 3.15.2 on the dev machine). `ruff check .` and `ruff format --check .` are clean.

Not yet done: the daily Archive cap is counted but not yet enforced (no lane sends to the Archive until M2); the server that wires tokens, limits and modes to requests; a run on the Python 3.12 host.

Next (the rest of M1): Delicious ingest and `search_past` over the map and the local store, with the CLI.

## M0: skeleton, config, net, store, extract

The groundwork. No lane talks to a real service yet, and every test is offline.

- `pastsearch/config.py`: `Config` holds every path, rate, cap, budget, list and lane switch. `load_config` reads the defaults, then a YAML file, then `PASTSEARCH_*` variables. Unknown keys and bad values are refused, and the User-Agent is `pastsearch/<version> (+<contact>)`.
- `pastsearch/util.py`: the date helpers (ISO-8601 and 4–14 digit Wayback timestamps, inclusive windows), `host_of`, a SURT-ish `url_key`, `same_site`, `host_matches` for allow and deny lists, and base32 SHA-1 digests.
- `pastsearch/models.py`: the `Page` result object with full provenance (`source`, `capture_ts`, `dateline`, `date_basis`, `replay_url`, `digest`).
- `pastsearch/net.py`: the single choke point for remote requests.
  - Token buckets: CDX 24/min, page fetches 2/s for tools and 1/s for the worker.
  - A per-answer cap of 6 Wayback requests, re-entrant and shared across threads.
  - An offline detector (3 failures) with one probe per window, and rate-limit holds on 429 or 503 with Retry-After.
  - 15 s time-outs and no retries.
- `pastsearch/store.py`: SQLite (WAL) with the pages, FTS5, links, CDX cache, queue, daily budget and meta tables, plus gzipped WARC day files per source written with warcio.
  - The digest cache never writes a duplicate.
  - Search is safe for any query and has an inclusive date window.
- `pastsearch/extract.py`:
  - Text and title come from trafilatura, with a stdlib fallback.
  - The dateline comes from htmldate and is bounded by the capture.
  - It also gives outlinks and blogroll links, a browser-like charset decode, and a conservative parked-domain check.
- `pastsearch/app.py`: the `App` container, which builds one config, one store and one `Net` per process and closes them together. It warns while the User-Agent contact is a placeholder.
- `pastsearch/cli.py`: `pastsearch --version` and `pastsearch config`, which prints the effective configuration.
- Integration added:
  - `Store.locate(digest)`, which leads from a `Page` to its row id and WARC record.
  - Shared test fixtures in `tests/conftest.py` and `tests/helpers.py`.
  - Tests for `models` and `cli`, and a Python 3.12 grammar check of every file.
- `DECISIONS.md` records every default and deviation.

- Fixes from the adversarial review: per-hop, host-based Wayback accounting (redirects and "live" requests to archive.org are capped, paced and held); holds and the uplink re-checked after the bucket wait; an overall deadline and the `max_body_bytes` cap in `Net.get`; a cross-process Archive lock; probes never wasted by live or refused requests; one dead service no longer takes the uplink offline; a 10 s floor on Retry-After, measured against the response's Date; Wayback requests outside a budget fail loudly; config rates capped at the Archive's limits; no proxies from the environment; no free-text datelines; comments kept out of dated text; archive replay links unwrapped; layout wrappers not taken for blogrolls; IDNA 2008 hosts and dot-segment removal in `url_key`; WARC undo before rollback, never after commit, and torn tails cut off; sightings of known payloads kept; text-only rows no longer collapse and are completed by their body; archive captures need a capture time; datelines after the capture dropped; a per-host fetch counter; future-stamped cache rows expire; symlinked WARC folders work; `lxml` and `idna` declared; a ruff-based Python 3.12 syntax guard; and new tests for the FTS triggers, rollbacks and two writing stores.

Tests: **576 passed** (`python -m pytest -q`, Python 3.15.2 on the dev machine). `ruff check .` is clean.

Not yet done: a test run on the Python 3.12 deployment host. The operator's User-Agent contact is also still the placeholder.

Next (M1): Delicious ingest and `search_past` over the map and the local store, with the CLI.
