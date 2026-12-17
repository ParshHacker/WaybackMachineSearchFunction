"""Tests for pastsearch.quality: the five labels, the ok formula, the optional model, classify."""

from __future__ import annotations

import re
import socket
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from pastsearch import quality
from pastsearch.extract import Extracted
from pastsearch.models import Page
from pastsearch.quality import Quality, assess, classify, score_text

FIXTURES = Path(__file__).parent / "fixtures"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture
def ok_text() -> str:
    return _fixture("quality_ok.txt")


# ------------------------------------------------------------------- labels


def test_the_labels_and_constants_are_the_contract_ones() -> None:
    assert quality.LABELS == ("ok", "empty", "parked", "soft404", "thin")
    assert quality.THIN_WORDS == 50
    assert quality.SOFT404_MAX_WORDS == 300
    assert quality.DIGEST_FANOUT_SOFT404 == 20
    assert quality.TITLE_FANOUT_SOFT404 == 50
    assert quality.OK_WORDS_FULL == 800
    assert "page not found" in quality.SOFT404_PHRASES
    assert len(quality.SOFT404_PHRASES) == 11
    for name in quality.__all__:
        assert hasattr(quality, name)


@pytest.mark.parametrize("text", ["", "   \n\t ", "!!! ... ---"])
def test_empty_text_or_no_words_is_empty(text: str) -> None:
    assert assess(text) == Quality("empty", 0.0, ("empty",))


def test_n_words_zero_from_meta_is_empty(ok_text: str) -> None:
    assert assess(ok_text, {"n_words": 0}).label == "empty"


def test_parked_fixture_is_parked() -> None:
    html = _fixture("quality_parked.html")
    result = assess(html, {"url": "http://quietferns.example.net/"})
    assert result == Quality("parked", 0.05, ("parked",))


def test_soft404_phrase_page_is_soft404() -> None:
    text = _fixture("quality_soft404.txt")
    result = assess(text, {"title": "Example Garden Club"})
    assert result == Quality("soft404", 0.1, ("soft404_phrase",))


def test_soft404_phrase_in_the_title_counts() -> None:
    text = " ".join(["word"] * 120)
    assert assess(text, {"title": "Error 404 - Example"}).reasons == ("soft404_phrase",)
    assert assess(text, {"title": "Example"}).label == "ok"


def test_soft404_phrase_is_ignored_on_a_long_page(ok_text: str) -> None:
    text = "Page not found. " + ok_text
    assert assess(text).label == "soft404"
    assert assess(text, {"n_words": 300}).label == "ok"
    assert assess(text, {"n_words": 299}).label == "soft404"


def test_soft404_phrase_beyond_the_first_2000_characters_is_ignored() -> None:
    text = "x" * 2000 + " " + " ".join(["word"] * 100) + " page not found"
    assert assess(text).label == "ok"
    assert assess(text[1:]).label == "ok"
    shifted = "x" * 1980 + " page not found " + " ".join(["word"] * 100)
    assert assess(shifted).label == "soft404"


def test_digest_fanout_makes_an_ok_page_a_soft404(ok_text: str) -> None:
    assert assess(ok_text, {"digest_fanout": 19}).label == "ok"
    result = assess(ok_text, {"digest_fanout": 20})
    assert result == Quality("soft404", 0.1, ("digest_fanout",))
    # The digest rule holds whatever the length.
    assert assess(ok_text, {"digest_fanout": 20, "n_words": 5000}).label == "soft404"


def test_title_fanout_needs_a_short_page(ok_text: str) -> None:
    assert assess(ok_text, {"title_fanout": 49}).label == "ok"
    assert assess(ok_text, {"title_fanout": 50}).reasons == ("title_fanout",)
    assert assess(ok_text, {"title_fanout": 50, "n_words": 300}).label == "ok"


