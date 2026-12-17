"""Crawl priority: which candidate page to look at next.

A candidate is a plain mapping with a "url" and optional facts about how it
was found. ``features`` turns it into the fixed numeric features of
``FEATURES``. ``Priority`` scores a candidate from 0 to 1, either with the
hand-written rules of ``rule_score`` or with a small gradient-boosted tree
model read from a JSON file (format ``PRIORITY_FORMAT``). ``split_by_host``
splits training items into a train and a test part so that no host is in
both.

The module reads no clock or network. Only ``Priority.load`` reads a file.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pastsearch import dating, util

__all__ = [
    "FEATURES",
    "MAX_TREE_DEPTH",
    "PRIORITY_FORMAT",
    "Priority",
    "features",
    "rule_score",
    "split_by_host",
]

PRIORITY_FORMAT: str = "pastsearch-priority/1"
FEATURES: tuple[str, ...] = (
    "depth",
    "path_depth",
    "has_query",
    "evidence_count",
    "is_period_evidence",
    "quality",
    "from_blogroll",
    "host_pages_seen",
)
MAX_TREE_DEPTH: int = 64

_MAX_EVIDENCE_COUNT = 1000
_MAX_HOST_PAGES_SEEN = 100000
_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
_MODEL_KEYS = frozenset({"format", "features", "base_score", "learning_rate", "trees"})
_LEAF_KEYS = frozenset({"leaf"})
_SPLIT_KEYS = frozenset({"feature", "threshold", "left", "right"})
_SPLIT_OPTIONAL = frozenset({"missing"})

# The candidate key each feature is read from. A feature whose key is absent
# (or None) is "missing" for a tree model. path_depth and has_query come from
# the url, which is always there, so they are never missing.
_SOURCE_KEY: dict[str, str | None] = {
    "depth": "depth",
    "path_depth": None,
    "has_query": None,
    "evidence_count": "evidence_count",
    "is_period_evidence": "label",
    "quality": "quality",
    "from_blogroll": "from_blogroll",
    "host_pages_seen": "host_pages_seen",
}


# ------------------------------------------------------------------ features


def _as_int(candidate: Mapping[str, Any], key: str, default: int) -> int:
    value = candidate.get(key)
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"candidate[{key!r}] is not an integer: {value!r}") from None


def _url_parts(url: str) -> tuple[int, bool]:
    """(number of non-empty path segments, whether the query is non-empty)."""
    text = url.strip()
    if not _SCHEME_RE.match(text):
        text = "http://" + text.lstrip("/")
    try:
        parts = urlsplit(text)
    except ValueError as exc:
        raise ValueError(f"candidate['url'] is not a usable URL: {url[:80]!r}") from exc
    return len([segment for segment in parts.path.split("/") if segment]), bool(parts.query)


def features(candidate: Mapping[str, Any]) -> dict[str, float]:
    """The features of one candidate, as floats, keyed and ordered by ``FEATURES``.

    ``candidate["url"]`` is required (a non-empty str). The other keys are
    optional, and a None value counts as absent:
    - depth: int(depth), default 0, at least 0;
    - path_depth: the number of non-empty path segments of the url;
    - has_query: 1.0 when the url has a non-empty query;
    - evidence_count: int(evidence_count), default 0, at most 1000;
    - is_period_evidence: 1.0 when label (default "U") is in
      ``dating.PERIOD_EVIDENCE``;
    - quality: float(quality), default 0.5, clamped to [0, 1];
    - from_blogroll: 1.0 when truthy;
    - host_pages_seen: int(host_pages_seen), default 0, at most 100000.

    Raises ValueError when the candidate is not a mapping, the url is
    missing or not a str, a number cannot be read, evidence_count or
    host_pages_seen is negative, or quality is not finite.
    """
    if not isinstance(candidate, Mapping):
        raise ValueError(f"candidate must be a mapping, got {type(candidate).__name__}")
    url = candidate.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ValueError("candidate['url'] is required and must be a non-empty str")
    path_depth, has_query = _url_parts(url)

    depth = max(0, _as_int(candidate, "depth", 0))
    evidence_count = _as_int(candidate, "evidence_count", 0)
    host_pages_seen = _as_int(candidate, "host_pages_seen", 0)
    for key, count in (("evidence_count", evidence_count), ("host_pages_seen", host_pages_seen)):
        if count < 0:
            raise ValueError(f"candidate[{key!r}] must be at least 0, got {count}")

    label = candidate.get("label")
    if label is None:
        label = "U"

    raw_quality = candidate.get("quality")
    if raw_quality is None:
        quality = 0.5
    else:
        try:
            quality = float(raw_quality)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"candidate['quality'] is not a number: {raw_quality!r}") from None
        if not math.isfinite(quality):
            raise ValueError(f"candidate['quality'] must be finite, got {raw_quality!r}")
        quality = min(1.0, max(0.0, quality))

    return {
        "depth": float(depth),
        "path_depth": float(path_depth),
        "has_query": 1.0 if has_query else 0.0,
        "evidence_count": float(min(evidence_count, _MAX_EVIDENCE_COUNT)),
        "is_period_evidence": 1.0 if label in dating.PERIOD_EVIDENCE else 0.0,
        "quality": quality,
        "from_blogroll": 1.0 if candidate.get("from_blogroll") else 0.0,
        "host_pages_seen": float(min(host_pages_seen, _MAX_HOST_PAGES_SEEN)),
    }


def _missing(candidate: Mapping[str, Any]) -> frozenset[str]:
    """The features whose source key the candidate does not give (absent or None)."""
    return frozenset(
        name for name, key in _SOURCE_KEY.items() if key is not None and candidate.get(key) is None
    )


# ---------------------------------------------------------------------- rules


def rule_score(f: Mapping[str, float]) -> float:
    """The hand-written priority of a feature mapping, in [0, 1], rounded to 6 places.

    ``round(clamp(x, 0, 1), 6)`` where x is
    0.5 + 0.2*is_period_evidence + 0.1*min(evidence_count, 5)/5
    + 0.2*(quality - 0.5) - 0.1*min(depth, 3) - 0.05*has_query
    + 0.05*from_blogroll - 0.05*min(host_pages_seen, 1000)/1000.

    Raises ValueError when ``f`` is not a mapping or a feature the formula
    uses is missing or not a finite number.
    """
    if not isinstance(f, Mapping):
        raise ValueError(f"features must be a mapping, got {type(f).__name__}")
    v: dict[str, float] = {}
    for name in (
        "depth",
        "has_query",
        "evidence_count",
        "is_period_evidence",
        "quality",
        "from_blogroll",
        "host_pages_seen",
    ):
        value = f.get(name)
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not math.isfinite(value)
        ):
            raise ValueError(f"feature {name!r} must be a finite number, got {value!r}")
        v[name] = float(value)
    x = (
        0.5
        + 0.2 * v["is_period_evidence"]
        + 0.1 * min(v["evidence_count"], 5) / 5
        + 0.2 * (v["quality"] - 0.5)
        - 0.1 * min(v["depth"], 3)
        - 0.05 * v["has_query"]
        + 0.05 * v["from_blogroll"]
        - 0.05 * min(v["host_pages_seen"], 1000) / 1000
    )
    return round(min(1.0, max(0.0, x)), 6)


# ---------------------------------------------------------------- tree model


@dataclass(frozen=True)
class _Leaf:
    value: float


@dataclass(frozen=True)
class _Split:
    feature: str
    threshold: float
    left: _Leaf | _Split
    right: _Leaf | _Split
    missing_left: bool


@dataclass(frozen=True)
class _Model:
    features: tuple[str, ...]
    base_score: float
    learning_rate: float
    trees: tuple[_Leaf | _Split, ...]


def _finite(value: object, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{where} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{where} must be finite, got {value!r}")
    return number


def _node(raw: object, allowed: frozenset[str], depth: int, where: str) -> _Leaf | _Split:
    """Check and compile one tree node; ``depth`` counts the splits above it."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"{where} must be an object")
    keys = set(raw)
    if "leaf" in keys:
        if keys != _LEAF_KEYS:
            raise ValueError(f"{where}: a leaf holds only 'leaf', got keys {sorted(keys)}")
        return _Leaf(_finite(raw["leaf"], f"{where}.leaf"))
    if not _SPLIT_KEYS <= keys:
        raise ValueError(f"{where}: a split needs {sorted(_SPLIT_KEYS)}, got {sorted(keys)}")
    extra = keys - _SPLIT_KEYS - _SPLIT_OPTIONAL
    if extra:
        raise ValueError(f"{where}: unknown keys {sorted(extra)}")
    if depth + 1 > MAX_TREE_DEPTH:
        raise ValueError(f"{where}: tree deeper than MAX_TREE_DEPTH ({MAX_TREE_DEPTH})")
    feature = raw["feature"]
    if feature not in FEATURES:
        raise ValueError(f"{where}: unknown feature {feature!r}")
    if feature not in allowed:
        raise ValueError(f"{where}: feature {feature!r} is not listed in 'features'")
    missing = raw.get("missing", "left")
    if missing not in ("left", "right"):
        raise ValueError(f"{where}: 'missing' must be 'left' or 'right', got {missing!r}")
    return _Split(
        feature=feature,
        threshold=_finite(raw["threshold"], f"{where}.threshold"),
        left=_node(raw["left"], allowed, depth + 1, f"{where}.left"),
        right=_node(raw["right"], allowed, depth + 1, f"{where}.right"),
        missing_left=missing == "left",
    )


