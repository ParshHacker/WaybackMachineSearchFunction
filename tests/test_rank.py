"""Ranking (pastsearch/rank.py): floor, tiers, fusion, agreement, merging and the voice cap."""

from __future__ import annotations

import copy
import math
import random
from typing import Any

import pytest

from pastsearch.dating import PERIOD_ORDER
from pastsearch.lanes import Window, hit_id_for
from pastsearch.models import Hit, Page
from pastsearch.rank import (
    AGREEMENT_BONUS,
    DEFAULT_WEIGHTS,
    FAMILY,
    FLOOR_RATIO,
    RANK_MODES,
    RRF_K,
    TIER_ORDER,
    VOICE_CAP,
    rank,
    voice_group,
)

W2005 = Window.of("2005", "2005")
SOURCE_OF = {"local": "wayback", "arquivo": "arquivo", "delicious": "delicious", "hn": "hn"}


def hit(
    url: str,
    lane: str,
    score: float = 1.0,
    *,
    capture: str | None = "2005-06-01T00:00:00Z",
    dateline: str | None = None,
    evidence_date: str | None = None,
    basis: str | None = None,
    count: int = 0,
    label: str = "U",
    voice: str = "",
    extra: dict[str, Any] | None = None,
) -> Hit:
    page = Page(url=url, host="", source=SOURCE_OF[lane], capture_ts=capture, dateline=dateline)
    return Hit(page=page, lane=lane, score=score, evidence_date=evidence_date,
               evidence_basis=basis, evidence_count=count, label=label, voice=voice,
               extra=extra or {})  # fmt: skip


def urls(hits: list[Hit]) -> list[str]:
    return [h.page.url for h in hits]


# ---------------------------------------------------------------- constants


def test_the_constants_are_the_contracts() -> None:
    assert (RRF_K, FLOOR_RATIO, VOICE_CAP, AGREEMENT_BONUS) == (60, 0.25, 3, 0.01)
    assert RANK_MODES == ("gated", "brief")
    assert TIER_ORDER["gated"] == PERIOD_ORDER == ("P1", "P2", "E", "P3", "B", "L", "U")
    assert TIER_ORDER["brief"] == ("P1", "P2", "P3", "E", "B", "L", "U")
    assert dict(DEFAULT_WEIGHTS) == {"local": 1.0, "arquivo": 1.0, "delicious": 0.8, "hn": 0.8}
    assert FAMILY["delicious"] == FAMILY["hn"] == "crowd"
    assert FAMILY["local"] == FAMILY["bulk"] == FAMILY["live"] == "text"
    assert FAMILY["arquivo"] == FAMILY["wayback"] == FAMILY["commoncrawl"] == "archive"


# ------------------------------------------------------------------- floor


def test_the_floor_drops_a_weak_lane_hit_before_fusion() -> None:
    # B is period evidence (P2) and would rank first by tier; its lane score is 0.2 of the top.
    lanes = {
        "local": [
            hit("http://a.example.com/", "local", 1.0, capture="2008-01-01T00:00:00Z"),
            hit("http://b.example.org/", "local", 0.2),
        ]
    }
    gated = rank(lanes, W2005)
    assert urls(gated) == ["http://a.example.com/"]
    brief = rank(lanes, W2005, rank_mode="brief")
    assert urls(brief) == ["http://b.example.org/", "http://a.example.com/"]
    assert brief[0].label == "P2" and brief[1].label == "L"


def test_the_floor_is_relative_to_each_lanes_own_top() -> None:
    lanes = {
        "local": [
            hit("http://top.example.com/", "local", 10.0),
            hit("http://edge.example.com/", "local", 2.5),  # exactly a quarter: kept
            hit("http://under.example.com/", "local", 2.49),
        ],
        "arquivo": [
            hit("http://one.example.org/", "arquivo", 1.0),
            hit("http://low.example.org/", "arquivo", 0.3),  # low beside local, fine in its lane
        ],
    }
    found = set(urls(rank(lanes, W2005)))
    assert "http://edge.example.com/" in found and "http://low.example.org/" in found
    assert "http://under.example.com/" not in found


def test_no_floor_when_the_top_score_is_not_positive() -> None:
    lanes = {"local": [hit("http://a.example.com/", "local", 0.0),
                       hit("http://b.example.com/x", "local", -5.0)]}  # fmt: skip
    assert len(rank(lanes, W2005)) == 2


# ------------------------------------------------------------------- tiers


