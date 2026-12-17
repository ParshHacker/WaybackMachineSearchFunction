# Architecture

This page names the modules of pastsearch and how data moves between them. Each part carries a status:

- **built**: the module and its tests are in the repository;
- **being built**: the retrieval stage is writing it now;
- **planned**: designed, not started.

pastsearch has two paths. Path A uses no AI: it finds dated pointers, labels them and says what was searched. Path B, the librarian, adds a language model on top of Path A. Switching the model off never changes what counts as evidence.

## 1. The core: one container and five shared rules

**App** (built). pastsearch/app.py builds, once per process, one configuration (pastsearch/config.py), one store, one network door, one exclusion ledger and one frozen licence manifest, and closes them together. Every later part receives these from the App instead of making its own, so the whole process shares one pace toward the Internet Archive and one view of what is excluded.

**Net** (built). pastsearch/net.py is the only door for remote requests. It paces the Archive, caps each answer at 6 Archive requests, follows redirects one hop at a time, holds after a 429, detects an outage, never retries, and sends the operator's User-Agent. The README's "Manners toward the Internet Archive" lists its rules. The enforced daily budget and the longer 429 holds are being built in the same module.

**Store** (built). pastsearch/store.py keeps everything this install has fetched: a SQLite database (pages, a full-text index, links, a CDX cache, a work queue, the daily request count) and gzipped WARC files, one folder per source. WARC and ARC files that already sit on disk can be indexed where they lie. The question a person asked is never written into a WARC file: it goes to a separate table with a retention period.

**Ledger** (built). pastsearch/ledger.py holds the exclusions the operator has been told about or has observed: a SURT prefix, an optional time range, a reason and an origin, append-only, with a version. It filters rows, purges the store, and is checked again at export. It cannot know exclusions the Archive has not published, and the coverage statement says how fresh it is.

**Licences** (built). pastsearch/licences.py reads the per-source manifest pastsearch/data/sources.json and gates rows: at export only redistributable sources pass, and in shared mode only sources allowed to be served pass. It also strips per-person identifiers at ingest. A source whose terms are unknown always fails the gate.

**Coverage** (built). pastsearch/coverage.py records, per request, which lanes were searched or skipped and why, the window each covered, the calls made, the remote requests and the ledger version, and renders them as sentences. It carries the fixed absence sentence and refuses any statement that something did not exist.

**Envelope** (built). pastsearch/envelope.py gives every response one shape (ok, data, error, coverage, warnings, request, api version) and maps exceptions to a fixed list of error kinds without ever showing an unexpected exception's text.

Shared vocabulary used by all of the above (built): period labels in pastsearch/dating.py, SURT join keys in pastsearch/surt.py, voices (who wrote a page) in pastsearch/voice.py, the shared and local modes in pastsearch/mode.py, access tokens and usage limits in pastsearch/keys.py, and the result objects Page and Hit in pastsearch/models.py.

The flow of one request through Path A, once retrieval exists, is: lanes search, every row passes the ledger and the licence gate for the mode, code computes each period label and voice, the results are ranked, and the envelope carries the hits with the coverage statement.

## 2. Retrieval (being built)

These modules are being built now and are described here only by their purpose:

- the Wayback client, pastsearch/wayback.py (being built): CDX lookups, availability and raw replay, all through Net;
- the fetch chain, pastsearch/fetch.py and pastsearch/commoncrawl.py (being built): the live page, then the Wayback Machine, then Common Crawl, then the local store, storing every remote capture;
- lanes, pastsearch/lanes/ (being built): one per source of results (the local store, Delicious bookmarks, Arquivo.pt, Hacker News), see [adding a lane](adding-a-lane.md);
- bulk ingest of WARC and ARC files in place, pastsearch/bulk_ingest.py (being built);
- ranking, search, timelines and trails, pastsearch/rank.py, pastsearch/search.py, pastsearch/timeline.py and pastsearch/trails.py (being built);
- the extractive answer and its citation check, pastsearch/answer_extractive.py and pastsearch/citecheck.py (being built), which answer with exact quotes and no model;
- new command-line commands for search, fetch, history and ingest (being built).

## 3. The open topic index (built)

The open topic index is a dated map from topic labels to addresses, built from public dumps on the operator's disk. It holds pointer facts only, never page text.