def _compile(model: Mapping[str, Any]) -> _Model:
    if not isinstance(model, Mapping):
        raise ValueError(f"a priority model must be a mapping, got {type(model).__name__}")
    keys = set(model)
    if keys != _MODEL_KEYS:
        extra, absent = sorted(keys - _MODEL_KEYS), sorted(_MODEL_KEYS - keys)
        raise ValueError(f"priority model keys wrong: unknown {extra}, missing {absent}")
    if model["format"] != PRIORITY_FORMAT:
        raise ValueError(f"priority model format must be {PRIORITY_FORMAT!r}")
    names = model["features"]
    if not isinstance(names, list | tuple) or not all(isinstance(n, str) for n in names):
        raise ValueError("priority model 'features' must be a list of names")
    for name in names:
        if name not in FEATURES:
            raise ValueError(f"priority model names an unknown feature {name!r}")
    if len(set(names)) != len(names):
        raise ValueError("priority model 'features' lists a name twice")
    trees = model["trees"]
    if not isinstance(trees, list | tuple):
        raise ValueError("priority model 'trees' must be a list")
    allowed = frozenset(names)
    return _Model(
        features=tuple(names),
        base_score=_finite(model["base_score"], "base_score"),
        learning_rate=_finite(model["learning_rate"], "learning_rate"),
        trees=tuple(_node(tree, allowed, 0, f"trees[{i}]") for i, tree in enumerate(trees)),
    )


