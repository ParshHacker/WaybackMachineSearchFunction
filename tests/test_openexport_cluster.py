"""Tests for pastsearch.openexport.cluster: simhash, near-duplicate clusters and their decisions."""

from __future__ import annotations

import itertools
import socket

import pytest

from pastsearch.openexport.cluster import (
    BANDS,
    MAX_DISTANCE,
    SHINGLE_WORDS,
    SIMHASH_BITS,
    Cluster,
    ClusterDecision,
    ClusterPage,
    Verdict,
    cluster,
    decide,
    hamming,
    simhash64,
)

# The test vectors of section 4.3 of the Track B contract.
A = (
    "The quick brown fox jumps over the lazy dog near the old mill by the river bank on a "
    "sunny day in early spring while children play"
)
A_RAINY = A.replace("sunny", "rainy")  # distance 9 from A
A_TREE = A.replace("children", "tree")  # distance 3 from A
A_DOOR = "door" + A[3:]  # distance 4 from A


def _page(page_id: str, ts: str, text: str = A, digest: str | None = None) -> ClusterPage:
    return ClusterPage(
        page_id=page_id,
        url=f"https://www.example.com/{page_id}.html",
        capture_ts=ts,
        digest=digest,
        text=text,
    )


def _verdict(page_id: str, family: str | None = "by", tier: str | None = "A", **flags: bool):
    values = {"excluded": False, "opted_out": False, "gate_ok": True}
    values.update(flags)
    return Verdict(page_id=page_id, family=family, tier=tier, **values)


def _ids(found: list[Cluster]) -> list[list[str]]:
    return [[page.page_id for page in group.pages] for group in found]


# --- simhash ---------------------------------------------------------------


def test_constants_match_the_contract() -> None:
    assert (SIMHASH_BITS, SHINGLE_WORDS, MAX_DISTANCE, BANDS) == (64, 5, 3, 4)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (A, 0x4A845F79D7B22CE1),
        (A.upper(), 0x4A845F79D7B22CE1),
        ("Hello", 0xA7B6EDA801E5347D),
        ("one two three four", 0x197B7AA56DB71AD2),
        ("", None),
        (A_RAINY, 0x4894D970DF922CE1),
        (A_TREE, 0x4A8C4F79DFB22CE1),
        (A_DOOR, 0x42845D7BF7B22CE1),
    ],
)
def test_simhash_gives_the_contract_vectors(text: str, expected: int | None) -> None:
    assert simhash64(text) == expected


def test_simhash_of_punctuation_only_is_none() -> None:
    assert simhash64(" -- !! ") is None


@pytest.mark.parametrize(("other", "distance"), [(A_RAINY, 9), (A_TREE, 3), (A_DOOR, 4)])
def test_hamming_distances_of_the_vectors(other: str, distance: int) -> None:
    first, second = simhash64(A), simhash64(other)
    assert first is not None and second is not None
    assert hamming(first, second) == distance


@pytest.mark.parametrize("bad", [None, "x", 1.5, -1, 1 << 64, True])
def test_hamming_refuses_bad_values(bad: object) -> None:
    with pytest.raises(ValueError):
        hamming(bad, 0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        hamming(0, bad)  # type: ignore[arg-type]


def test_simhash_refuses_a_non_string() -> None:
    with pytest.raises(ValueError):
        simhash64(b"bytes")  # type: ignore[arg-type]


# --- ClusterPage and Cluster ------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"page_id": ""},
        {"capture_ts": "2008"},
        {"capture_ts": "2008-01-01T00:00:00Z"},
        {"digest": ""},
        {"text": None},
        {"url": 5},
    ],
)
def test_cluster_page_refuses_bad_values(changes: dict[str, object]) -> None:
    values: dict[str, object] = {
        "page_id": "p1",
        "url": "https://www.example.com/p1.html",
        "capture_ts": "20080101000000",
        "digest": None,
        "text": A,
    }
    values.update(changes)
    with pytest.raises(ValueError):
        ClusterPage(**values)  # type: ignore[arg-type]


def test_a_cluster_sorts_its_pages_and_refuses_empty_or_repeated() -> None:
    late, early = _page("b", "20090101000000"), _page("a", "20080101000000")
    group = Cluster(pages=(late, early))
    assert [page.page_id for page in group.pages] == ["a", "b"]
    assert group.earliest is early
    with pytest.raises(ValueError):
        Cluster(pages=())
    with pytest.raises(ValueError):
        Cluster(pages=(early, early))


# --- clustering --------------------------------------------------------------