def test_a_later_capture_never_ranks_above_in_window_evidence() -> None:
    later = hit("http://later.example.com/", "local", 9.0, capture="2009-01-01T00:00:00Z")
    early = hit("http://early.example.org/", "local", 1.0, dateline="2004-05-01")
    ranked = rank({"local": [later, early]}, W2005, rank_mode="brief")
    assert [h.label for h in ranked] == ["E", "L"]
    assert urls(ranked) == ["http://early.example.org/", "http://later.example.com/"]
    # Same relevance, in two lanes: still E first.
    same = rank(
        {
            "local": [hit("http://later.example.com/", "local", capture="2009-01-01T00:00:00Z")],
            "arquivo": [hit("http://early.example.org/", "arquivo", dateline="2004-05-01")],
        },
        W2005,
    )
    assert [h.label for h in same] == ["E", "L"]


def test_p3_ranks_below_e_when_gated_and_above_it_in_brief_mode() -> None:
    p3 = hit("http://p3.example.com/", "local", 1.0, dateline="2005-03-01",
             capture="2008-01-01T00:00:00Z")  # fmt: skip
    e = hit("http://e.example.org/", "local", 1.0, dateline="2004-01-01")
    lanes = {"local": [p3, e]}
    assert [h.label for h in rank(lanes, W2005)] == ["E", "P3"]
    assert [h.label for h in rank(lanes, W2005, rank_mode="brief")] == ["P3", "E"]


def test_every_hit_is_labelled_again_for_the_window() -> None:
    stale = hit("http://a.example.com/", "local", dateline="2005-02-01", label="U")
    assert rank({"local": [stale]}, W2005)[0].label == "P1"
    assert rank({"local": [stale]}, Window.of("2006", "2007"))[0].label == "B"


# ------------------------------------------------------------- fusion, merge


def test_rrf_counts_each_lane_once_at_its_best_rank() -> None:
    url = "http://same.example.com/page"
    lanes = {
        "local": [
            hit(url, "local", 5.0, capture="2005-06-01T00:00:00Z"),
            hit(
                "https://www.same.example.com/page/", "local", 4.0, capture="2005-07-01T00:00:00Z"
            ),  # the same address, another capture
            hit("http://other.example.org/", "local", 3.0),
        ],
        "arquivo": [hit("http://first.example.net/", "arquivo", 1.0), hit(url, "arquivo", 0.9)],
    }
    ranked = {h.page.url: h for h in rank(lanes, W2005)}
    merged = ranked[url]
    assert merged.extra["rrf"] == pytest.approx(1 / (RRF_K + 1) + 1 / (RRF_K + 2))
    assert merged.extra["lanes"] == ["arquivo", "local"]
    assert merged.extra["families"] == ["archive", "text"]
    assert merged.score == pytest.approx(merged.extra["rrf"] + AGREEMENT_BONUS)
    # local ranks: same=1, its second capture=2, other=3.
    assert ranked["http://other.example.org/"].extra["rrf"] == pytest.approx(1 / (RRF_K + 3))
    assert len(ranked) == 3  # one hit per address


def test_weights_scale_the_fusion_and_a_missing_lane_weighs_one() -> None:
    lanes = {"delicious": [hit("http://a.example.com/", "delicious", 2.0, capture=None)]}
    assert rank(lanes, W2005)[0].extra["rrf"] == pytest.approx(0.8 / (RRF_K + 1))
    assert rank(lanes, W2005, weights={"local": 3.0})[0].extra["rrf"] == pytest.approx(
        1.0 / (RRF_K + 1)
    )
    assert rank(lanes, W2005, weights={"delicious": 2.0})[0].extra["rrf"] == pytest.approx(
        2.0 / (RRF_K + 1)
    )
    # Inside a tier, the heavier lane's hit wins at equal ranks.
    both = {
        "local": [hit("http://light.example.com/", "local")],
        "arquivo": [hit("http://heavy.example.org/", "arquivo")],
    }
    assert urls(rank(both, W2005, weights={"arquivo": 2.0}))[0] == "http://heavy.example.org/"
    assert urls(rank(both, W2005, weights={"local": 2.0}))[0] == "http://light.example.com/"


def test_agreement_counts_families_not_lanes_or_rows() -> None:
    url = "http://crowd.example.com/"
    crowd = rank(
        {
            "delicious": [hit(url, "delicious", 2.0, capture=None),
                          hit("https://crowd.example.com", "delicious", 1.5, capture=None)],
            "hn": [hit(url, "hn", 1.0, capture=None)],
        },
        W2005,
    )  # fmt: skip
    assert len(crowd) == 1
    assert crowd[0].extra["families"] == ["crowd"]
    assert crowd[0].score == pytest.approx(crowd[0].extra["rrf"])  # no bonus

    three = rank(
        {
            "local": [hit(url, "local")],
            "arquivo": [hit(url, "arquivo")],
            "delicious": [hit(url, "delicious", capture=None)],
        },
        W2005,
    )
    assert three[0].extra["families"] == ["archive", "crowd", "text"]
    assert three[0].score - three[0].extra["rrf"] == pytest.approx(0.02)