def _walk(node: _Leaf | _Split, values: Mapping[str, float], missing: frozenset[str]) -> float:
    while isinstance(node, _Split):
        if node.feature in missing:
            node = node.left if node.missing_left else node.right
        else:
            node = node.left if values[node.feature] < node.threshold else node.right
    return node.value


def _sigmoid(z: float) -> float:
    try:
        return 1.0 / (1.0 + math.exp(-z))
    except OverflowError:  # z far below zero
        return 0.0


class Priority:
    """A priority scorer: the hand-written rules, or a tree model.

    ``Priority()`` and ``Priority.rules()`` score with ``rule_score``.
    ``Priority(model)`` takes a model mapping in the ``PRIORITY_FORMAT``
    layout (checked as ``load`` checks a file). Two scorers are equal when
    they are both the rules or hold the same model.
    """

    def __init__(self, model: Mapping[str, Any] | None = None) -> None:
        """Build a scorer; ``model`` None means the rules.

        Raises ValueError when the model is not a valid ``PRIORITY_FORMAT``
        mapping (see ``load``).
        """
        self._model: _Model | None = None if model is None else _compile(model)

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> Priority:
        """Read a model from a local JSON file.

        The file is {"format": PRIORITY_FORMAT, "features": [names],
        "base_score": float, "learning_rate": float, "trees": [node, ...]}.
        A node is {"leaf": float} or {"feature": name, "threshold": float,
        "left": node, "right": node, "missing": "left" | "right"}, with
        "missing" defaulting to "left".

        Raises FileNotFoundError for a missing file, and ValueError for a
        remote path, bad JSON, a wrong format string, an unknown feature, a
        tree feature not listed in "features", a tree deeper than
        ``MAX_TREE_DEPTH`` splits, a non-finite number, a missing key or any
        extra key.
        """
        if not isinstance(path, str | os.PathLike):
            raise ValueError(f"path must be a str or a path, got {type(path).__name__}")
        text_path = os.fspath(path)
        if not isinstance(text_path, str):
            raise ValueError("path must be a text path")
        if "://" in text_path:
            raise ValueError(f"remote inputs are refused: {text_path[:80]}")
        raw = Path(text_path).read_text(encoding="utf-8")
        try:
            data = json.loads(raw)
        except RecursionError:
            raise ValueError("priority model nests too deeply") from None
        except ValueError as exc:
            raise ValueError(f"priority model is not valid JSON: {exc}") from None
        return cls(data)

    @classmethod
    def rules(cls) -> Priority:
        """The scorer that uses the hand-written rules (``rule_score``)."""
        return cls(None)

    @property
    def kind(self) -> str:
        """The scorer's kind: "model" when a tree model scores, else "rules"."""
        return "rules" if self._model is None else "model"

    def score(self, candidate: Mapping[str, Any]) -> float:
        """The priority of one candidate, in [0, 1], rounded to 6 places.

        With the rules it is ``rule_score(features(candidate))``. With a model
        it is ``round(1 / (1 + exp(-(base_score + learning_rate * sum of tree
        outputs))), 6)``. A split goes left when the feature value is below
        its threshold. A feature whose candidate key is absent or None
        (depth, evidence_count, label, quality, from_blogroll,
        host_pages_seen) is missing and follows the split's "missing" side.

        Raises ValueError on a bad candidate (see ``features``).
        """
        values = features(candidate)
        if self._model is None:
            return rule_score(values)
        missing = _missing(candidate)
        total = math.fsum(_walk(tree, values, missing) for tree in self._model.trees)
        z = self._model.base_score + self._model.learning_rate * total
        return round(_sigmoid(z), 6)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Priority):
            return NotImplemented
        return self._model == other._model

    def __hash__(self) -> int:
        return hash(self._model)

    def __repr__(self) -> str:
        if self._model is None:
            return "Priority.rules()"
        return f"Priority(<model of {len(self._model.trees)} trees>)"