def test_soft404_reasons_list_every_rule_in_order() -> None:
    text = _fixture("quality_soft404.txt")
    result = assess(text, {"digest_fanout": 25, "title_fanout": 60})
    assert result.reasons == ("soft404_phrase", "digest_fanout", "title_fanout")


def test_thin_fixture_is_thin() -> None:
    assert assess(_fixture("quality_thin.txt")) == Quality("thin", 0.3, ("thin",))


def test_thin_boundary() -> None:
    assert assess(" ".join(["word"] * 49)).label == "thin"
    assert assess(" ".join(["word"] * 50)).label == "ok"


def test_ok_fixture_is_ok(ok_text: str) -> None:
    result = assess(ok_text)
    assert result.label == "ok"
    assert result.reasons == ("ok",)
    n_words = len(re.findall(r"\w+", ok_text))
    assert 50 <= n_words < 800
    assert result.score == round(0.4 + 0.6 * n_words / 800, 4)


def test_parked_wins_over_soft404_and_soft404_over_thin() -> None:
    html = _fixture("quality_parked.html")
    assert assess(html, {"url": "http://quietferns.example.net/", "digest_fanout": 99}).label == (
        "parked"
    )
    assert assess("Error 404: page not found.").label == "soft404"


# ---------------------------------------------------------------- ok formula


@pytest.mark.parametrize(
    ("n_words", "link_density", "expected"),
    [
        (400, 0.0, 0.7),
        (100, 0.2, 0.4675),
        (1600, 1.0, 0.7),
    ],
)
def test_ok_score_formula_at_three_points(
    ok_text: str, n_words: int, link_density: float, expected: float
) -> None:
    result = assess(ok_text, {"n_words": n_words, "link_density": link_density})
    assert result.label == "ok"
    assert result.score == expected


def test_score_text_is_the_assess_score(ok_text: str) -> None:
    assert score_text(ok_text, {"n_words": 800, "link_density": 0.5}) == 0.85
    assert score_text("") == 0.0


# --------------------------------------------------------------------- model


def test_a_good_model_score_replaces_the_rules_score(ok_text: str) -> None:
    seen: list[tuple[str, Mapping[str, Any]]] = []

    def model(text: str, meta: Mapping[str, Any]) -> float:
        seen.append((text, meta))
        return 0.123456

    result = assess(ok_text, {"url": "http://example.com/a", "extra": 1}, model=model)
    assert result == Quality("ok", 0.1235, ("ok", "model"))
    assert seen[0][0] == ok_text
    assert seen[0][1]["url"] == "http://example.com/a"
    with pytest.raises(TypeError):
        seen[0][1]["url"] = "changed"  # type: ignore[index]


def test_no_model_uses_the_rules(ok_text: str) -> None:
    assert assess(ok_text, model=None).reasons == ("ok",)


def _raises(text: str, meta: Mapping[str, Any]) -> float:
    raise RuntimeError("model down")


@pytest.mark.parametrize(
    "model",
    [
        _raises,
        lambda text, meta: 1.5,
        lambda text, meta: -0.1,
        lambda text, meta: float("nan"),
        lambda text, meta: None,
        lambda text, meta: "0.5",
    ],
    ids=["raises", "too-high", "negative", "nan", "none", "str"],
)
def test_a_failing_model_falls_back_to_the_rules(ok_text: str, model: Any) -> None:
    rules = assess(ok_text)
    result = assess(ok_text, model=model)
    assert result.label == "ok"
    assert result.score == rules.score
    assert result.reasons == ("ok", "model_failed")


@pytest.mark.parametrize(
    ("text", "meta"),
    [
        ("", None),
        (_fixture("quality_parked.html"), {"url": "http://quietferns.example.net/"}),
        (_fixture("quality_soft404.txt"), None),
        (_fixture("quality_thin.txt"), None),
    ],
    ids=["empty", "parked", "soft404", "thin"],
)
def test_the_model_never_sees_or_changes_a_non_ok_label(
    text: str, meta: dict[str, Any] | None
) -> None:
    calls: list[str] = []

    def model(text: str, meta: Mapping[str, Any]) -> float:
        calls.append(text)
        return 1.0

    assert assess(text, meta, model=model) == assess(text, meta)
    assert calls == []


