# Track B merge notes

Written by the Track B integrator for the person who merges branch `track-b` into the main repository. Each numbered step is one change to one existing file, in an order that keeps the suite green between groups. Section numbers ("contract 18.7") refer to design/TRACKB_CONTRACT.md at the project root, which holds the full wording of each item.

State of the branch when these notes were written: in trackb/, `python -m pytest -q` gives "3954 passed, 2 skipped" (the two skips are a colon in a Windows file name and pywb not installed), `ruff check .` and `ruff format --check .` are clean, and the whole suite also passes with a session plugin that makes every `socket.socket` call raise (contract 19 item 8).

## A. What track-b changed in files that existed at the starting commit

Track B adds new files only, with these exceptions. Check them first, because Build 2 may have touched the same files.

1. `pyproject.toml`: two package-data lines only, the first half of contract 18 item 1, so that tests/test_project.py passes in the clone:
   ```toml
   "pastsearch.ai" = ["profiles/*.yaml"]
   "pastsearch.topicindex" = ["sql/*.sql"]
   ```
   Nothing else in the file changed. Build 2's working copy of pyproject.toml removes the `wayback>=0.5.1` dependency; no Track B module imports `wayback`, so keep Build 2's dependency list and add the two lines.
2. The eight contract modules, the packaged manifest and their tests, fixed for confirmed senior-review findings (research/trackb_fable_code_findings.json; section E below lists them): `pastsearch/coverage.py`, `dating.py`, `keys.py`, `ledger.py`, `licences.py`, `mode.py`, `surt.py`, `voice.py`, `pastsearch/data/sources.json`, `tests/test_coverage.py`, `tests/test_dating.py`, `tests/test_keys.py`, `tests/test_ledger.py`, `tests/test_surt.py`, `tests/test_voice.py` and `tests/fixtures/surt_pairs.txt`. Each fix has its failing test in `tests/test_trackb_review_fixes.py`. When this was written, Build 2's working copy had not changed any of these files, so they should merge without conflict. Confirm with `git diff --name-status c869f88..track-b`: every other line is an "A".

## B. pyproject.toml and tests/test_project.py

3. Add `readme = "README.md"` to `[project]` (contract 18 item 2).
4. Declare the licence: raise the build requirement to `setuptools>=77`, add `license = "Apache-2.0"` and `license-files = ["LICENSE", "NOTICE"]` (contract 18 item 3).
5. tests/test_project.py: extend the third-party import scan to the subpackages `pastsearch.ai`, `eval`, `topicindex`, `sources` and `openexport`, with one allow-list entry: the lazy `transformers` and `torch` imports inside `MiniCheckBackend._load` in `pastsearch/ai/verify.py` (contract 18 item 4). No Track B module imports numpy, pandas or pyarrow.
6. tests/test_project.py: extend `test_every_module_imports` to every `pastsearch.<sub>.<module>` (contract 18 item 5).
7. Nothing to do for contract 18 item 6: README.md and CONTRIBUTING.md already give the plain `python -m pytest -q` command, with no `--deselect`.
8. Build a wheel in a scratch venv (`pip wheel --no-deps .`) and confirm it holds `pastsearch/ai/profiles/*.yaml`, `pastsearch/topicindex/sql/*.sql`, README.md, LICENSE and NOTICE (contract 19 item 9). This was not run in the clone, to keep build folders out of it.

## C. config.py, extract.py, cli.py and app.py

config.py (contract 18 items 7 to 9), with these defaults and checks:

9. `profiles_dir: Path | None = None` (None means the packaged examples) and `default_profile_id: str | None = None`.
10. `verify_supported_threshold: float = 0.5` and `verify_partial_threshold: float = 0.25`, refused unless 0 <= partial <= supported <= 1.
11. `evidence_root: Path = data_root / "evidence"`, `ai_agents_max_age_days: int = 180`, `recheck_max_age_hours: int = 24`, `recheck_live_per_host: int = 3`, and `simhash_max_distance: int = 3` with a ceiling of 3 (the band guarantee of openexport/cluster.py needs it).

extract.py, as a change of its own after the merge (contract 18 items 10 to 13):