# ----------------------------------------------------------------- splitting


def _default_key(item: Any) -> str:
    try:
        return item["url"]
    except (KeyError, TypeError, IndexError):
        raise ValueError("split_by_host: an item has no 'url'; pass key=") from None


def split_by_host[T](
    items: Sequence[T],
    *,
    test_fraction: float = 0.2,
    key: Callable[[T], str] | None = None,
    salt: str = "",
) -> tuple[list[T], list[T]]:
    """Split items into (train, test) so that every host lands wholly on one side.

    ``key(item)`` gives the item's URL (default ``item["url"]``). The host is
    ``util.host_of(url)``, or "" when that raises. The bucket is the first 8
    hex digits of SHA-256 of ``salt + host``, divided by 2**32, and an item
    goes to test when the bucket is below ``test_fraction``. Both lists keep
    the input order. The same items, fraction and salt always give the same
    split, and another salt gives another one.

    Raises ValueError when test_fraction is not a number in [0, 1], salt is
    not a str, or the default key finds no "url".
    """
    if (
        isinstance(test_fraction, bool)
        or not isinstance(test_fraction, int | float)
        or not 0.0 <= test_fraction <= 1.0
    ):
        raise ValueError(f"test_fraction must be a number in [0, 1], got {test_fraction!r}")
    if not isinstance(salt, str):
        raise ValueError(f"salt must be a str, got {type(salt).__name__}")
    get_url = key if key is not None else _default_key
    train: list[T] = []
    test: list[T] = []
    buckets: dict[str, float] = {}
    for item in items:
        url = get_url(item)
        try:
            host = util.host_of(url)
        except Exception:
            host = ""
        bucket = buckets.get(host)
        if bucket is None:
            digest = hashlib.sha256((salt + host).encode("utf-8")).hexdigest()
            bucket = buckets[host] = int(digest[:8], 16) / 2**32
        (test if bucket < test_fraction else train).append(item)
    return train, test