def test_identical_digests_cluster_even_with_different_text() -> None:
    pages = [
        _page("p1", "20080101000000", "Roses in spring", digest="SHA1AAAA"),
        _page("p2", "20090101000000", "Something else entirely here", digest="SHA1AAAA"),
        _page("p3", "20100101000000", "A third unrelated page of text", digest="SHA1BBBB"),
    ]
    assert _ids(cluster(pages)) == [["p1", "p2"], ["p3"]]


def test_texts_at_distance_3_cluster_and_at_distance_4_do_not() -> None:
    near = cluster([_page("orig", "20080101000000"), _page("tree", "20090101000000", A_TREE)])
    assert _ids(near) == [["orig", "tree"]]
    far = cluster([_page("orig", "20080101000000"), _page("door", "20090101000000", A_DOOR)])
    assert _ids(far) == [["orig"], ["door"]]


def test_a_smaller_max_distance_splits_the_distance_3_pair() -> None:
    pages = [_page("orig", "20080101000000"), _page("tree", "20090101000000", A_TREE)]
    assert _ids(cluster(pages, max_distance=2)) == [["orig"], ["tree"]]


def test_joins_are_transitive() -> None:
    # a and b join by simhash, b and c by simhash, c and d by digest only: one chain.
    pages = [
        _page("a", "20080101000000", A),
        _page("b", "20090101000000", A_TREE),
        _page("c", "20100101000000", A_TREE, digest="SAME"),
        _page("d", "20110101000000", "Unrelated words about a lighthouse keeper", digest="SAME"),
    ]
    assert _ids(cluster(pages)) == [["a", "b", "c", "d"]]


def test_a_page_without_a_simhash_joins_only_by_digest() -> None:
    pages = [
        _page("empty1", "20080101000000", "", digest=None),
        _page("empty2", "20090101000000", "", digest=None),
        _page("empty3", "20100101000000", "...", digest="D1"),
        _page("text", "20110101000000", A, digest="D1"),
    ]
    assert _ids(cluster(pages)) == [["empty1"], ["empty2"], ["empty3", "text"]]


@pytest.mark.parametrize("bad", [4, 64, -1, True, 2.0, "3"])
def test_max_distance_outside_0_to_3_is_refused(bad: object) -> None:
    with pytest.raises(ValueError):
        cluster([_page("a", "20080101000000")], max_distance=bad)  # type: ignore[arg-type]


def test_cluster_refuses_repeated_ids_and_wrong_members() -> None:
    with pytest.raises(ValueError):
        cluster([_page("a", "20080101000000"), _page("a", "20090101000000")])
    with pytest.raises(ValueError):
        cluster([{"page_id": "a"}])  # type: ignore[list-item]


def test_clusters_are_sorted_by_their_earliest_capture() -> None:
    pages = [
        _page("late", "20120101000000", "Lighthouse keepers of the northern coast"),
        _page("early", "20030101000000", "Early notes on growing tomatoes indoors"),
        _page("mid", "20070101000000", A),
    ]
    assert _ids(cluster(pages)) == [["early"], ["mid"], ["late"]]


def test_clusters_do_not_depend_on_input_order() -> None:
    pages = [
        _page("a", "20080101000000", A),
        _page("b", "20090101000000", A_TREE),
        _page("c", "20070101000000", A_DOOR),
        _page("d", "20060101000000", "Lighthouse keepers of the northern coast", digest="X"),
        _page("e", "20100101000000", "Different text again", digest="X"),
    ]
    expected = _ids(cluster(pages))
    for order in itertools.permutations(pages):
        assert _ids(cluster(order)) == expected


def test_a_large_set_is_clustered_without_comparing_every_pair() -> None:
    # 400 distinct texts and one near copy: the band index finds the copy.
    pages = [
        _page(f"p{n:03d}", f"2008010100{n:04d}", f"Page number {n} talks about topic {n * 7919}")
        for n in range(400)
    ]
    pages.append(_page("copy", "20200101000000", A_TREE))
    pages.append(_page("orig", "20190101000000", A))
    found = cluster(pages)
    assert ["orig", "copy"] in _ids(found)
    assert len(found) == 401


# --- decisions -----------------------------------------------------------------


def test_by_sa_original_plus_cc0_mirror_goes_to_sharealike_only() -> None:
    group = cluster([_page("orig", "20050101000000"), _page("mirror", "20060101000000")])[0]
    verdicts = {"orig": _verdict("orig", "by-sa"), "mirror": _verdict("mirror", "cc0")}
    decision = decide(group, verdicts)
    assert decision.destination == "sharealike"
    assert decision.destination != "open"
    assert decision.row is not None and decision.row.page_id == "orig"
    assert decision.reason is None


