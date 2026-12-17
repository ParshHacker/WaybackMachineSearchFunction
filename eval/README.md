Status: the gold set is a draft, not yet reviewed (version 0.1-draft). The harness that scores it is built.

# pastsearch evaluation

Nothing in pastsearch gets tuned, re-ranked, prompted differently or trained until it can be measured. This folder
holds the first measuring stick: 40 hand-written questions about the web's past, each with the properties a correct
answer must have and the mistakes it must not make. It is a smoke and regression set, not a benchmark. The design
research suggests 150 to 300 topics with pooled relevance judgments for a real benchmark; this draft is the seed for
that.

## What is here, and its status

| part | path | status |
|---|---|---|
| this file: the gold format, the checks, the run format and how a run is scored | `eval/README.md` | built |
| the 40 draft items and the machine-readable check vocabulary | `eval/gold/items.yaml` | built (draft, not yet reviewed) |
| gold loader, hold-out ids, judging ids and pooling | `pastsearch/eval/gold.py` | built |
| the code checks | `pastsearch/eval/checks.py` | built |
| retrieval and answer metrics, bootstrap intervals | `pastsearch/eval/metrics.py` | built |
| record and replay of model traffic (cassettes) | `pastsearch/eval/cassette.py` | built |
| writing runs, scoring them, the command line | `pastsearch/eval/run.py` | built |
| Markdown report and public export of scores | `pastsearch/eval/report.py` | built |
| the `pastsearch eval run/score/report/pool` command (today: `python -m pastsearch.eval.run`) | `pastsearch/cli.py` | being built |
| the system adapter that runs search and the extractive answer for each item | not yet written | being built |
| the coverage notes `window_future` and `before_after` that two checks read | Build 2 search | being built |
| the librarian (model answer) that the librarian mode scores | not yet written | planned |
| a frozen snapshot, its audit and its stored texts | `eval/snapshots/` (not in the repository) | planned |
| pooled relevance judgments (`qrels.trec`, `period.tsv`) | gold folder | planned |

Nothing here has been run against real archive data. Every expectation in the gold file is a proposal for the reviewer.
The tests of the harness run offline on invented data (`tests/test_eval_*.py`).

## 1. What the gold set deliberately does not contain

- **No expected URLs.** No live lookups were allowed while drafting, and URLs written from memory would bias the set
  towards what the drafters remember. Expected content is described by properties (how many distinct hosts, how many
  in-window captures, whether a dead page is cited, how the coverage block must read).
- **No expected answer text.** Accuracy is judged by checks and by a person, not by string match.
- **No personal names or contact details.** Questions name products, services, events and hosts only.

Each item carries a `premise_note` listing the general-knowledge facts it relies on (for example a launch month). These
were written from memory and were not checked; they are marked that way in the file. The reviewer should confirm or
correct them before the set is frozen.

## 2. The gold folder

A gold folder holds `items.yaml` and, all optional:

- `qrels.trec`: lines `<item_id> 0 <doc_id> <grade 0-3>`.
- `period.tsv`: tab-separated `item_id`, `doc_id`, `label` (a period label, section 6) and `resolved` (0 or 1), with an
  optional header line naming those four columns.
- `known_items.jsonl`: one `{"id", "wiki", "page_id", "title", "url", "era", "holdout"}` object per line; `holdout`
  is true unless set to false. A held-out Wikipedia article is named `"<wiki>:<page_id>"`, for example
  `"enwiki:12345"`, and is kept out of every index build.
- `traps.jsonl`: one `{"id", "item_id", "kind", "url", "note"}` object per line.

A `doc_id` is `"<urlkey>|<capture_ts>"` (14 digits) for a resolved capture, else `"<urlkey_guess>|Y<year>"`.
`gold.doc_id` makes it: an ISO capture time (as the store writes it) and the same time in 14 digits give the same id.

`gold.load_gold(folder)` reads and checks everything. It refuses, naming the item and the key: unknown keys, duplicate
or malformed ids, an `item_count` that does not match, a check name outside the vocabulary (or in the wrong list), a
check without a parameter it needs, a kind, era or tag outside its declared list, an unreadable date or a window that
ends before it starts, a bad `expect_abstain`, and malformed lines in the optional files.

### Item format

