"""Tests for pastsearch.eval.gold: loading and checking a gold folder, holdout ids, doc ids, pools."""

from __future__ import annotations

import copy
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from pastsearch.eval import gold
from tests import eval_helpers as h

ROOT = Path(__file__).resolve().parents[1]


def _write(tmp_path: Path, document: dict[str, Any]) -> Path:
    folder = tmp_path / "gold"
    folder.mkdir(exist_ok=True)
    (folder / "items.yaml").write_text(
        yaml.safe_dump(document, sort_keys=False), encoding="utf-8", newline="\n"
    )
    return folder


def _doc() -> dict[str, Any]:
    return copy.deepcopy(h.gold_document())


# ------------------------------------------------------------ packaged file


def test_the_packaged_items_yaml_loads() -> None:
    data = gold.load_gold(ROOT / "eval" / "gold")
    assert data.status == "draft, not yet reviewed"
    assert data.version == "0.1-draft"
    assert len(data.items) == 40
    assert [item.id for item in data.items] == [f"g{n:03d}" for n in range(1, 41)]
    g010 = data.item("g010")
    assert g010.window == ("2010-01-01", "2011-12-31")
    assert g010.pivot == "2011-04-01"
    before_after = next(c for c in g010.must if c.check == "before_after")
    assert before_after.soft is True
    assert before_after.params == {"pivot": "2011-04-01", "min_each": 1}
    assert data.item("g037").window == (None, None)
    assert data.item("g007").expect_abstain == "conditional"
    assert data.vocabulary["later_as_period"]["kind"] == "must_not"
    assert data.vocabulary["max_pages_per_host"]["modes"] == ("hits",)
    assert data.vocabulary["coverage_block_present"]["baseline"] is True


def test_the_packaged_items_yaml_keeps_the_draft_comments() -> None:
    text = (ROOT / "eval" / "gold" / "items.yaml").read_text(encoding="utf-8")
    assert text.startswith("# Status: draft, not yet reviewed\n")
    assert chr(0x2014) not in text


# ------------------------------------------------------------------ toy gold


def test_the_toy_gold_folder_loads_every_optional_file(tmp_path: Path) -> None:
    data = gold.load_gold(h.write_toy_gold(tmp_path / "gold"))
    assert [item.id for item in data.items] == ["g001", "g002"]
    item = data.item("g001")
    assert item.must[0] == gold.Check(
        check="min_hosts", how="code", soft=False, params={"n": 2, "tiers": ("P1", "P2")}
    )
    assert item.must_not[0].how == "code+human"
    assert data.qrels["g001"]["com,example,alpha)/widgets|20050310120000"] == 3
    assert data.period["g001"]["net,example,gamma)/later|Y2011"] == ("L", False)
    assert data.known_items[1]["holdout"] is False
    assert data.known_items[0]["holdout"] is True
    assert data.traps[0]["item_id"] == "g001"


def test_item_lookup_refuses_an_unknown_id(tmp_path: Path) -> None:
    data = gold.load_gold(h.write_toy_gold(tmp_path / "gold"))
    with pytest.raises(ValueError, match="g099"):
        data.item("g099")


def test_a_check_entry_without_how_takes_the_vocabulary_value(tmp_path: Path) -> None:
    doc = _doc()
    del doc["items"][0]["must_not"][0]["how"]
    data = gold.load_gold(_write(tmp_path, doc))
    assert data.item("g001").must_not[0].how == "code+human"


def test_a_yaml_date_object_becomes_iso_text(tmp_path: Path) -> None:
    folder = _write(tmp_path, _doc())
    text = (folder / "items.yaml").read_text(encoding="utf-8")
    assert "date_from: '2005-01-01'" in text
    unquoted = text.replace("'2005-01-01'", "2005-01-01")
    assert isinstance(yaml.safe_load(unquoted)["items"][0]["date_from"], date)
    (folder / "items.yaml").write_text(unquoted, encoding="utf-8")
    assert gold.load_gold(folder).item("g001").date_from == "2005-01-01"