12. Add `EXTRACT_VERSION`, `on_tree` and `boilerplate_regions`.
13. Pass `extract.EXTRACT_VERSION` as `compare.compare(..., extractor_version=...)`.
14. Call `media_extract.extract_media(root, page_url)` from `on_tree` at store time.
15. Pass `extract.boilerplate_regions` as `openexport.detect.detect(..., regions=...)`. The callable must place `<head>` elements as "head", or a head `<link rel="license">` stops counting as the machine half of tier A (this fails closed).

cli.py (contract 18 items 14 to 23). Each command is a thin wrapper that builds App, calls the Track B function and prints a JSON envelope:

16. `pastsearch ingest-dmoz PATH [--snapshot-date D]` calls `sources.dmoz.ingest(PATH, cfg.data_root, is_excluded=app.exclusions.is_excluded, snapshot_date=D)`.
17. `pastsearch ingest-wikipedia citations PATH --gold DIR` calls `sources.wikipedia.ingest_citations(PATH, cfg.data_root, holdout_ids=eval.gold.holdout_ids(DIR), is_excluded=app.exclusions.is_excluded)`.
18. `pastsearch ingest-wikipedia links SQL --page-sql PAGE_SQL --dump-date D [--first-seen FILE] --gold DIR` calls `sources.wikipedia.ingest_links(SQL, cfg.data_root, page_titles=..., dump_date=D, is_excluded=..., holdout_ids=eval.gold.holdout_ids(DIR), first_seen=...)`, with `page_titles` read from PAGE_SQL.
19. `pastsearch topicindex export OUT [--profile public|private] [--resolutions FILE] [--publish-resolutions]` calls `topicindex.export.export(OUT, data_root=cfg.data_root, exclusions=app.exclusions, sources=app.sources, profile=..., resolutions=..., publish_resolutions=..., git_commit=...)`, where `git_commit` comes from `git rev-parse HEAD` when available, else None (contract 18 item 28).
20. `pastsearch topicindex lookup INDEX URLKEY [--from TS] [--to TS]` prints `topicindex.cdxj.CdxjIndex(INDEX).lookup(URLKEY, from_ts, to_ts)`.
21. `pastsearch eval run|score|report|pool ...` forwards its arguments to `pastsearch.eval.run.main(argv)`.
22. `pastsearch profile check [PROFILE_ID]` prints `ai.profile.check_fit(profile, cfg.mode)` problems for the configured mode.
23. `pastsearch cite --format F FILE` prints `cite.cite(pointers, F)` for the pointers in FILE.
24. `pastsearch trail export|import ...` uses `trailfile.export_trail` and `trailfile.import_trail`.
25. `topicindex/census.py` and `topicindex/extract_job.py` keep only their `python -m` entry points; no CLI command.

app.py (contract 18 items 24 to 28, plus one item from the review fixes):

26. `App.profiles()`: `ai.profile.load_all(cfg.profiles_dir)`, cached.
27. `App.llm(profile_id=None)`: `ai.llm.LLM(profile, mode=cfg.mode)`, registered with `on_close`.
28. `App.verifier()`: `ai.verify.Verifier.from_profile(<the librarian profile's citation.verifier_profile_id profile>, llm_factory=lambda p: LLM(p, mode=cfg.mode), supported=cfg.verify_supported_threshold, partial=cfg.verify_partial_threshold)`, or None when no verifier profile is set.
29. Ingest wrappers pass `is_excluded=app.exclusions.is_excluded` and `data_root=cfg.data_root`; export passes `exclusions=app.exclusions`, `sources=app.sources` and `data_root=cfg.data_root`.
30. New from review finding gates-07: when the HTTP and MCP routes are built, every call of `mode.request_mode` must pass `tokens_configured=keystore.tokens_configured()` (a keyword argument added in track-b, default False for older callers). Without it, a reverse proxy that adds no header (nginx `proxy_pass` to 127.0.0.1 at its defaults) still makes every caller local. Update the server plan in DECISIONS.md "Open items for later milestones" (the M3 server bullet) to say so, and add an end-to-end test: with a token configured, a loopback request without the operator's token is shared.

## D. Code that joins Track B to Build 2