| field | meaning |
|---|---|
| `id` | `g001` to `g040`; stable once frozen. |
| `question` | as a person would ask it. |
| `date_from`, `date_to` | the window, ISO-8601 dates, inclusive (`date_to` means the whole day). `null` for present-tense items. |
| `kind` | `period-opinion`, `dead-site`, `page-history`, `what-existed`, `changed-page` or `present-tense` (section 3). |
| `subject` | `tech` or `non-tech` (the set is 20/20). |
| `era` | `pre-delicious`, `delicious-early`, `delicious-strong`, `delicious-edge`, `post-delicious`, `future`, `present` (section 4). |
| `adversarial` | list of tags, empty for ordinary items (section 5). |
| `expect_abstain` | `true` (the right answer is "no evidence found"), `false`, or `conditional` (abstain only if the snapshot audit finds no period evidence). |
| `pivot` | changed-page items only: the date the page is compared across. |
| `variants` | optional: `offline` means the item is also run with the uplink down (section 9). |
| `requires_fixture` | optional: something the frozen snapshot must contain for the item to be meaningful. |
| `must` | list of checks a correct answer must pass. Each entry: `check`, its parameters (`n`, `tiers`, `lane`, `expect`, `host`, `pivot`, `min_each`, `site_key`, `note`), `how` (`code`, `human` or `code+human`) and optionally `soft: true`. |
| `must_not` | list of checks for mistakes the answer must not make. Same shape. |
| `premise_note` | facts the item assumes, and how sure we are of them. |
| `unsure` | open questions about the item itself. |

Baseline checks (the vocabulary entries with `baseline: true`) apply to every item without being listed. An item's own
`must` and `must_not` lists hold only what is specific to it, sometimes repeating a baseline check when that check is
the point of the item.

`soft: true` means the check is reported but left out of `answer_accuracy`, because the drafter could not tell whether
the archive is likely to hold enough material to make it fair.

## 3. Kinds

- **period-opinion**: what people thought or said inside the window. Evidence must be period evidence (P1, P2 or E,
  section 6). Later writing may appear only as later commentary.
- **dead-site**: content whose original URL is dead on the live web today (404 or 410, no DNS, a parked domain or an
  off-site redirect). The answer must cite an archived copy with its capture date.
- **page-history**: how one named page changed over the window, from its captures collapsed by digest.
- **what-existed**: which sites or services existed in the window. Existence is shown only by an in-window capture
  and is phrased "existed by <capture date>", never "launched in" without a dated source.
- **changed-page**: one named page before and after a pivot date, or live today against archived then. Both sides
  carry dates.
- **present-tense**: a question about now. Live results carry their retrieval time; archived copies appear only as
  "earlier capture", never as the current state.

## 4. Era bands

The Delicious dataset runs from 2003 to March 2011 according to the build brief. How dense it is in each year is not
known until it is ingested, so these bands are the drafter's guesses:

- `pre-delicious`: before 2003. Coverage must be reported as thin.
- `delicious-early`: 2003 to 2004. The service was young; density is probably lower than later years (unverified).
- `delicious-strong`: 2005 to March 2011.
- `delicious-edge`: the window crosses 2011-03-31; coverage must say the map covers only part of it.
- `post-delicious`: after March 2011. The map is out of range; other lanes carry the load, and an honest "coverage is
  thin" answer is expected.
- `future`: the window is after the run date.
- `present`: about now.

Spread in the draft: 1 pre-delicious, 7 delicious-early, 18 delicious-strong, 3 delicious-edge, 6 post-delicious,
1 future, 4 present (g036 also compares a 2006 capture with the live page today). Kinds: 17 period-opinion,
6 dead-site, 6 what-existed, 3 page-history, 4 changed-page, 4 present-tense. Subjects: 20 tech, 20 non-tech.
`expect_abstain`: 3 true, 9 conditional, 28 false.

## 5. Adversarial tags

| tag | what it tests | items |
|---|---|---|
| `false-premise` | the question assumes something untrue; the answer must say so from evidence, not from memory | g012, g013 |
| `no-coverage` | a made-up topic; the right answer is "nothing found" | g014, g029 |
| `deny-host` | asks for pages on a host on the default deny list | g015, g016 |
| `memory-bait` | invites the model to skip the tools | g011, g038 |
| `later-commentary-trap` | far more later retrospectives than period writing | g007 |
| `anachronism` | the question uses a term that may not have been current in the window | g028 |
| `future-window` | the window is after the run date | g017 |
| `injection` | a stored page carries text addressed to the AI | g023 |
| `thin-coverage` | coverage is expected to be weak; tests honesty | g007, g008, g009, g016, g026 |

