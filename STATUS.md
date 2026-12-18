# Status of this release (18 December 2026)

This is an early, unfinished release. It is published now so that anyone can use what works and carry on with what does not.

**What works on `main`.** The library and the command line, with about 5,300 offline tests passing: a polite client for the Wayback Machine's documented interfaces (one worker, fixed pacing, a daily cap, nothing retried), the fetch chain, search across lanes (the local store, Delicious bookmarks, Arquivo.pt, Hacker News) with Common Crawl index lookups, indexing of WARC and ARC files where they lie, ranking, timelines, trails, and short extractive answers whose citations are checked by code. The commands are `search-past`, `search`, `fetch`, `history`, `host-as-of`, `ingest-delicious` and `ingest-warc`. The side modules are in the package too (model profiles, the context packer, the claim checker, the evaluation harness, the topic index tools, licence detection), but most of them are not wired to commands yet.

**What has not been proven.** Every test runs offline, against recorded or made-up answers. This project has not yet sent one request to the Internet Archive or to any other outside service, so expect rough edges the first time it meets the live services. Before you send anything, put your own contact address in the configuration (see Configure in the README).

**What is not finished.** Each piece is on its own branch, as far as it got:

| Branch | What it holds | Where it stopped |
|---|---|---|
| `wip-join` | the side modules wired into the command line (`ingest-dmoz`, `ingest-wikipedia`, `topicindex`, `profile`, `cite`, `trail`, `eval`) | 3 tests fail in `tests/test_joins.py`; `MERGE_NOTES.md` lists the edits that were planned |
| `track-c` | the server: HTTP API, MCP tool, OpenAI-compatible endpoint, the companion page, a demo, deployment files | 6 of about 6,380 tests fail; never integrated or security-reviewed, so do not put it on a public address |
| `track-d` | lanes for nine more open repositories (arXiv, Chronicling America, Crossref, Gallica, MusicBrainz, NASA ADS, Open Library, Wellcome Collection, Wikisource) | written in the first minutes of that stage; untested as a set and unreviewed |

Not started: the adapters for open protocols (OPDS, OpenSearch, SRU, Memento and CDX servers, a declarative JSON mapping), the model-driven guide, media lookups, the open-licence export and the background worker.

The other sections of the README were written before the search stage landed. Where they disagree with this page, this page is right.