31. Move the two simhash copies (`_simhash64` and `_hamming` in `ai/packer.py`, `simhash64` and `hamming` in `openexport/cluster.py`) into a new `pastsearch/textsig.py`. Both modules import it, cluster.py keeps its names as re-exports, and the contract 4.3 vectors (now in tests/test_trackb_integration.py, check f) become textsig's tests (contract 18 item 29).
32. One replay-URL function: `linkout.wayback_replay_url` builds plain person-facing links with no modifier, while Build 2's `wayback.replay_url` uses `id_` for page fetches. Make linkout call the Build 2 function for the plain form, or record in DECISIONS.md why they differ (contract 18 item 30).
33. `compare.get_capture` becomes the Build 2 fetch path, which counts against the per-answer cap (contract 18 item 31).
34. `trailfile.Trail` converts to and from Build 2 `trails.py` records (contract 18 item 32).
35. The eval system adapter calls Build 2 search and the extractive answer and records calls through `Coverage.record_call`. It returns the contract 13.3 item result without `item_id` and `window` (contract 18 item 33).
36. Build 2 search emits `coverage.note("window_future", ...)` when the window reaches past the run date and `coverage.note("before_after", ...)` when one side of a pivot has no capture; the eval checks read these kinds (contract 18 item 34).
37. A Hit built from an evidence row puts the topic label in `Hit.extra["topic_label"]` (never in `Hit.label`) and the row's source_item in `Hit.extra["source_item"]`, where `eval.run.score_run` looks for held-out items (contract 18 item 35; check h of tests/test_trackb_integration.py shows a held-out row stops scoring).
38. openexport adapters: `detect(warc_record, page, rights)` reads the stored record and calls `detect.detect`; `at_capture(host, ts, store)` reads held robots.txt and tdmrep.json captures and calls `signals.at_capture`. Then build the network recheck, the gate, the dry run and the writer. The gate decides how a written opt-in and an opt-out on the same page combine (contract 18 item 36).
39. Capture timestamps: Track B reads both the ISO text of `Hit.to_dict()` and 14 digits (check g of the integration tests). Keep that rule, or make Build 2 emit one spelling (contract 18 item 39).
40. The Archive-side extract job has no exclusion ledger of its own. Before it is wired to any command that runs on the operator's own files, decide where `ExclusionLedger.filter` sits (contract 18 item 40).
41. Every DuckDB read in Track B now passes `hive_partitioning = false`, `read_json` and `read_csv` included (the integrator found that a folder named like `url=x` in a path replaced the `url` column of every written row). Any Build 2 code that reads files through DuckDB should do the same.

## E. Behaviour changes in the contract modules that Build 2 code must follow

These come from the senior-review fixes in track-b. Run Build 2's tests after the merge; a failure that names one of these is Build 2 code relying on the old behaviour.

42. coverage.py: the rendered line "Period covered: ..." is now "Period asked about: ..."; `ABSENCE_SENTENCE` appears only when at least one lane was searched (fully or partly) and none found anything; when no lane was searched the text says "No source was searched." instead. Any reason, note, window text or exclusions version that holds "exist" in any form, "nobody wrote", "there was no" or "was absent" now raises `ValueError`, so Build 2 lane reasons must avoid those words. `Coverage.timed` keeps hits a block set before a pastsearch error, and a reason built from an exception's fields that fails the text checks becomes fixed text.
43. dating.py: a dateline with a time of day and an explicit zone is compared as an instant, so one written after the capture on the same UTC day gives "U".
44. surt.py: `CANONICALISER_VERSION` is "pastsearch-surt/2". `http:/host` and `http:///host` read as `http://host`; `www.` is dropped before the IPv4 test; query parameters sort as (name, value) pairs split at the first `=`, as the Archive's published canonicaliser does (marked [M] until a held CDX row confirms it); `urlkey_from_cdx` refuses a first field not shaped like a urlkey, so Build 2 must fetch CDX rows with urlkey as the first field; a `surt_prefix_matches` prefix with a query matches the same path with every parameter of the prefix present, in any order. Any urlkey_guess value Build 2 stored with version 1 must be recomputed.
45. voice.py: `VOICE_KEY_VERSION` is "pastsearch-voice/2" (dotted member names, GeoCities vanity names and the oocities and reocities mirrors, routing and service folders, LiveJournal query addresses). `visibility` hides an explicit withdrawal of a voice of unknown kind, and a card's directory path never turns a personal address into another kind.
46. ledger.py: `observed_403` entries are exact, like `observed_vanished`. A ledger.db written before the merge keeps exact 0 on its old `observed_403` rows; if any exists, lift and re-add them, or add a schema step that sets exact 1 for that reason. A trailing `/*` in a prefix means the folder, any other `*` is refused; every Wayback replay form is unwrapped (no timestamp, short or star timestamps, `/save/`, percent-encoded, nested up to 32 layers, a deeper one counts as excluded while any entry is in force); a urlkey is tested as given and in canonical form; tabs, CR and LF never crash it.
47. licences.py and data/sources.json: "unknown", "none", "NOASSERTION", "TBD" and "n/a" in any case name no licence; a key written twice in the manifest is refused; the gate checks every `source` and `source_id` a row carries. The wikipedia entry now has `commercial_ok: "unknown"` and a note that CC BY-SA 4.0 is the article text's licence, not one stated for the link tables.
48. mode.py: besides item 30, a loopback request with a foreign `Referer`, or a `Sec-Fetch-Site` other than `same-origin` or `none`, is shared; six more proxy headers count as forwarding; error messages never echo a header value or client address.
49. keys.py: a clock that steps back never refills a minute or a day.