def _broken(change: str) -> dict[str, Any]:
    doc = _doc()
    first = doc["items"][0]
    if change == "top_key":
        doc["extra"] = 1
    elif change == "item_key":
        first["colour"] = "red"
    elif change == "check_key":
        first["must"][0]["weight"] = 2
    elif change == "vocab_key":
        doc["vocabulary"]["must"]["abstains"]["weight"] = 1
    elif change == "duplicate_id":
        doc["items"][1]["id"] = "g001"
    elif change == "item_count":
        doc["item_count"] = 3
    elif change == "check_name":
        first["must"].append({"check": "reads_minds", "how": "code"})
    elif change == "wrong_list":
        first["must"].append({"check": "later_as_period", "how": "code"})
    elif change == "kind":
        first["kind"] = "gossip"
    elif change == "era":
        first["era"] = "era-z"
    elif change == "tag":
        first["adversarial"] = ["sneaky"]
    elif change == "date":
        first["date_from"] = "the spring"
    elif change == "window_order":
        first["date_from"], first["date_to"] = "2006-01-01", "2005-01-01"
    elif change == "expect_abstain":
        first["expect_abstain"] = "maybe"
    elif change == "id_shape":
        first["id"] = "item1"
    elif change == "missing_param":
        del first["must"][0]["n"]
    elif change == "bad_tier":
        first["must"][0]["tiers"] = ["P9"]
    elif change == "how":
        first["must"][0]["how"] = "magic"
    elif change == "soft":
        first["must"][0]["soft"] = "yes"
    elif change == "pivot":
        doc["items"][1]["must"][0]["pivot"] = "soon"
    elif change == "missing_key":
        del first["question"]
    return doc


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("top_key", "unknown key 'extra'"),
        ("item_key", "item g001: unknown key 'colour'"),
        ("check_key", r"item g001 must\[0\]: unknown key 'weight'"),
        ("vocab_key", "unknown key 'weight'"),
        ("duplicate_id", "item g001: duplicate id"),
        ("item_count", "item_count"),
        ("check_name", "reads_minds"),
        ("wrong_list", "must_not check"),
        ("kind", "item g001 kind"),
        ("era", "item g001 era"),
        ("tag", "item g001 adversarial tag"),
        ("date", "item g001 date_from"),
        ("window_order", "item g001"),
        ("expect_abstain", "item g001 expect_abstain"),
        ("id_shape", "id must match"),
        ("missing_param", "needs the parameter 'n'"),
        ("bad_tier", "tiers"),
        ("how", "how must be one of"),
        ("soft", "soft must be true or false"),
        ("pivot", "item g002 must"),
        ("missing_key", "item g001: missing key 'question'"),
    ],
)
def test_load_gold_names_the_item_and_key_of_every_fault(
    tmp_path: Path, change: str, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        gold.load_gold(_write(tmp_path, _broken(change)))


def test_before_after_without_any_pivot_is_refused(tmp_path: Path) -> None:
    doc = _doc()
    second = doc["items"][1]
    del second["pivot"]
    del second["must"][0]["pivot"]
    with pytest.raises(ValueError, match="before_after needs a pivot"):
        gold.load_gold(_write(tmp_path, doc))


@pytest.mark.parametrize(
    ("name", "content", "message"),
    [
        ("qrels.trec", "g001 0 com,example)/|Y2005\n", "qrels.trec line 1"),
        ("qrels.trec", "g001 1 com,example)/|Y2005 2\n", "qrels.trec line 1"),
        ("qrels.trec", "g001 0 com,example)/|Y2005 4\n", "grade"),
        ("qrels.trec", "g009 0 com,example)/|Y2005 1\n", "unknown item"),
        ("qrels.trec", "g001 0 com,example)/ 1\n", "doc_id"),
        ("qrels.trec", "g001 0 a|Y2005 1\ng001 0 a|Y2005 2\n", "twice"),
        ("period.tsv", "g001\ta|Y2005\tP7\t1\n", "label"),
        ("period.tsv", "g001\ta|Y2005\tP1\tyes\n", "resolved"),
        ("period.tsv", "g001 a|Y2005 P1 1\n", "four tab-separated"),
        ("known_items.jsonl", "not json\n", "known_items.jsonl line 1"),
        ("known_items.jsonl", '{"id": "k", "wiki": "enwiki", "page_id": 1, "x": 2}\n', "'x'"),
        ("known_items.jsonl", '{"id": "k", "wiki": "EN wiki", "page_id": 1}\n', "wiki"),
        ("known_items.jsonl", '{"id": "k", "wiki": "enwiki", "page_id": -1}\n', "page_id"),
        ("known_items.jsonl", '{"id": "k", "wiki": "enwiki", "page_id": 1, "era": "x"}\n', "era"),
        (
            "known_items.jsonl",
            '{"id": "k", "wiki": "enwiki", "page_id": 1, "holdout": 1}\n',
            "holdout",
        ),
        ("traps.jsonl", '{"id": "t", "item_id": "g050", "kind": "x"}\n', "unknown item"),
        ("traps.jsonl", "[1, 2]\n", "not a JSON object"),
    ],
)
def test_malformed_lines_in_the_optional_files_raise(
    tmp_path: Path, name: str, content: str, message: str
) -> None:
    folder = _write(tmp_path, _doc())
    (folder / name).write_text(content, encoding="utf-8", newline="\n")
    with pytest.raises(ValueError, match=message):
        gold.load_gold(folder)


def test_load_gold_refuses_missing_and_remote_folders(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="does not exist"):
        gold.load_gold(tmp_path / "nowhere")
    with pytest.raises(ValueError, match="remote inputs are refused"):
        gold.load_gold("https://example.com/gold")
    (tmp_path / "empty").mkdir()
    with pytest.raises(ValueError, match="no items.yaml"):
        gold.load_gold(tmp_path / "empty")


def test_invalid_yaml_is_reported_without_its_text(tmp_path: Path) -> None:
    folder = tmp_path / "gold"
    folder.mkdir()
    (folder / "items.yaml").write_text("status: [unclosed secret-token\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not valid YAML") as caught:
        gold.load_gold(folder)
    assert "secret-token" not in str(caught.value)


# ------------------------------------------------------------------ holdout


def test_holdout_ids_returns_only_held_out_articles(tmp_path: Path) -> None:
    folder = h.write_toy_gold(tmp_path / "gold")
    assert gold.holdout_ids(folder) == frozenset({h.HELD_OUT})


def test_holdout_ids_needs_only_known_items(tmp_path: Path) -> None:
    folder = tmp_path / "only"
    folder.mkdir()
    (folder / "known_items.jsonl").write_text(
        json.dumps({"id": "a", "wiki": "dewiki", "page_id": "42"})
        + "\n"
        + json.dumps({"id": "b", "wiki": "enwiki", "page_id": 7, "holdout": False})
        + "\n",
        encoding="utf-8",
    )
    assert gold.holdout_ids(folder) == frozenset({"dewiki:42"})
    (tmp_path / "none").mkdir()
    assert gold.holdout_ids(tmp_path / "none") == frozenset()


def test_holdout_ids_refuses_a_missing_folder(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        gold.holdout_ids(tmp_path / "missing")


# ------------------------------------------------------------------- doc ids


def test_doc_id_gives_one_id_for_both_capture_spellings() -> None:
    base = {"url": "http://www.example.com/A", "urlkey": "com,example)/a"}
    iso = gold.doc_id({**base, "capture_ts": "2009-05-01T12:30:00Z"})
    digits = gold.doc_id({**base, "capture_ts": "20090501123000"})
    assert iso == digits == "com,example)/a|20090501123000"


def test_doc_id_falls_back_to_the_guess_and_a_year() -> None:
    url = "http://www.example.com/A?b=2&a=1"
    assert gold.doc_id({"url": url, "evidence_date": "2004-02-03", "capture_ts": "2009"}) == (
        "com,example)/a?a=1&b=2|Y2004"
    )
    # A capture that is not exact gives no capture id, but still gives its year.
    assert gold.doc_id({"url": url, "urlkey": "com,example)/a", "capture_ts": "2009"}) == (
        "com,example)/a?a=1&b=2|Y2009"
    )
    assert gold.doc_id({"url": url, "dateline": "2007-06-01"}).endswith("|Y2007")


def test_doc_id_without_any_date_raises() -> None:
    with pytest.raises(ValueError, match="evidence_date"):
        gold.doc_id({"url": "http://example.com/"})
    with pytest.raises(ValueError, match="url"):
        gold.doc_id({"capture_ts": "2009-01-01"})
    with pytest.raises(ValueError):
        gold.doc_id({"url": "http://example.com/", "urlkey": "com example", "capture_ts": "2009"})


# ---------------------------------------------------------------------- pool


def test_pool_unions_the_top_k_ordered_by_best_rank_then_id() -> None:
    systems = {
        "one": {"g001": ["d", "a", "c", "x"], "g002": ["p"]},
        "two": {"g001": ["b", "d", "a", "y"]},
    }
    assert gold.pool(systems, k=3) == {"g001": ["b", "d", "a", "c"], "g002": ["p"]}


def test_pool_counts_a_repeated_doc_once_and_refuses_bad_shapes() -> None:
    assert gold.pool({"s": {"g001": ["a", "a", "b"]}}, k=2) == {"g001": ["a", "b"]}
    with pytest.raises(ValueError):
        gold.pool({"s": {"g001": "abc"}})
    with pytest.raises(ValueError):
        gold.pool({"s": {"g001": ["a"]}}, k=0)
