"""Tests for pastsearch.priority: features, the rules, the tree model file, split_by_host."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import socket
from pathlib import Path
from typing import Any

import pytest

from pastsearch import priority
from pastsearch.priority import (
    FEATURES,
    MAX_TREE_DEPTH,
    PRIORITY_FORMAT,
    Priority,
    features,
    rule_score,
    split_by_host,
)

# ------------------------------------------------------------------ features


def test_constants_and_exports() -> None:
    assert PRIORITY_FORMAT == "pastsearch-priority/1"
    assert FEATURES == (
        "depth",
        "path_depth",
        "has_query",
        "evidence_count",
        "is_period_evidence",
        "quality",
        "from_blogroll",
        "host_pages_seen",
    )
    assert MAX_TREE_DEPTH == 64
    for name in priority.__all__:
        assert hasattr(priority, name)


def test_features_defaults() -> None:
    assert features({"url": "http://example.com/"}) == {
        "depth": 0.0,
        "path_depth": 0.0,
        "has_query": 0.0,
        "evidence_count": 0.0,
        "is_period_evidence": 0.0,
        "quality": 0.5,
        "from_blogroll": 0.0,
        "host_pages_seen": 0.0,
    }


def test_features_read_and_clamp_every_value() -> None:
    f = features(
        {
            "url": "https://example.org/a//b/c.html?x=1#frag",
            "depth": -4,
            "evidence_count": 5000,
            "label": "E",
            "quality": 7,
            "from_blogroll": "yes",
            "host_pages_seen": 10**9,
        }
    )
    assert f == {
        "depth": 0.0,
        "path_depth": 3.0,
        "has_query": 1.0,
        "evidence_count": 1000.0,
        "is_period_evidence": 1.0,
        "quality": 1.0,
        "from_blogroll": 1.0,
        "host_pages_seen": 100000.0,
    }
    assert all(isinstance(value, float) for value in f.values())
    assert list(f) == list(FEATURES)


def test_features_path_depth_and_query_without_a_scheme() -> None:
    f = features({"url": "example.net/one/two/"})
    assert (f["path_depth"], f["has_query"]) == (2.0, 0.0)
    assert features({"url": "http://example.net/p?"})["has_query"] == 0.0
    assert features({"url": "http://example.net/p#a?b"})["has_query"] == 0.0


@pytest.mark.parametrize(("label", "expected"), [("P1", 1.0), ("P2", 1.0), ("E", 1.0), ("P3", 0.0)])
def test_is_period_evidence_follows_dating(label: str, expected: float) -> None:
    assert features({"url": "http://example.com/", "label": label})["is_period_evidence"] == (
        expected
    )


@pytest.mark.parametrize(
    "candidate",
    [
        {},
        {"url": ""},
        {"url": 5},
        {"url": "http://example.com/", "depth": "deep"},
        {"url": "http://example.com/", "depth": [1]},
        {"url": "http://example.com/", "evidence_count": -1},
        {"url": "http://example.com/", "host_pages_seen": -5},
        {"url": "http://example.com/", "quality": "good"},
        {"url": "http://example.com/", "quality": float("nan")},
        {"url": "http://example.com/", "depth": float("inf")},
        {"url": "http://[::1/"},
    ],
)
def test_bad_candidates_raise(candidate: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        features(candidate)


def test_a_candidate_that_is_not_a_mapping_raises() -> None:
    with pytest.raises(ValueError):
        features([("url", "http://example.com/")])  # type: ignore[arg-type]


# --------------------------------------------------------------------- rules


@pytest.mark.parametrize(
    ("candidate", "expected"),
    [
        ({"url": "http://example.com/"}, 0.5),
        (
            {
                "url": "https://example.org/a/b?x=1",
                "depth": 2,
                "evidence_count": 3,
                "label": "P1",
                "quality": 0.9,
                "from_blogroll": True,
                "host_pages_seen": 500,
            },
            0.615,
        ),
        (
            {
                "url": "http://example.net/x?y=2",
                "depth": 10,
                "quality": 0.0,
                "host_pages_seen": 5000,
            },
            0.0,
        ),
        (
            {
                "url": "http://example.com/a",
                "depth": 1,
                "evidence_count": 1,
                "label": "E",
                "quality": 0.75,
            },
            0.67,
        ),
    ],
)
def test_rules_give_exact_values(candidate: dict[str, Any], expected: float) -> None:
    assert rule_score(features(candidate)) == expected
    assert Priority.rules().score(candidate) == expected


def test_rule_score_is_clamped_and_rounded() -> None:
    f = features({"url": "http://example.com/", "depth": 3, "quality": 0.0, "has_query": 1})
    f["has_query"] = 1.0
    f["host_pages_seen"] = 1000.0
    assert rule_score(f) == 0.0
    f = features({"url": "http://example.com/", "evidence_count": 1})
    assert rule_score(f) == round(0.5 + 0.1 / 5, 6)


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {**features({"url": "http://example.com/"}), "quality": float("nan")},
        {**features({"url": "http://example.com/"}), "depth": "1"},
        {**features({"url": "http://example.com/"}), "from_blogroll": True},
    ],
)
def test_rule_score_refuses_bad_features(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        rule_score(bad)


def test_priority_default_equals_rules() -> None:
    assert Priority() == Priority.rules()
    assert Priority().kind == "rules"
    assert hash(Priority()) == hash(Priority.rules())
    assert Priority() != Priority(_model())


# ---------------------------------------------------------------- tree model


def _model() -> dict[str, Any]:
    return {
        "format": PRIORITY_FORMAT,
        "features": ["quality", "depth"],
        "base_score": 0.1,
        "learning_rate": 0.3,
        "trees": [
            {
                "feature": "quality",
                "threshold": 0.6,
                "left": {"leaf": -1.0},
                "right": {"leaf": 1.0},
                "missing": "right",
            },
            {
                "feature": "depth",
                "threshold": 2,
                "left": {"leaf": 0.5},
                "right": {"leaf": -0.5},
                "missing": "right",
            },
        ],
    }


def _write(tmp_path: Path, data: Any, name: str = "model.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_two_tree_model_gives_the_exact_sigmoid(tmp_path: Path) -> None:
    scorer = Priority.load(_write(tmp_path, _model()))
    assert scorer.kind == "model"
    # quality 0.8 >= 0.6 goes right (+1.0); depth 1 < 2 goes left (+0.5).
    # z = 0.1 + 0.3 * 1.5 = 0.55
    assert scorer.score({"url": "http://example.com/", "quality": 0.8, "depth": 1}) == 0.634136
    # quality 0.2 goes left (-1.0); depth 5 goes right (-0.5): z = 0.1 - 0.45 = -0.35
    low = scorer.score({"url": "http://example.com/", "quality": 0.2, "depth": 5})
    assert low == round(1 / (1 + math.exp(0.35)), 6) == 0.413382


def test_missing_values_follow_the_missing_side(tmp_path: Path) -> None:
    scorer = Priority.load(_write(tmp_path, _model()))
    # Both features missing: quality goes right (+1.0), depth goes right (-0.5).
    # With the defaults (quality 0.5, depth 0) they would have gone left and left.
    missing = scorer.score({"url": "http://example.com/"})
    assert missing == round(1 / (1 + math.exp(-(0.1 + 0.3 * 0.5))), 6) == 0.562177
    given = scorer.score({"url": "http://example.com/", "quality": 0.5, "depth": 0})
    assert given == round(1 / (1 + math.exp(-(0.1 + 0.3 * -0.5))), 6) == 0.487503
    # None counts as missing too.
    assert scorer.score({"url": "http://example.com/", "quality": None, "depth": None}) == missing


def test_missing_defaults_to_left(tmp_path: Path) -> None:
    data = _model()
    del data["trees"][0]["missing"]
    scorer = Priority(data)
    # quality missing now goes left (-1.0); depth missing still goes right (-0.5).
    assert scorer.score({"url": "http://example.com/"}) == round(
        1 / (1 + math.exp(-(0.1 + 0.3 * -1.5))), 6
    )


def test_a_model_with_no_trees_is_the_sigmoid_of_the_base() -> None:
    data = {**_model(), "trees": [], "base_score": 0.0}
    assert Priority(data).score({"url": "http://example.com/"}) == 0.5


def test_a_huge_negative_margin_gives_zero() -> None:
    data = {**_model(), "trees": [{"leaf": -1e6}], "learning_rate": 1.0}
    assert Priority(data).score({"url": "http://example.com/"}) == 0.0


def test_load_and_constructor_agree(tmp_path: Path) -> None:
    assert Priority.load(_write(tmp_path, _model())) == Priority(_model())
    assert Priority.load(str(_write(tmp_path, _model()))) == Priority(_model())


def test_load_missing_file_raises_file_not_found(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        Priority.load(tmp_path / "absent.json")


def _deep_tree(splits: int) -> dict[str, Any]:
    node: dict[str, Any] = {"leaf": 0.1}
    for _ in range(splits):
        node = {"feature": "depth", "threshold": 1.0, "left": node, "right": {"leaf": 0.0}}
    return node


def test_a_tree_of_max_depth_loads() -> None:
    data = {**_model(), "trees": [_deep_tree(MAX_TREE_DEPTH)]}
    assert Priority(data).kind == "model"


def _faults() -> dict[str, Any]:
    def edit(change: Any) -> dict[str, Any]:
        data = copy.deepcopy(_model())
        change(data)
        return data

    return {
        "wrong-format": edit(lambda d: d.update(format="pastsearch-priority/2")),
        "unknown-feature": edit(lambda d: d["features"].append("colour")),
        "unknown-tree-feature": edit(lambda d: d["trees"][0].update(feature="colour")),
        "tree-feature-not-listed": edit(lambda d: d.update(features=["quality"])),
        "too-deep": edit(lambda d: d.update(trees=[_deep_tree(MAX_TREE_DEPTH + 1)])),
        "nan-leaf": edit(lambda d: d["trees"][0]["left"].update(leaf=float("nan"))),
        "inf-threshold": edit(lambda d: d["trees"][0].update(threshold=float("inf"))),
        "inf-base": edit(lambda d: d.update(base_score=float("-inf"))),
        "nan-learning-rate": edit(lambda d: d.update(learning_rate=float("nan"))),
        "extra-top-key": edit(lambda d: d.update(comment="hello")),
        "extra-split-key": edit(lambda d: d["trees"][0].update(gain=3.0)),
        "extra-leaf-key": edit(lambda d: d["trees"][0]["left"].update(count=4)),
        "missing-key": edit(lambda d: d.pop("learning_rate")),
        "bad-missing": edit(lambda d: d["trees"][0].update(missing="up")),
        "split-without-right": edit(lambda d: d["trees"][0].pop("right")),
        "string-leaf": edit(lambda d: d["trees"][0]["left"].update(leaf="1")),
        "bool-threshold": edit(lambda d: d["trees"][0].update(threshold=True)),
        "duplicate-feature": edit(lambda d: d["features"].append("quality")),
        "trees-not-list": edit(lambda d: d.update(trees={"a": 1})),
        "node-not-object": edit(lambda d: d.update(trees=[1.0])),
    }


@pytest.mark.parametrize("fault", sorted(_faults()))
def test_each_load_fault_is_refused(tmp_path: Path, fault: str) -> None:
    path = _write(tmp_path, _faults()[fault])
    with pytest.raises(ValueError):
        Priority.load(path)
    with pytest.raises(ValueError):
        Priority(_faults()[fault])


def test_non_finite_json_constants_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "nan.json"
    path.write_text(json.dumps(_model()).replace("0.1", "NaN", 1), encoding="utf-8")
    with pytest.raises(ValueError):
        Priority.load(path)
    big = tmp_path / "big.json"
    big.write_text(json.dumps(_model()).replace("0.1", "1e400", 1), encoding="utf-8")
    with pytest.raises(ValueError):
        Priority.load(big)


@pytest.mark.parametrize("text", ["", "{", "[]", '"pastsearch-priority/1"', "[" * 100000])
def test_bad_json_is_refused(tmp_path: Path, text: str) -> None:
    path = tmp_path / "bad.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError):
        Priority.load(path)


def test_load_refuses_a_remote_path() -> None:
    with pytest.raises(ValueError, match="remote inputs are refused"):
        Priority.load("https://example.com/model.json")


def test_constructor_refuses_a_non_mapping() -> None:
    with pytest.raises(ValueError):
        Priority([1, 2])  # type: ignore[arg-type]


# ------------------------------------------------------------- split_by_host


def _items() -> list[dict[str, str]]:
    hosts = [f"site{i}.example.com" for i in range(40)] + ["example.org", "example.net"]
    return [{"url": f"http://{host}/page/{n}", "n": str(n)} for n in range(3) for host in hosts] + [
        {"url": "http://www.example.org/again"},
        {"url": "not a url at all"},
    ]


def _host(item: dict[str, str]) -> str:
    from pastsearch import util

    return util.host_of(item["url"])


def test_split_by_host_is_host_disjoint_and_keeps_order() -> None:
    items = _items()
    train, test = split_by_host(items, test_fraction=0.3)
    assert len(train) + len(test) == len(items)
    assert train and test
    assert {_host(i) for i in train}.isdisjoint({_host(i) for i in test})
    assert train == [i for i in items if i in train]
    assert test == [i for i in items if i in test]


def test_split_by_host_follows_the_bucket_formula() -> None:
    items = _items()
    train, test = split_by_host(items, test_fraction=0.25, salt="s1")
    for item in items:
        digest = hashlib.sha256(("s1" + _host(item)).encode("utf-8")).hexdigest()
        bucket = int(digest[:8], 16) / 2**32
        assert (item in test) == (bucket < 0.25)


def test_split_by_host_is_deterministic_and_the_salt_changes_it() -> None:
    items = _items()
    first = split_by_host(items, salt="a")
    assert split_by_host(copy.deepcopy(items), salt="a") == first
    assert split_by_host(items, salt="b") != first


def test_split_by_host_extremes_and_key() -> None:
    items = _items()
    assert split_by_host(items, test_fraction=0.0) == (items, [])
    assert split_by_host(items, test_fraction=1.0) == ([], items)
    urls = [item["url"] for item in items]
    train, test = split_by_host(urls, key=lambda url: url)
    assert sorted(train + test) == sorted(urls)


def test_split_by_host_uses_an_empty_host_when_host_of_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pastsearch import util

    real = util.host_of

    def host_of(url: str) -> str:
        if "broken" in url:
            raise RuntimeError("cannot parse")
        return real(url)

    monkeypatch.setattr(util, "host_of", host_of)
    items = [{"url": "http://broken.example.com/"}, {"url": "http://broken.example.org/x"}]
    # Both fall back to the host "", so they share one bucket and one side.
    for salt in ("a", "b", "c", "d"):
        train, test = split_by_host(items, salt=salt, test_fraction=0.5)
        assert (train, test) in ((items, []), ([], items))
        digest = hashlib.sha256(salt.encode("utf-8")).hexdigest()
        assert (test == items) == (int(digest[:8], 16) / 2**32 < 0.5)


@pytest.mark.parametrize("fraction", [-0.1, 1.5, float("nan"), "0.2", True])
def test_split_by_host_refuses_a_bad_fraction(fraction: Any) -> None:
    with pytest.raises(ValueError):
        split_by_host(_items(), test_fraction=fraction)


def test_split_by_host_refuses_items_without_url_and_a_bad_salt() -> None:
    with pytest.raises(ValueError):
        split_by_host([{"href": "http://example.com/"}])
    with pytest.raises(ValueError):
        split_by_host(_items(), salt=5)  # type: ignore[arg-type]


# ----------------------------------------------------------------- no socket


class _NoSocket:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("priority opened a socket")


def test_priority_needs_no_network(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = _write(tmp_path, _model())
    monkeypatch.setattr(socket, "socket", _NoSocket)
    scorer = Priority.load(path)
    items = _items()
    scores = [scorer.score(item) for item in items]
    assert all(0.0 <= s <= 1.0 for s in scores)
    train, test = split_by_host(items)
    assert len(train) + len(test) == len(items)