def test_the_merged_hit_keeps_its_representatives_page() -> None:
    url = "http://blog.example.com/post"
    local = hit(url, "local", dateline="2005-03-01", capture="2005-06-01T00:00:00Z",
                extra={"page_id": 7})  # fmt: skip
    arquivo = hit(url, "arquivo", capture="2005-01-15T00:00:00Z", extra={"raw_url": "x"})
    later = hit(url, "hn", capture="2010-01-01T00:00:00Z")
    [merged] = rank({"local": [local], "arquivo": [arquivo], "hn": [later]}, W2005)
    assert merged.label == "P1"
    assert (merged.page.capture_ts, merged.page.dateline) == ("2005-06-01T00:00:00Z", "2005-03-01")
    assert merged.page.source == "wayback" and merged.lane == "local"
    assert merged.page.lanes == ["arquivo", "hn", "local"]
    assert merged.extra["page_id"] == 7 and "raw_url" not in merged.extra
    assert merged.hit_id == hit_id_for(merged.page)
    # With the period copy elsewhere, the other lane's page represents it; no upgrade.
    weak_local = hit(url, "local", capture="2011-01-01T00:00:00Z")
    [other] = rank({"local": [weak_local], "arquivo": [arquivo]}, W2005)
    assert (other.lane, other.label, other.page.capture_ts) == (
        "arquivo",
        "P2",
        arquivo.page.capture_ts,
    )


def test_a_representative_tie_goes_to_the_heavier_lane_then_the_name() -> None:
    url = "http://tie.example.com/"
    lanes = {
        "local": [hit(url, "local", capture="2005-02-01T00:00:00Z")],
        "arquivo": [hit(url, "arquivo", capture="2005-03-01T00:00:00Z")],
    }
    assert rank(lanes, W2005)[0].lane == "arquivo"  # equal weights: by name
    assert rank(lanes, W2005, weights={"local": 1.5})[0].lane == "local"


def test_evidence_comes_from_the_entry_with_the_most_evidence() -> None:
    url = "http://zebra.example.com/2005.html"
    local = hit(url, "local", dateline="2005-05-10")
    delicious = hit(url, "delicious", 1.3, capture=None, evidence_date="2005-03-01T00:00:00Z",
                    basis="bookmark", count=3, extra={"tags": ["zebra"]})  # fmt: skip
    hn = hit(url, "hn", capture=None, evidence_date="2005-01-01T00:00:00Z", basis="post", count=1)
    [merged] = rank({"local": [local], "delicious": [delicious], "hn": [hn]}, W2005)
    assert merged.lane == "local" and merged.label == "P1"
    assert (merged.evidence_date, merged.evidence_basis, merged.evidence_count) == (
        "2005-03-01T00:00:00Z", "bookmark", 3,
    )  # fmt: skip
    # Ties on the count go to the earliest evidence date.
    hn3 = hit(url, "hn", capture=None, evidence_date="2004-12-01T00:00:00Z", basis="post", count=3)
    [tied] = rank({"delicious": [delicious], "hn": [hn3]}, W2005)
    assert (tied.evidence_basis, tied.evidence_date) == ("post", "2004-12-01T00:00:00Z")
    # No evidence anywhere: None, None, 0.
    [plain] = rank({"local": [local]}, W2005)
    assert (plain.evidence_date, plain.evidence_basis, plain.evidence_count) == (None, None, 0)
    # A Delicious hit alone is undated by its bookmark: label U.
    [alone] = rank({"delicious": [delicious]}, W2005)
    assert alone.label == "U" and alone.evidence_count == 3


# --------------------------------------------------------------- voice cap


def test_at_most_three_hits_per_voice() -> None:
    same = [hit(f"http://one.example.com/{i}", "local", 10.0 - i) for i in range(5)]
    other = hit("http://two.example.org/", "local", 3.0)
    ranked = rank({"local": [*same, other]}, W2005)
    assert urls(ranked) == [
        "http://one.example.com/0", "http://one.example.com/1", "http://one.example.com/2",
        "http://two.example.org/",
    ]  # fmt: skip
    # The voice set by finish_hits is what counts.
    voiced = [hit(f"http://h{i}.example.net/", "local", 5.0 - i, voice="shared") for i in range(5)]
    assert len(rank({"local": voiced}, W2005)) == VOICE_CAP


def test_voice_group_falls_back_to_the_voice_key_then_the_url_key() -> None:
    assert voice_group(hit("http://www.example.com/a", "local")) == "example.com"
    assert voice_group(hit("http://www.example.com/a", "local", voice="v")) == "v"


# ------------------------------------------------------- order and stability