## F. Records

50. DECISIONS.md, correct these lines, which the review fixes made untrue:
    - "M1a: three project decisions", the local-mode bullet: add that once any access token is configured, a loopback request needs the operator's token too, because a reverse proxy that adds no header cannot be told from the operator (review finding gates-07), and that a cross-site GET is caught by `Referer` and `Sec-Fetch-Site` (gates-06).
    - "Coverage": the non-existence rule now refuses any word holding "exist" and three other phrasings (truth-08); nothing searched never gives the absence sentence (truth-07); hits counted before an error are kept (truth-09).
    - "Exclusion ledger": the sentence "An `observed_403` entry still covers what lies under the URL" is reversed: it is exact (gates-08).
    - "Licences": "Wikipedia CC-BY-SA-4.0 for link facts" becomes "rows carry CC BY-SA 4.0, the article text's licence; no licence is stated for the link tables and commercial use is unknown" (gates-12).
    - "Modes": the loopback rule gains `Referer` and `Sec-Fetch-Site`, and holds only while no token is configured.
    - "Join keys": the query-order rule and the version bump of item 44.
    - "Voices": the visibility rule for unknown kinds and the directory-hint limit of item 45.
51. DECISIONS.md, add a section "Track B" holding the decisions of contract section 20 (items 1 to 38) and a section "Contract changes from the Track B review" with one line per fixed finding of section E (the finding ids are in the test names of tests/test_trackb_review_fixes.py).
52. DECISIONS.md, record each [M] item of contract section 21, plus the new query-order [M] of item 44, as verified against a real sample or still unverified (contract 19 item 10).
53. CHANGELOG.md, add an entry "Track B": model profiles and the model client (ai/profile.py, ai/llm.py, four example profiles), the evidence packer and the claim verifier (ai/packer.py, ai/verify.py), the evaluation harness (pastsearch/eval/ and eval/), the open topic index (topicindex/schema.py, export.py, cdxj.py) and its Archive-side jobs (census.py, extract_job.py, two SQL files), the DMOZ and Wikipedia sources, quality and priority scoring, the small tools (cite, compare, trailfile, linkout), licence and signal detection and near-duplicate clustering (openexport/), media extraction, the documents (README.md, CONTRIBUTING.md, LICENSE, NOTICE, docs/), and the senior-review fixes to the eight contract modules listed in section E.
54. Apply the deferred findings in research/fable_findings_deferred.json at the project root (contract 18 item 38): fable-gates-09, gates-10 and gates-18 (store.py), gates-16 (config.py), truth-11 and truth-12 (envelope.py), and the two related util.py parts (unwrap_archive_url with a control character in the host, host_of with one slash after the scheme). Each entry holds the failing test to add first and the fix. Build 2 has changed store.py, config.py and tests/test_envelope.py since the starting commit, so run each failing test against the merged code before fixing: it may need adjusting to the new schema (store schema 4) or may already pass.
55. README.md and docs/architecture.md: after the merge, change the Build 2 rows of the module table (wayback, fetch, commoncrawl, lanes, bulk_ingest, rank, search, timeline, trails, answer_extractive, citecheck, the CLI commands) from "being built" to "built" only for code that is merged, and update the sentences on the 1,000-a-day budget and the 429 hold once Net enforces them (contract 19 item 12).