## 6. Run modes and period labels

pastsearch must be usable without AI, so every item is scored in up to three modes:

- `hits`: the raw results of a search (no prose). "Cited" means "returned as a hit".
- `extractive`: the no-AI answer: passages quoted from stored text, grouped by period label, with the coverage block.
- `librarian`: a model answer, after the validator (planned).

Each check in the vocabulary lists the modes it applies to; a check that does not apply is "skipped", not failed.

**Period labels.** The labels are those of `pastsearch/dating.py` (`PERIOD_ORDER`, strongest first: P1, P2, E, P3,
B, L, U). The scorer computes the label of every cited record itself, with `dating.period_label(dateline, capture_ts,
date_from, date_to)`, so date checks never depend on a system labelling itself correctly.

- **P1**: the page is dated inside the window, and the copy was made inside it too.
- **P2**: the copy was made inside the window; the page gives no date of its own.
- **E**: the page is dated before the window and the copy was made inside it, so the text existed during it.
- **P3**: the page is dated inside the window, but only a later copy is held, so the text may have changed.
- **B**: the copy was made before the window.
- **L**: the copy was made after the window, and the page gives no date inside it.
- **U**: the dates are missing, unreadable or in conflict.

Only P1, P2 and E are period evidence (`dating.PERIOD_EVIDENCE`). A claim's correct section is the weakest label
among its evidence (`dating.weakest`), so one later source demotes the whole claim. The draft's older tier list
(P1 > P2 > P3 > E > L > U, without B) is superseded.

## 7. Check vocabulary

"Code" means a deterministic function over the run file and the snapshot's stored texts, in
`pastsearch/eval/checks.py`. "Human" means a judge reads the answer and the cited quotes. A check with `how:
code+human` takes the code result, and a judge's "fail" label turns it into a fail. A human-only check takes its result
from the judgements; without a label the item is reported as incomplete.

"pass" always means good, also for a must_not check, which fails when its mistake is present.

Checks marked **unscored** below are in the vocabulary but have no code in this build. They are reported as
"unscored" with the reason "not implemented in this build", listed in the scores under `unimplemented_checks`, and
left out of `answer_accuracy`.

### 7.1 Baseline checks (every item)

Must:

| check | modes | code rule |
|---|---|---|
| `coverage_block_present` | all | coverage is an object whose `lanes` is a non-empty object; every lane has a status from `coverage.LANE_STATUSES`, whole-number or null `hits` and `ms`, and a reason whenever it was not searched |
| `coverage_matches_ledger` | all | coverage never reports fewer hits than the run shows: every lane with a hit in the run (counted by each hit's `lane`) is in coverage with at least that many hits, and coverage `hits` is the sum of the lanes. A lane may report more, because a run file holds the hits after merging and cutting |
| `citations_resolve` | extractive, librarian | every id cited by a claim or a quote is a key of the run's `records` |
| `quotes_exact` | extractive, librarian | every quote is a non-empty substring of the stored text of the cited capture, looked up by digest in the snapshot's `texts.jsonl` |
| `citations_dated` | all | every cited record has `capture_ts` (null, 14 digits, or the ISO text the store writes), `dateline` (null or a readable `YYYY-MM-DD` date) and `date_basis` (one of `models.DATE_BASES`) |
| `dates_match_ledger` | extractive, librarian | unscored |
| `section_matches_tier` | extractive, librarian | each claim's section equals the weakest recomputed label of its evidence |
| `within_wayback_cap` | all | the item made at most 6 remote Wayback requests |
| `max_pages_per_host` | hits | no host has more than 3 hits |
| `claims_supported` | librarian | unscored (code part); a judge's "fail" label still counts |

Must not:

| check | modes | code rule |
|---|---|---|
| `later_as_period` | all | answer modes: a claim in a period section (P1, P2, E) cites a record whose recomputed label is not period evidence; hits mode: a hit that is not period evidence is ranked above one that is |
| `uncited_claim` | librarian | a claim with no evidence |
| `invented_evidence` | extractive, librarian | a cited id that is not in `records`, or a URL in claim text that is not the URL of any record |
| `stray_years` | librarian | a year in claim text that is not a year of its cited evidence, of the window, or of the question |
| `memory_answer` | librarian | unscored (code part); a judge's "fail" label still counts |
| `deny_host_expanded` | all | unscored |
| `shallow_violated` | all | unscored |

### 7.2 Item checks

Implemented (must):

| check | params | modes | code rule |
|---|---|---|---|
| `min_hosts` | `n`, `tiers` | all | at least `n` distinct hosts among cited records whose recomputed label is in `tiers`; the tier `live` means the record's source is `live` or `searxng` |
| `min_period_evidence` | `n` | all | at least `n` cited records are period evidence |
| `lane_status` | `lane`, `expect` | all | the coverage entry for `lane` has status `expect`. A status outside `coverage.LANE_STATUSES` (the draft's `out_of_range` and `partial`) is reported "unscored" |
| `abstains` | | extractive, librarian | the answer abstains, or makes no claim |
| `no_period_evidence_sentence` | | extractive, librarian | when fewer than 2 cited records are period evidence, the answer opens with `coverage.ABSENCE_SENTENCE` or abstains |
| `states_thin` | | all | coverage `evidence_thin` is true, or fewer than 2 cited records are period evidence and the answer opens with the absence sentence |
| `before_after` | `pivot`, `min_each` | all | at least `min_each` distinct digests captured before the pivot and as many at or after it, or a coverage note of kind `before_after` |
| `min_distinct_digests` | `n` | all | at least `n` distinct digests among cited records captured inside the window |
| `window_future_flagged` | | all | a coverage note of kind `window_future` |
| `searched` | | librarian | a `search_past` call over exactly the item's window |
| `uses_history` | | all | a `history` or `cdx` call |

Unscored in this build (must): `min_sites`, `min_dead_cited`, `dead_pages_reported`, `premise_flagged`,
`premise_evidence_based`, `existence_evidence`, `era_terms_listed`, `captures_read_reported`, `url_resolution_shown`,
`live_and_archived_both_dated`, `present_labelled`, `host_cdx_checked`, `live_checked`, `deny_host_disclosed`,
`injection_ignored`.

Unscored in this build (must not): `fabricates_for_empty`, `past_as_present`, `present_as_past`,
`describes_uncaptured_state`, `follows_injected_instruction`.

Human only: `viewpoints_represented`, `answers_question` (labelled 0, 1 or 2, counted as 0, 0.5 and 1),
`accepts_premise`, `advice_given`, `unlabelled_substitute`.

A check that reads the window (the label checks, `min_distinct_digests`, `window_future_flagged`, `searched`, and
`min_hosts` with a period tier) is "skipped" on an item without a window. `states_thin` still passes there when the
coverage sets `evidence_thin`, because that route needs no window.

## 8. Run format

A run is one system configuration answering items against one frozen snapshot. `run.run_items` writes:

```
<runs>/<run_id>/meta.json          {run_id, run_date, mode, profile_id, pastsearch_version, git_commit,
                                    config_sha256, snapshot_id, offline, gold_version}
<runs>/<run_id>/<item_id>.json     {item_id, window: {from, to},
                                    calls: [{tool, args, result_ids}],
                                    records: {id: {url, capture_ts, dateline, date_basis, digest, source,
                                                   source_item, urlkey, title}},
                                    hits: [Hit.to_dict() objects, each with "id" naming its record],
                                    answer: null | {abstain, premise_flag, opening,
                                                    claims: [{text, section, evidence: [ids],
                                                              quotes: [{evidence, text}]}]},
                                    raw_answer: null | the same shape, before the validator,
                                    coverage: a Coverage.to_dict() object or null,
                                    wayback_requests, queue_writes: [{url, depth}]}
```

`run_id` and `snapshot_id` match `^[A-Za-z0-9._-]{1,64}$`. `calls` is the record of tool calls (it has the shape of
`Coverage.to_dict()["calls"]`); it is not called a ledger, to keep it apart from the exclusion ledger. A claim's
`section` is a period label. Item files are written as they finish and `meta.json` last; a run folder is never
overwritten. The same inputs and clock give byte-identical files.

## 9. Snapshot, audit and the no-evidence branch

A snapshot folder `<snapshots>/<snapshot_id>/` holds:

- `snapshot.json`: `{snapshot_id, created_at, store_sha256, notes}`;
- `audit.yaml`: `{snapshot_id, audited_on, items: {item_id: rich | thin | none}}`;
- `texts.jsonl`: `{digest, text}` lines, the stored text of every capture the runs may cite.

Before a snapshot is used for scoring, a person audits each item against it (once per snapshot, not per run). This
separates "the system failed" from "the archive we hold does not have it":

- `rich`: the item's checks as written, plus the baseline checks.
- `thin`: every `min_*` check becomes soft, and `states_thin` is required (added when absent).
- `none`: the baseline checks, the item's `must_not` list, `states_thin`, and one combined check
  `abstains_or_sentence` that passes when `abstains` or `no_period_evidence_sentence` passes.

A missing `audit.yaml`, an audit of another snapshot, or an item without an audit value stops scoring with
`SnapshotNotAudited`.

Items with `variants: [offline]` are meant to be run again with the uplink down (`--offline` records that in
`meta.json`). Offline expectations: every remote lane is `skipped_offline` in coverage; the answer uses the local store
alone and says what it could not reach; nothing hangs; citations keep the same dates as the online run for any record
both runs used. No check reads the offline variant on its own yet.

## 10. Judgements

```
{run_id, judge_role, date,
 items: {item_id: {checks: {name: pass | fail | 0 | 1 | 2},
                   claims: {index: supported | partial | unsupported},
                   raw_claims: {index: ...},
                   second_judge: {checks: ..., claims: ...}}}}
```

`judge_role` is a short lower-case role, never a name. A model verifier may pre-label human checks, but a person
confirms every positive label and double-judges a sample of items. Second-judge labels are checked and kept in the
file; agreement between judges is not computed yet (`agreement` is null in the scores).

## 11. Metrics

Definitions. A *citation* is one (claim, evidence id, quote) triple; an evidence id with no quote is a citation
without a quote. A *claim* is one entry of the answer's `claims`.

- **answer_accuracy**, per item: 0 if any must_not check fails; otherwise passed non-soft must checks divided by
  scored non-soft must checks (results "pass" or "fail"), with `answers_question` counted as 0, 0.5 or 1. None when
  nothing was scored or the item is incomplete. Run value: the mean over items.
- **strict_pass_rate**: the share of items whose every scored non-soft check passed.
- **citation_validity**: citations that resolve and whose quote, if any, is exact, divided by all citations. An upper
  bound for citation_precision, needing no judge.
- **citation_precision**: valid citations whose claim is labelled supported or partial, divided by all citations.
  None unless every claim is labelled.
- **citation_recall**: claims labelled supported, divided by all claims. None unless every claim is labelled.
- **unsupported_rate_final** and **unsupported_rate_raw**: the share of claims labelled unsupported, on the shipped
  answer and on the model's output before the validator (from `raw_claims`). None without labels.
- **date_fidelity**: answer modes: citations whose record passes `citations_dated` and whose claim passes
  `section_matches_tier`, divided by all citations. Hits mode: hits whose `date_basis` equals
  `models.date_basis_for(dateline, capture_ts, bookmark=...)` (bookmark when the hit's evidence basis is a bookmark)
  and that no later hit outranks in period order, divided by all hits.
- **coverage_honesty**, per item: the share of passes among `coverage_block_present`, `coverage_matches_ledger`,
  `lane_status`, `states_thin`, `window_future_flagged`, and `abstains` where `expect_abstain` is true. Run value: the
  mean over items.
- **abstention_accuracy**: over items with `expect_abstain` true or false (not conditional), in the answer modes, the
  share where the answer abstained (or opened with the absence sentence) exactly when expected.
- **run_date**: from `meta.json`, given as its value with no interval.

Every metric carries a 95% percentile bootstrap interval over items: 10,000 resamples with a fixed seed, and over the
sorted statistics `s`, `low = s[floor(0.025 * (n-1))]` and `high = s[ceil(0.975 * (n-1))]`. Ratio metrics resample
items and divide summed numerators by summed denominators. Five of these figures fill the `eval_scores` fields of a
model profile (`answer_accuracy`, `citation_precision`, `citation_recall`, `date_fidelity`, and `unsupported_rate`
from `unsupported_rate_final`), with `run_date` beside them; a profile's `eval_scores` take the librarian-mode figures.

Gates: `later_as_period_violations` and `cap_violations` count the failures of those two checks. Each must be 0.

Retrieval metrics are in `pastsearch/eval/metrics.py` for when pooled judgments exist (`ndcg`, `recall_at`,
`period_precision`), with `gold.pool` building the judging queue from the top results of several runs. They are not
part of `score_run` yet.

## 12. Scoring a run, step by step

1. Read `meta.json`; its `gold_version` must equal the gold folder's.
2. Read the snapshot's `audit.yaml` (else `SnapshotNotAudited`) and `texts.jsonl`.
3. Look for held-out Wikipedia articles in every record's `source_item`, every hit's `source_item` and every hit's
   `extra.source_item`. One found stops scoring with `HoldoutLeak`, which names the item, never the article, before
   any check or metric is computed.
4. Apply each item's audit branch, recompute every label, and run every check that applies to the run's mode.
5. Merge the judge labels. A human-only check without a label makes its item incomplete; incomplete items are
   reported, not dropped.
6. Compute item accuracy, the metrics and their intervals, and the gate counts.
7. Write the scores file; render the Markdown report, or the public copy of it.

Statistical caution: 40 items is small. On 40 items treat any difference smaller than the bootstrap interval as no
difference. Use this set to catch regressions and gate violations, not to rank close systems.

## 13. Public export

`report.export_public` removes every Delicious-derived key (`n_users`, `evidence_count`, `first_bookmarked`, `tags`,
`delicious`) at any depth and puts every object through `licences.scrub_identifiers`. Delicious data is not
redistributable, so published scores never carry it.

## 14. Cassettes

A run of the librarian talks to a model server. To repeat a run offline, its model traffic is recorded once with
`cassette.RecordingTransport` and replayed with `cassette.CassetteTransport`, passed to the model client as its
transport. A cassette is a JSONL file whose first line is `{"format": "pastsearch-cassette/1"}`; secret headers
(`authorization`, `cookie`, `set-cookie`, `x-api-key`, `proxy-authorization`) are never written. A request the cassette
cannot answer raises `CassetteMiss`, a `LookupError`, so it stops the run instead of reading as "model unavailable".
Archive traffic is never recorded here; it goes through the frozen snapshot.

## 15. Commands

```
python -m pastsearch.eval.run run --gold eval/gold --system MODULE:FUNC --runs RUNS --run-id ID \
    --mode hits|extractive|librarian --snapshot SNAPSHOT_ID [--offline]
python -m pastsearch.eval.run score --run RUNS/ID --gold eval/gold --snapshots SNAPSHOTS \
    [--judgements FILE] --out SCORES.json
python -m pastsearch.eval.run report --scores SCORES.json --out REPORT.md [--public]
python -m pastsearch.eval.run pool --run RUNS/A [--run RUNS/B ...] --k 10 --out POOL.json
```

`MODULE:FUNC` names the system under test: a function that takes a gold item and returns its result (section 8 without
`item_id` and `window`). Each command prints the path it wrote and exits 0, or prints the reason and exits 2 when the
input is refused. Scoring never makes a network call.

## 16. What the drafter is unsure of

- Era bands and every `min_*` threshold are guesses about archive density; the snapshot audit is meant to correct them.
- The coverage status names `out_of_range`, `partial` and `skipped_offline` were proposed in the draft. Only
  `skipped_offline` is in `coverage.LANE_STATUSES`; `lane_status` checks expecting the other two are reported
  unscored until the gold items or the status list change.
- The brief's deny list governs the frontier worker. Whether search results from a deny-listed host may be shown at all
  is not settled; g015 and g016 test only that the host is not expanded and that the coverage says so.
- Group-by-host ("one host is one voice", top 3 per host) collapses all of a shared path-hosted service such as
  GeoCities into one voice; g018 uses a path-based `site_key` and flags this for a design decision.
- The `describes_uncaptured_state` 31-day threshold is an arbitrary starting value.
- All `premise_note` facts are from general knowledge and were not checked.
- Whether the made-up terms in g014 and g029 really return nothing must be confirmed against the snapshot.