def _mixed() -> dict[str, list[Hit]]:
    return {
        "local": [
            hit("http://a.example.com/1", "local", 5.0, dateline="2005-01-02"),
            hit("http://b.example.org/", "local", 4.0),
            hit("http://c.example.net/", "local", 3.0, capture="2007-01-01T00:00:00Z"),
            hit("http://d.example.com/p", "local", 2.0, dateline="2004-01-01"),
        ],
        "arquivo": [
            hit("http://b.example.org/", "arquivo", 1.0, capture="2005-03-01T00:00:00Z"),
            hit("http://e.example.org/", "arquivo", 0.8),
        ],
        "delicious": [
            hit("http://a.example.com/1", "delicious", 2.0, capture=None,
                evidence_date="2005-02-01T00:00:00Z", basis="bookmark", count=2),
            hit("http://f.example.net/", "delicious", 1.1, capture=None,
                evidence_date="2005-02-01T00:00:00Z", basis="bookmark", count=1),
        ],
        "hn": [hit("http://f.example.net/", "hn", 1.0, capture=None,
                   evidence_date="2005-04-01T00:00:00Z", basis="post", count=1)],
    }  # fmt: skip


def test_the_result_is_stable_under_reordering_of_the_input() -> None:
    expected = [h.to_dict() for h in rank(_mixed(), W2005)]
    rng = random.Random(7)
    for _ in range(20):
        lanes = _mixed()
        names = list(lanes)
        rng.shuffle(names)
        shuffled = {}
        for name in names:
            rows = list(lanes[name])
            rng.shuffle(rows)
            shuffled[name] = rows
        assert [h.to_dict() for h in rank(shuffled, W2005)] == expected


def test_tier_then_score_then_url_key_order() -> None:
    ranked = rank(_mixed(), W2005)
    tiers = [TIER_ORDER["gated"].index(h.label) for h in ranked]
    assert tiers == sorted(tiers)
    for first, second in zip(ranked, ranked[1:], strict=False):
        if first.label == second.label:
            assert first.score >= second.score


def test_leave_one_lane_out_still_ranks_every_remaining_hit() -> None:
    full = _mixed()
    for missing in list(full):
        lanes = {name: hits for name, hits in full.items() if name != missing}
        ranked = rank(lanes, W2005, rank_mode="brief")
        expected = {h.page.url for hits in lanes.values() for h in hits}
        assert {h.page.url for h in ranked} == expected
    assert rank({}, W2005) == []
    assert rank({"local": []}, W2005) == []


def test_the_input_is_never_changed() -> None:
    lanes = _mixed()
    before = copy.deepcopy({name: [h.to_dict() for h in hits] for name, hits in lanes.items()})
    rank(lanes, W2005)
    assert {name: [h.to_dict() for h in hits] for name, hits in lanes.items()} == before


def test_every_output_hit_carries_its_id_score_and_extra() -> None:
    for h in rank(_mixed(), W2005):
        assert h.hit_id == hit_id_for(h.page)
        assert set(h.extra) >= {"lanes", "families", "rrf"}
        assert h.extra["lanes"] == sorted(h.extra["lanes"]) == h.page.lanes
        bonus = AGREEMENT_BONUS * (len(h.extra["families"]) - 1)
        assert math.isclose(h.score, h.extra["rrf"] + bonus)


# ------------------------------------------------------------------ errors


@pytest.mark.parametrize(
    "kwargs",
    [
        {"rank_mode": "fancy"},
        {"rank_mode": None},
        {"weights": {"local": float("nan")}},
        {"weights": {"local": float("inf")}},
        {"weights": {"local": -0.1}},
        {"weights": {"local": True}},
        {"weights": {"local": "1"}},
        {"weights": [("local", 1.0)]},
    ],
)
def test_bad_arguments_raise_value_error(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        rank({"local": [hit("http://a.example.com/", "local")]}, W2005, **kwargs)


def test_a_key_that_differs_from_its_hits_lane_raises() -> None:
    with pytest.raises(ValueError, match="lane"):
        rank({"arquivo": [hit("http://a.example.com/", "local")]}, W2005)
    with pytest.raises(ValueError):
        rank({"local": ["not a hit"]}, W2005)  # type: ignore[list-item]
    with pytest.raises(ValueError):
        rank({"local": [hit("http://a.example.com/", "local")]}, ("2005", "2005"))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        rank([("local", [])], W2005)  # type: ignore[arg-type]


def test_a_zero_weight_is_allowed() -> None:
    ranked = rank({"hn": [hit("http://a.example.com/", "hn", capture=None)]}, W2005,
                  weights={"hn": 0.0})  # fmt: skip
    assert ranked[0].extra["rrf"] == 0.0
