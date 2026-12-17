# Adding a lane

Status: **being built.** The lane interface is being written by the retrieval stage right now. This page describes the design it follows. Names and signatures may still change before it is merged, and none of the lane modules named here is in this repository yet.

## What a lane is

A lane is one source of search results: the local store, a bookmark collection, another web archive's search, a discussion site's search. Given a query and a window of dates, a lane returns hits, and it always returns a status saying whether it searched, and if not, why. The coverage statement of every answer is written from those statuses, so a lane that was skipped is named, never silently left out.

The four lanes of the first build are the local store, Delicious bookmarks, Arquivo.pt and Hacker News. All of them live in pastsearch/lanes/ (being built).

## The interface

The package pastsearch/lanes/__init__.py (being built) defines:

- **LaneResult**: the hits, a status from the fixed list in pastsearch/coverage.py (`LANE_STATUSES`: searched, skipped for being offline, for the daily budget or for the per-answer cap, not enabled, not ingested, and so on), a short fixed reason, the window actually searched, the time taken and notes for the coverage statement. Hits are allowed only when the status is "searched".
- **Lane**: a protocol with three attributes and two methods:
  - `name`: the lane's name;
  - `source_id`: the source's id in pastsearch/data/sources.json;
  - `remote`: whether searching it sends anything over the network;
  - `available(app)`: `(True, "")`, or `(False, reason)` when the lane is turned off in the configuration or has no data ingested yet;
  - `search(query, date_from, date_to, limit)`: a LaneResult. Bad arguments (an empty or over-long query, a limit out of range, a bad window) raise ValueError.
- **build(app, mode)**: one plan per registered lane, never skipping one silently. A lane whose licence does not allow it in the mode becomes "not enabled" with the reason "licence"; a lane that reports itself unavailable becomes "not enabled" or "not ingested". The licence and mode decision is made here, in one place, not in each lane.
- **result_from_exception**: turns an error a lane caught (offline, cap reached, budget used up, rate limited, time-out) into a LaneResult with a fixed reason. The exception's own text is never shown, because it may hold an address.

## Steps to add a lane

These steps will apply once the interface above is merged.

1. **Record the source and its licence.** Add an entry to pastsearch/data/sources.json: name, licence, licence URL, whether rows may be redistributed, whether commercial use is allowed, and whether the lane may be served in shared mode. Leave `terms_checked_on` empty until a person has read the source's terms. A source with unknown terms is refused for anything that redistributes it, and a source that must stay on the operator's machine is served in local mode only.
2. **Add the source to the result model** if it is new: the source names live in pastsearch/models.py.
3. **Write the lane module** in pastsearch/lanes/ (being built), with a class that has `name`, `source_id`, `remote`, `available` and `search`, and register it by name in the lane table of pastsearch/lanes/__init__.py (being built). The table imports lane classes lazily.
4. **Send remote requests only through Net** (pastsearch/net.py). Pace the lane with a configured rate (at most 5 requests a second for any public archive, lower by default), and add an `enable_<lane>` switch to the configuration. Never call an undocumented endpoint.
5. **Keep the rules every lane follows.** Every row passes the exclusion ledger before it is merged. Period labels come from pastsearch/dating.py, voices from pastsearch/voice.py, and the licence gate from pastsearch/licences.py, applied by the shared pipeline, never by the lane's own logic. A lane never decides that something did not exist: an empty result is "searched" with no hits.
6. **Test it offline.** Use `httpx.MockTransport` with invented answers on example.com addresses, an injected clock, and no real waiting. Cover each status the lane can return, a bad window, an excluded row, the licence gate in shared and local mode, and a "no socket" test. See [CONTRIBUTING.md](../CONTRIBUTING.md).

## What a lane must never do

- Send a request outside Net, or more than the per-answer cap allows.
- Return a row the exclusion ledger names, or a row the licence gate refuses for the mode.
- Put an exception's text, a URL with a query or a secret into a reason or a note.
- Report an absence as a fact. Coverage carries the fixed sentence instead: "No evidence was found in the sources searched. That is not evidence that none existed."
