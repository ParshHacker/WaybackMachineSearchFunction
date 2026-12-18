"""Tests for pastsearch.textsig: the simhash vectors that pin the function (Track B contract 4.3)."""

from __future__ import annotations

import pytest

from pastsearch import textsig
from pastsearch.ai import packer
from pastsearch.openexport import cluster
from pastsearch.textsig import SHINGLE_WORDS, SIMHASH_BITS, hamming, simhash64

A = (
    "The quick brown fox jumps over the lazy dog near the old mill by the river bank on a "
    "sunny day in early spring while children play"
)
A_RAINY = A.replace("sunny", "rainy")
A_TREE = A.replace("children", "tree")
A_DOOR = "door" + A[3:]


def test_the_constants() -> None:
    assert (SIMHASH_BITS, SHINGLE_WORDS) == (64, 5)
    assert sorted(textsig.__all__) == ["SHINGLE_WORDS", "SIMHASH_BITS", "hamming", "simhash64"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (A, 0x4A845F79D7B22CE1),
        (A.upper(), 0x4A845F79D7B22CE1),
        ("Hello", 0xA7B6EDA801E5347D),
        ("one two three four", 0x197B7AA56DB71AD2),
        ("", None),
        ("  ...  ", None),
        (" -- !! ", None),
        (A_RAINY, 0x4894D970DF922CE1),
        (A_TREE, 0x4A8C4F79DFB22CE1),
        (A_DOOR, 0x42845D7BF7B22CE1),
    ],
)
def test_the_contract_vectors(text: str, expected: int | None) -> None:
    assert simhash64(text) == expected


@pytest.mark.parametrize(("other", "distance"), [(A, 0), (A_RAINY, 9), (A_TREE, 3), (A_DOOR, 4)])
def test_the_distances_of_the_vectors(other: str, distance: int) -> None:
    first, second = simhash64(A), simhash64(other)
    assert first is not None and second is not None
    assert hamming(first, second) == hamming(second, first) == distance


def test_width_and_punctuation_forms_fold_together() -> None:
    # NFKC and case folding: full-width letters and capitals hash like plain ones.
    assert simhash64("Ｈｅｌｌｏ") == simhash64("hello") == simhash64("HELLO!")
    # A repeated shingle votes with its count, so order of repeats does not matter.
    assert simhash64("a b c d e a b c d e") == simhash64("a b c d e   a b c d e")


@pytest.mark.parametrize("bad", [None, b"bytes", 5, ["a"]])
def test_simhash_refuses_what_is_not_text(bad: object) -> None:
    with pytest.raises(ValueError, match="text must be a string"):
        simhash64(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [None, "x", 1.5, -1, 1 << 64, True])
def test_hamming_refuses_bad_values(bad: object) -> None:
    with pytest.raises(ValueError):
        hamming(bad, 0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        hamming(0, bad)  # type: ignore[arg-type]
    assert hamming(0, (1 << 64) - 1) == 64


def test_the_packer_and_the_clusterer_share_the_one_function() -> None:
    assert cluster.simhash64 is simhash64 and cluster.hamming is hamming
    assert packer.simhash64 is simhash64 and packer.hamming is hamming
    assert (cluster.SIMHASH_BITS, cluster.SHINGLE_WORDS) == (SIMHASH_BITS, SHINGLE_WORDS)
    for name in ("simhash64", "hamming", "SIMHASH_BITS", "SHINGLE_WORDS"):
        assert name in cluster.__all__