def test_a_non_callable_model_is_refused(ok_text: str) -> None:
    with pytest.raises(ValueError):
        assess(ok_text, model=0.5)  # type: ignore[arg-type]


# ---------------------------------------------------------------- bad input


@pytest.mark.parametrize(
    "meta",
    [
        {"url": 5},
        {"title": ["a"]},
        {"n_words": "12"},
        {"n_words": True},
        {"n_words": -1},
        {"link_density": "0.1"},
        {"link_density": 1.5},
        {"link_density": float("nan")},
        {"digest_fanout": 2.0},
        {"title_fanout": -3},
    ],
)
def test_a_known_meta_key_with_a_wrong_value_raises(ok_text: str, meta: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        assess(ok_text, meta)


def test_unknown_meta_keys_and_none_values_are_ignored(ok_text: str) -> None:
    assert assess(ok_text, {"colour": object(), "title": None, "n_words": None}) == assess(ok_text)


@pytest.mark.parametrize("bad", [None, b"bytes", 12])
def test_text_that_is_not_a_str_raises(bad: Any) -> None:
    with pytest.raises(ValueError):
        assess(bad)


def test_meta_that_is_not_a_mapping_raises(ok_text: str) -> None:
    with pytest.raises(ValueError):
        assess(ok_text, [("url", "http://example.com/")])  # type: ignore[arg-type]


# ------------------------------------------------------------------ classify


def test_classify_reads_a_page_snippet() -> None:
    page = Page(url="http://example.com/club", host="", snippet=_fixture("quality_thin.txt"))
    assert classify(page) == "thin"
    assert classify(Page(url="http://example.com/x", host="")) == "empty"


def test_classify_reads_a_page_title_for_soft404() -> None:
    page = Page(
        url="http://example.com/missing",
        host="",
        title="404 Not Found",
        snippet=" ".join(["word"] * 60),
    )
    assert classify(page) == "soft404"


def test_classify_reads_an_extracted(ok_text: str) -> None:
    extracted = Extracted(title="Greenhouse", text=ok_text, n_words=len(ok_text.split()))
    assert classify(extracted) == "ok"
    # Extracted.n_words is used as given.
    assert classify(Extracted(text=ok_text, n_words=0)) == "empty"
    assert classify(Extracted(text=ok_text, n_words=10)) == "thin"


def test_classify_reads_a_dict(ok_text: str) -> None:
    assert classify({"text": ok_text, "digest_fanout": 30}) == "soft404"
    assert classify({"snippet": _fixture("quality_thin.txt")}) == "thin"
    assert classify({"text": None, "snippet": ok_text}) == "ok"
    assert classify({}) == "empty"


@pytest.mark.parametrize("bad", [None, "plain text", b"bytes"])
def test_classify_refuses_text_and_none(bad: Any) -> None:
    with pytest.raises(ValueError):
        classify(bad)


def test_classify_refuses_a_wrong_meta_type(ok_text: str) -> None:
    with pytest.raises(ValueError):
        classify({"text": ok_text, "n_words": "many"})


# ----------------------------------------------------------------- no socket


class _NoSocket:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("quality opened a socket")


def test_assess_needs_no_network(monkeypatch: pytest.MonkeyPatch, ok_text: str) -> None:
    monkeypatch.setattr(socket, "socket", _NoSocket)
    labels = [
        assess(_fixture("quality_parked.html"), {"url": "http://quietferns.example.net/"}).label,
        assess(_fixture("quality_soft404.txt")).label,
        assess(_fixture("quality_thin.txt")).label,
        assess(ok_text).label,
        classify(Extracted(text=ok_text, n_words=len(ok_text.split()))),
    ]
    assert labels == ["parked", "soft404", "thin", "ok", "ok"]