def test_cc_by_page_plus_an_unlicensed_stored_copy_is_dropped() -> None:
    group = cluster([_page("licensed", "20050101000000"), _page("copy", "20060101000000")])[0]
    verdicts = {
        "licensed": _verdict("licensed", "by"),
        "copy": _verdict("copy", family=None, tier="B"),
    }
    decision = decide(group, verdicts)
    assert (decision.destination, decision.row, decision.reason) == (
        "dropped",
        None,
        "cluster_restricted",
    )


@pytest.mark.parametrize(
    "restriction",
    [
        {"excluded": True},
        {"opted_out": True},
        {"gate_ok": False},
        {"family": None},
        {"tier": "B"},
        {"tier": "C"},
        {"tier": None},
    ],
)
def test_any_restricted_member_drops_the_whole_cluster(restriction: dict[str, object]) -> None:
    group = cluster([_page("a", "20050101000000"), _page("b", "20060101000000")])[0]
    values: dict[str, object] = {"family": "by", "tier": "A"}
    values.update(restriction)
    verdicts = {"a": _verdict("a", "by"), "b": _verdict("b", **values)}  # type: ignore[arg-type]
    assert decide(group, verdicts).reason == "cluster_restricted"


def test_a_missing_verdict_drops_the_cluster() -> None:
    group = cluster([_page("a", "20050101000000"), _page("b", "20060101000000")])[0]
    decision = decide(group, {"a": _verdict("a", "by")})
    assert (decision.destination, decision.reason) == ("dropped", "missing_verdict")


def test_an_all_open_cluster_goes_to_open_with_its_earliest_capture() -> None:
    pages = [
        _page("third", "20100101000000"),
        _page("first", "20040101000000"),
        _page("second", "20070101000000", A_TREE),
    ]
    group = cluster(pages)[0]
    verdicts = {
        "first": _verdict("first", "cc0"),
        "second": _verdict("second", "by"),
        "third": _verdict("third", "pdm"),
    }
    decision = decide(group, verdicts)
    assert decision.destination == "open"
    assert decision.row is not None and decision.row.page_id == "first"


def test_the_decision_does_not_depend_on_input_order() -> None:
    pages = [
        _page("a", "20080101000000", A),
        _page("b", "20050101000000", A_TREE),
        _page("c", "20090101000000", A, digest="Z"),
    ]
    verdicts = {"a": _verdict("a", "by"), "b": _verdict("b", "by-sa"), "c": _verdict("c", "cc0")}
    seen = set()
    for order in itertools.permutations(pages):
        groups = cluster(order)
        assert len(groups) == 1
        decision = decide(groups[0], verdicts)
        seen.add((decision.destination, decision.row.page_id if decision.row else None))
    assert seen == {("sharealike", "b")}


def test_decide_refuses_bad_inputs() -> None:
    group = cluster([_page("a", "20050101000000")])[0]
    with pytest.raises(ValueError):
        decide("not a cluster", {})  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        decide(group, [("a", _verdict("a"))])  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        decide(group, {"a": "A"})  # type: ignore[dict-item]
    with pytest.raises(ValueError):
        decide(group, {"a": _verdict("other")})


@pytest.mark.parametrize(
    "changes",
    [
        {"family": "by-nc"},
        {"tier": "D"},
        {"excluded": 0},
        {"gate_ok": "yes"},
        {"page_id": ""},
    ],
)
def test_verdict_refuses_bad_values(changes: dict[str, object]) -> None:
    values: dict[str, object] = {
        "page_id": "a",
        "family": "by",
        "tier": "A",
        "excluded": False,
        "opted_out": False,
        "gate_ok": True,
    }
    values.update(changes)
    with pytest.raises(ValueError):
        Verdict(**values)  # type: ignore[arg-type]


def test_cluster_decision_refuses_inconsistent_values() -> None:
    page = _page("a", "20050101000000")
    with pytest.raises(ValueError):
        ClusterDecision(destination="open", row=None, reason=None)
    with pytest.raises(ValueError):
        ClusterDecision(destination="dropped", row=page, reason="cluster_restricted")
    with pytest.raises(ValueError):
        ClusterDecision(destination="dropped", row=None, reason="other")
    with pytest.raises(ValueError):
        ClusterDecision(destination="elsewhere", row=page, reason=None)


class _NoSocket:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise OSError("sockets are refused in this test")


def test_no_socket_is_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", _NoSocket)
    with pytest.raises(OSError):
        socket.socket()
    groups = cluster(
        [
            _page("a", "20050101000000"),
            _page("b", "20060101000000", A_TREE),
            _page("c", "20070101000000", A_DOOR),
        ]
    )
    assert _ids(groups) == [["a", "b"], ["c"]]
    decision = decide(groups[0], {"a": _verdict("a", "by"), "b": _verdict("b", "by")})
    assert decision.destination == "open"