1. **Sources.** pastsearch/sources/dmoz.py reads DMOZ Open Directory dumps (each listing says an editor filed a page under a topic by the day of the dump). pastsearch/sources/wikipedia.py reads Wikipedia article wikitext for dated citations and the external-links SQL dump for links. Both refuse remote inputs, drop excluded addresses and addresses carrying user information, and share a row builder in pastsearch/sources/_common.py. Wikipedia articles held out for evaluation are skipped, so gold answers never enter the index.
2. **Evidence Parquet.** Rows go to pastsearch/topicindex/schema.py, which defines one evidence row of twenty columns (address, join key guess, resolution fields, evidence date and basis, topic label, count, title, source, licence, input hash, extractor version) and writes them as Parquet through DuckDB under `<data_root>/evidence/<source>/<year>/`. Rows are checked against the schema before they are written.
3. **Census and join** (Archive side). pastsearch/topicindex/census.py counts what a set of CDX files holds and joins evidence rows to CDX rows, so a row can gain a real capture timestamp and digest. pastsearch/topicindex/extract_job.py reads WARC, ARC or WAT files and writes per-capture facts (title, dateline, outlinks) without page text. Both are meant to run where the Archive's files are, read only local files, and make no network request.
4. **Export.** pastsearch/topicindex/export.py reads the evidence files, applies the exclusion ledger and the licence gate again, aggregates rows, and writes a public or private export with a manifest that names its inputs, licences, counts and the share of rows resolved to real captures. pastsearch/topicindex/cdxj.py writes and reads the CDXJ projection that joins an export to an archive's captures.

Small tools that work on pointers (built): link-outs for a person to open (pastsearch/linkout.py), citations in CSL-JSON, BibTeX and text (pastsearch/cite.py), a comparison of two captures of one address (pastsearch/compare.py), trail files a person keeps (pastsearch/trailfile.py), page quality labels (pastsearch/quality.py), crawl priority (pastsearch/priority.py), and the media references of an old page with the words around them (pastsearch/media_extract.py).

Open export of pages whose authors allow it: the pure parts are built (licence detection from a page's markup and headers in pastsearch/openexport/detect.py, opt-out and opt-in signals at capture time in pastsearch/openexport/signals.py, near-duplicate clusters in pastsearch/openexport/cluster.py). The gate that combines them, the dry run, the writer and the live recheck are planned.

## 4. The AI path: the librarian

The model is a swappable slot. Code, not the model, writes the citations, dates, labels and coverage.

1. **Profile** (built). pastsearch/ai/profile.py loads a model profile from YAML: where the endpoint is, whether it is local or remote, the context window and evidence budget, tool and output settings, and which verifier to use. It reports problems such as a remote profile in shared mode, or a remote profile without the operator's opt-in and a dated check of the provider's terms. Example profiles ship in pastsearch/ai/profiles/ with numbers that were not measured on any machine.
2. **LLM client** (built). pastsearch/ai/llm.py talks to the operator's OpenAI-compatible model server with its own HTTP client, separate from Net, because a model endpoint is not an archive.
3. **Packer** (built). pastsearch/ai/packer.py fills the model's evidence budget with ranked records, each under its period label, with a header that keeps the three dates apart and numbered sentences the model cites. It removes duplicates and near duplicates, and its static system prompt is described in [the policy prompt](policy-prompt.md).
4. **Verify** (built). pastsearch/ai/verify.py checks each claim against its quotes with an entailment model (MiniCheck, loaded only when used) or a second model acting as judge. Unsupported claims are dropped and partly supported ones become a plain attributed quote. In shared mode the check cannot be switched off.
5. **The librarian loop** (planned): plan, retrieve, look for gaps, select, validate, verify and render, in pastsearch/ai/librarian.py (planned).

**Evaluation** (built). pastsearch/eval/ holds a gold set reader, checks, metrics, recorded model answers for offline replay, a runner and a report writer. It never makes a network call, and scoring stops with an error when a run's results include an article held out of the index.

## 5. Serving (planned)

An HTTP service with plain JSON routes and MCP tools through FastMCP, a companion web page, and an OpenAI-compatible endpoint for the librarian are planned. None of them exists yet. The mode rules they will follow are already built in pastsearch/mode.py, and the access tokens and limits in pastsearch/keys.py. See [Open WebUI](open-webui.md) for how a chat front end is meant to connect once serving exists.
