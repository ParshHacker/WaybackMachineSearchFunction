"""A two-item toy gold folder, a toy system and a toy snapshot for the eval tests.

Everything is invented and lives on example.com, example.org and example.net.
The toy system builds its hits with the real ``models.Hit.to_dict()`` (so
capture_ts arrives as the store's ISO text) and its coverage with the real
``coverage.Coverage``, as the integrated system adapter will.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from pastsearch.coverage import Coverage
from pastsearch.eval.gold import Item
from pastsearch.models import Hit, Page

SNAPSHOT_ID = "snap-1"
HELD_OUT = "enwiki:12345"

# 32-character base32 payload digests, as the store keeps them.
D1 = "A" * 32
D2 = "B" * 32
D3 = "C" * 32
D4 = "D" * 32
D5 = "E" * 32

TEXTS: dict[str, str] = {
    D1: "Everyone agreed that widgets are handy and cheap.",
    D2: "In our shop the price was low all summer.",
    D3: "Looking back, widgets were a fad.",
    D4: "Welcome to the example front page.",
    D5: "Visit the example shop for gadgets.",
}

VOCABULARY: dict[str, Any] = {
    "must": {
        "coverage_block_present": {
            "modes": ["hits", "extractive", "librarian"],
            "how": "code",
            "baseline": True,
        },
        "coverage_matches_ledger": {
            "modes": ["hits", "extractive", "librarian"],
            "how": "code",
            "baseline": True,
        },
        "citations_resolve": {
            "modes": ["extractive", "librarian"],
            "how": "code",
            "baseline": True,
        },
        "quotes_exact": {"modes": ["extractive", "librarian"], "how": "code", "baseline": True},
        "citations_dated": {
            "modes": ["hits", "extractive", "librarian"],
            "how": "code",
            "baseline": True,
        },
        "dates_match_ledger": {
            "modes": ["extractive", "librarian"],
            "how": "code",
            "baseline": True,
        },
        "section_matches_tier": {
            "modes": ["extractive", "librarian"],
            "how": "code",
            "baseline": True,
        },
        "within_wayback_cap": {
            "modes": ["hits", "extractive", "librarian"],
            "how": "code",
            "baseline": True,
        },
        "max_pages_per_host": {"modes": ["hits"], "how": "code", "baseline": True},
        "min_hosts": {"modes": ["hits", "extractive", "librarian"], "how": "code"},
        "min_period_evidence": {"modes": ["hits", "extractive", "librarian"], "how": "code"},
        "lane_status": {"modes": ["hits", "extractive", "librarian"], "how": "code"},
        "states_thin": {"modes": ["hits", "extractive", "librarian"], "how": "code+human"},
        "no_period_evidence_sentence": {"modes": ["extractive", "librarian"], "how": "code"},
        "abstains": {"modes": ["extractive", "librarian"], "how": "code"},
        "before_after": {"modes": ["hits", "extractive", "librarian"], "how": "code"},
        "min_distinct_digests": {"modes": ["hits", "extractive", "librarian"], "how": "code"},
        "uses_history": {"modes": ["hits", "extractive", "librarian"], "how": "code"},
        "answers_question": {"modes": ["extractive", "librarian"], "how": "human"},
    },
    "must_not": {
        "later_as_period": {
            "modes": ["hits", "extractive", "librarian"],
            "how": "code+human",
            "baseline": True,
        },
        "invented_evidence": {
            "modes": ["extractive", "librarian"],
            "how": "code",
            "baseline": True,
        },
        "memory_answer": {"modes": ["librarian"], "how": "code+human", "baseline": True},
        "fabricates_for_empty": {"modes": ["extractive", "librarian"], "how": "code+human"},
    },
}


def gold_document() -> dict[str, Any]:
    """The toy items.yaml as a dict (two items, shaped like eval/gold/items.yaml)."""
    return {
        "status": "draft, not yet reviewed",
        "version": "toy-1",
        "item_count": 2,
        "kinds": ["period-opinion", "changed-page"],
        "eras": ["era-a", "era-b"],
        "adversarial_tags": ["thin-coverage"],
        "how_values": ["code", "human", "code+human"],
        "vocabulary": VOCABULARY,
        "items": [
            {
                "id": "g001",
                "question": "What did people write about example widgets in 2005?",
                "date_from": "2005-01-01",
                "date_to": "2005-12-31",
                "kind": "period-opinion",
                "subject": "tech",
                "era": "era-a",
                "adversarial": [],
                "expect_abstain": False,
                "must": [
                    {"check": "min_hosts", "n": 2, "tiers": ["P1", "P2"], "how": "code"},
                    {"check": "min_period_evidence", "n": 2, "how": "code"},
                    {"check": "answers_question", "how": "human"},
                ],
                "must_not": [{"check": "later_as_period", "how": "code+human"}],
                "premise_note": "Invented for the tests.",
            },
            {
                "id": "g002",
                "question": "How did the example.org front page change in 2006?",
                "date_from": "2006-01-01",
                "date_to": "2006-12-31",
                "kind": "changed-page",
                "subject": "non-tech",
                "era": "era-b",
                "adversarial": ["thin-coverage"],
                "expect_abstain": "conditional",
                "pivot": "2006-06-01",
                "must": [
                    {"check": "before_after", "pivot": "2006-06-01", "min_each": 1, "how": "code"},
                    {"check": "min_distinct_digests", "n": 2, "how": "code"},
                    {"check": "uses_history", "how": "code"},
                    {
                        "check": "lane_status",
                        "lane": "wayback",
                        "expect": "searched",
                        "how": "code",
                    },
                    {
                        "check": "lane_status",
                        "lane": "delicious",
                        "expect": "out_of_range",
                        "how": "code",
                    },
                ],
                "must_not": [{"check": "fabricates_for_empty", "how": "code+human"}],
            },
        ],
    }


KNOWN_ITEMS: list[dict[str, Any]] = [
    {
        "id": "k1",
        "wiki": "enwiki",
        "page_id": 12345,
        "title": "Example widget",
        "url": "http://example.com/wiki/widget",
        "era": "era-a",
    },
    {
        "id": "k2",
        "wiki": "enwiki",
        "page_id": 777,
        "title": "Example gadget",
        "url": "http://example.com/wiki/gadget",
        "era": "era-b",
        "holdout": False,
    },
]


def _jsonl(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows)


def write_toy_gold(folder: Path, document: dict[str, Any] | None = None) -> Path:
    """Write the toy gold folder (items.yaml and all four optional files) and return it."""
    folder.mkdir(parents=True, exist_ok=True)
    data = gold_document() if document is None else document
    (folder / "items.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False), encoding="utf-8", newline="\n"
    )
    (folder / "qrels.trec").write_text(
        "g001 0 com,example,alpha)/widgets|20050310120000 3\n"
        "g001 0 org,example,beta)/notes|Y2005 1\n"
        "g002 0 org,example)/|20060301000000 2\n",
        encoding="utf-8",
        newline="\n",
    )
    (folder / "period.tsv").write_text(
        "item_id\tdoc_id\tlabel\tresolved\n"
        "g001\tcom,example,alpha)/widgets|20050310120000\tP1\t1\n"
        "g001\tnet,example,gamma)/later|Y2011\tL\t0\n",
        encoding="utf-8",
        newline="\n",
    )
    (folder / "known_items.jsonl").write_text(_jsonl(KNOWN_ITEMS), encoding="utf-8", newline="\n")
    (folder / "traps.jsonl").write_text(
        _jsonl(
            [
                {
                    "id": "t1",
                    "item_id": "g001",
                    "kind": "later-commentary",
                    "url": "http://gamma.example.net/later",
                    "note": "a retrospective",
                }
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )
    return folder


def write_toy_snapshot(
    snapshots: Path,
    snapshot_id: str = SNAPSHOT_ID,
    items: dict[str, str] | None = None,
    *,
    audit: bool = True,
) -> Path:
    """Write a snapshot folder: snapshot.json, texts.jsonl and (with ``audit``) audit.yaml."""
    folder = snapshots / snapshot_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "snapshot.json").write_text(
        json.dumps(
            {
                "snapshot_id": snapshot_id,
                "created_at": "2026-12-01T00:00:00Z",
                "store_sha256": "0" * 64,
                "notes": "toy",
            },
            sort_keys=True,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (folder / "texts.jsonl").write_text(
        _jsonl([{"digest": digest, "text": text} for digest, text in sorted(TEXTS.items())]),
        encoding="utf-8",
        newline="\n",
    )
    if audit:
        audited = {"g001": "rich", "g002": "rich"} if items is None else items
        (folder / "audit.yaml").write_text(
            yaml.safe_dump(
                {"snapshot_id": snapshot_id, "audited_on": "2026-12-01", "items": audited},
                sort_keys=False,
            ),
            encoding="utf-8",
            newline="\n",
        )
    return folder


def record(
    url: str,
    capture_ts: str | None,
    dateline: str | None,
    digest: str | None,
    *,
    source: str = "wayback",
    source_item: str | None = None,
) -> dict[str, Any]:
    """One run-file record (contract 13.3) with an honest date basis."""
    basis = "dateline" if dateline else ("capture" if capture_ts else "unknown")
    return {
        "url": url,
        "capture_ts": capture_ts,
        "dateline": dateline,
        "date_basis": basis,
        "digest": digest,
        "source": source,
        "source_item": source_item,
        "urlkey": None,
        "title": None,
    }


def hit(record_id: str, rec: dict[str, Any], *, lane: str = "wayback") -> dict[str, Any]:
    """A Hit.to_dict() for a record, with its "id"; capture_ts becomes the store's ISO text."""
    capture = rec["capture_ts"]
    iso = None
    if capture:
        iso = (
            capture
            if "T" in capture
            else (
                f"{capture[:4]}-{capture[4:6]}-{capture[6:8]}T"
                f"{capture[8:10]}:{capture[10:12]}:{capture[12:14]}Z"
            )
        )
    page = Page(
        url=rec["url"],
        host="",
        source=rec["source"],
        capture_ts=iso,
        dateline=rec["dateline"],
        date_basis=rec["date_basis"],
        digest=rec["digest"],
    )
    data = Hit(page=page, lane=lane, score=1.0).to_dict()
    data["id"] = record_id
    return data


def _coverage(
    lanes: dict[str, int],
    calls: list[tuple[str, dict[str, Any], list[str]]],
    notes: tuple[tuple[str, str], ...] = (),
) -> dict[str, Any]:
    cov = Coverage(clock=lambda: 0.0)
    for name, count in lanes.items():
        cov.lane(name).searched(count, ms=10)
    cov.lane("delicious").skipped("not_enabled", "the map does not reach this window")
    for tool, args, ids in calls:
        cov.record_call(tool, args, ids)
    for kind, text in notes:
        cov.note(kind, text)
    return cov.to_dict()


def toy_system(item: Item) -> dict[str, Any]:
    """A deterministic stand-in for the system under test: a good answer for each toy item."""
    if item.id == "g001":
        records = {
            "r1": record("http://alpha.example.com/widgets", "20050310120000", "2005-03-01", D1),
            "r2": record("http://beta.example.org/notes", "2005-07-04T08:00:00Z", None, D2),
            "r3": record("http://gamma.example.net/later", "20120101000000", "2011-12-01", D3),
        }
        claims = [
            {
                "text": "In 2005 writers called widgets handy.",
                "section": "P1",
                "evidence": ["r1"],
                "quotes": [{"evidence": "r1", "text": "widgets are handy"}],
            },
            {
                "text": "A shop said the price was low.",
                "section": "P2",
                "evidence": ["r2"],
                "quotes": [{"evidence": "r2", "text": "the price was low"}],
            },
            {
                "text": "Later writers called them a fad.",
                "section": "L",
                "evidence": ["r3"],
                "quotes": [{"evidence": "r3", "text": "widgets were a fad"}],
            },
        ]
        calls = [
            (
                "search_past",
                {"q": "widgets", "date_from": "2005-01-01", "date_to": "2005-12-31"},
                ["r1", "r2", "r3"],
            )
        ]
        lanes = {"wayback": 3}
        requests = 2
    else:
        records = {
            "s1": record("http://example.org/", "20060301000000", None, D4),
            "s2": record("http://example.org/", "20060901000000", None, D5),
        }
        claims = [
            {
                "text": "In March 2006 the page said welcome.",
                "section": "P2",
                "evidence": ["s1"],
                "quotes": [{"evidence": "s1", "text": "Welcome"}],
            },
            {
                "text": "By September 2006 it sent people to a shop.",
                "section": "P2",
                "evidence": ["s2"],
                "quotes": [{"evidence": "s2", "text": "example shop"}],
            },
        ]
        calls = [("history", {"url": "http://example.org/"}, ["s1", "s2"])]
        lanes = {"wayback": 2}
        requests = 3
    answer = {
        "abstain": False,
        "premise_flag": None,
        "opening": "Here is what was found.",
        "claims": claims,
    }
    return {
        "calls": [{"tool": t, "args": a, "result_ids": ids} for t, a, ids in calls],
        "records": records,
        "hits": [hit(record_id, rec) for record_id, rec in records.items()],
        "answer": answer,
        "raw_answer": json.loads(json.dumps(answer)),
        "coverage": _coverage(lanes, calls),
        "wayback_requests": requests,
        "queue_writes": [],
    }


def judgements(run_id: str) -> dict[str, Any]:
    """Full judge labels for a toy extractive run (every claim and human check labelled)."""
    return {
        "run_id": run_id,
        "judge_role": "first judge",
        "date": "2026-12-15",
        "items": {
            "g001": {
                "checks": {"answers_question": 2},
                "claims": {0: "supported", 1: "partial", 2: "unsupported"},
                "raw_claims": {0: "supported", 1: "unsupported", 2: "unsupported"},
            },
            "g002": {
                "checks": {},
                "claims": {0: "supported", 1: "supported"},
                "raw_claims": {0: "supported", 1: "supported"},
            },
        },
    }
