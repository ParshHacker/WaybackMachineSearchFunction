"""Tests for pastsearch.models: the Page object, its date basis, and the Hit every lane returns."""

from __future__ import annotations

import json
import math

import pytest

from pastsearch.models import (
    DATE_BASES,
    EVIDENCE_BASES,
    PERIOD_EVIDENCE_LABELS,
    PERIOD_LABELS,
    SOURCES,
    Hit,
    Page,
    date_basis_for,
)

# Every field a page object carries (brief section 6, plus the team's additions).
PAGE_KEYS = {
    "url",
    "host",
    "title",
    "snippet",
    "source",
    "capture_ts",
    "dateline",
    "date_basis",
    "replay_url",
    "digest",
    "n_users",
    "relevance",
    "lanes",
}


def test_defaults() -> None:
    page = Page(url="http://example.com/a", host="example.com")
    assert page.source == "local" and page.date_basis == "unknown"
    assert page.title is None and page.snippet is None
    assert page.capture_ts is None and page.dateline is None
    assert page.replay_url is None and page.digest is None
    assert page.n_users is None and page.relevance is None
    assert page.lanes == []


def test_an_empty_host_is_filled_in_from_the_url() -> None:
    assert Page(url="http://www.Example.COM:8080/x", host="").host == "example.com"
    assert Page(url="https://blog.example.org/", host="given.example").host == "given.example"


def test_to_dict_has_every_field_and_is_json_ready() -> None:
    page = Page(
        url="http://old.example.net/post",
        host="",
        title="Post",
        snippet="…the netbook…",
        source="wayback",
        capture_ts="2009-05-20T08:30:00Z",
        dateline="2009-05-12",
        date_basis="dateline",
        replay_url="https://web.archive.org/web/20090520083000/http://old.example.net/post",
        digest="ABCDEFGHIJKLMNOPQRSTUVWXYZ234567",
        relevance=3.5,
    )
    data = page.to_dict()
    assert set(data) == PAGE_KEYS
    assert data["host"] == "old.example.net" and data["source"] == "wayback"
    assert data["dateline"] == "2009-05-12" and data["date_basis"] == "dateline"
    assert json.loads(json.dumps(data)) == data


def test_lanes_default_to_the_source_and_keep_what_was_merged() -> None:
    assert Page(url="http://a.example/", host="", source="delicious").to_dict()["lanes"] == [
        "delicious"
    ]
    merged = Page(url="http://a.example/", host="", source="local", lanes=["local", "hn"])
    assert merged.to_dict()["lanes"] == ["local", "hn"]
    data = merged.to_dict()
    data["lanes"].append("arquivo")
    assert merged.lanes == ["local", "hn"]  # the dict is a copy


def test_lanes_are_copied_on_construction() -> None:
    given = ["local"]
    page = Page(url="http://a.example/", host="", lanes=given)
    given.append("hn")
    assert page.lanes == ["local"]


@pytest.mark.parametrize("source", SOURCES)
def test_every_known_source_is_accepted(source: str) -> None:
    assert Page(url="http://a.example/", host="", source=source).source == source


def test_the_sources_and_bases_are_the_contracted_ones() -> None:
    # The M0 names keep their places; new ones are only ever appended.
    assert SOURCES[:8] == (
        "live",
        "local",
        "wayback",
        "commoncrawl",
        "arquivo",
        "delicious",
        "hn",
        "searxng",
    )
    assert set(SOURCES) == set(SOURCES[:8]) | {"dmoz", "wikipedia", "bulk"}
    assert len(SOURCES) == len(set(SOURCES))
    assert DATE_BASES == ("dateline", "capture", "bookmark", "unknown")


@pytest.mark.parametrize("field, value", [("source", "google"), ("date_basis", "guess")])
def test_an_unknown_source_or_date_basis_is_an_error(field: str, value: str) -> None:
    with pytest.raises(ValueError):
        Page(url="http://a.example/", host="", **{field: value})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "dateline, capture_ts, bookmark, expected",
    [
        ("2009-05-12", "2009-05-20T08:30:00Z", True, "dateline"),
        ("2009-05-12", None, False, "dateline"),
        (None, "2009-05-20T08:30:00Z", True, "capture"),
        ("", "2009-05-20T08:30:00Z", False, "capture"),
        ("   ", None, True, "bookmark"),
        (None, None, True, "bookmark"),
        (None, "", False, "unknown"),
        (None, None, False, "unknown"),
    ],
)
def test_date_basis_is_the_strongest_date_present(
    dateline: str | None, capture_ts: str | None, bookmark: bool, expected: str
) -> None:
    assert date_basis_for(dateline, capture_ts, bookmark) == expected
    assert expected in DATE_BASES


# ---------------------------------------------------------------------- Hit

HIT_FIELDS = {
    "lane",
    "score",
    "evidence_date",
    "evidence_basis",
    "evidence_count",
    "label",
    "voice",
    "hit_id",
    "extra",
}


def _page() -> Page:
    return Page(
        url="http://blog.example.com/2006/05/netbooks.html",
        host="",
        title="Netbooks",
        source="wayback",
        capture_ts="2006-06-01T00:00:00Z",
        dateline="2006-05-20",
        date_basis="dateline",
    )


def test_hit_defaults() -> None:
    hit = Hit(page=_page(), lane="local")
    assert hit.score == 0.0 and isinstance(hit.score, float)
    assert hit.evidence_date is None and hit.evidence_basis is None
    assert hit.evidence_count == 0
    assert hit.label == "U" and hit.voice == "" and hit.hit_id == "" and hit.extra == {}
    assert not hit.is_period_evidence


def test_the_period_labels_and_evidence_bases_are_the_contracted_ones() -> None:
    assert PERIOD_LABELS == ("P1", "P2", "E", "P3", "B", "L", "U")  # strongest first
    assert PERIOD_EVIDENCE_LABELS == ("P1", "P2", "E")
    assert EVIDENCE_BASES == ("bookmark", "listing", "citation", "post")
    from pastsearch import dating

    # One definition: models repeats dating's objects, it does not copy them.
    assert PERIOD_LABELS is dating.PERIOD_ORDER
    assert PERIOD_EVIDENCE_LABELS is dating.PERIOD_EVIDENCE


@pytest.mark.parametrize("label", PERIOD_LABELS)
def test_every_period_label_is_accepted_and_only_three_are_evidence(label: str) -> None:
    hit = Hit(page=_page(), lane="local", label=label)
    assert hit.label == label
    assert hit.is_period_evidence == (label in {"P1", "P2", "E"})


@pytest.mark.parametrize("basis", [None, *EVIDENCE_BASES])
def test_every_evidence_basis_is_accepted(basis: str | None) -> None:
    assert Hit(page=_page(), lane="delicious", evidence_basis=basis).evidence_basis == basis


def test_hit_to_dict_is_the_page_plus_the_hit_fields_and_json_ready() -> None:
    page = _page()
    hit = Hit(
        page=page,
        lane="delicious",
        score=2,
        evidence_date="2006-05-21",
        evidence_basis="bookmark",
        evidence_count=4,
        label="P1",
        voice="blog.example.com",
        hit_id="h-1",
        extra={"tags": ["netbook", "eeepc"], "n": 4},
    )
    data = hit.to_dict()
    assert set(data) == PAGE_KEYS | HIT_FIELDS
    for key, value in page.to_dict().items():
        assert data[key] == value  # every page field, unchanged
    assert data["lane"] == "delicious" and data["score"] == 2.0
    assert data["evidence_date"] == "2006-05-21" and data["evidence_basis"] == "bookmark"
    assert data["evidence_count"] == 4 and data["label"] == "P1"
    assert data["voice"] == "blog.example.com" and data["hit_id"] == "h-1"
    assert data["extra"] == {"tags": ["netbook", "eeepc"], "n": 4}
    # The three dates stay apart: the evidence date never replaces the page's dates.
    assert data["capture_ts"] == "2006-06-01T00:00:00Z" and data["dateline"] == "2006-05-20"
    assert json.loads(json.dumps(data)) == data


def test_hit_extra_is_copied_in_and_out() -> None:
    given = {"tags": ["a"]}
    hit = Hit(page=_page(), lane="local", extra=given)
    given["tags"].append("b")
    assert hit.extra == {"tags": ["a"]}
    out = hit.to_dict()
    out["extra"]["tags"].append("c")
    assert hit.extra == {"tags": ["a"]}


def test_hit_blank_evidence_date_means_none() -> None:
    assert Hit(page=_page(), lane="local", evidence_date="  ").evidence_date is None
    assert Hit(page=_page(), lane="local", evidence_date="20060521").evidence_date == "20060521"


@pytest.mark.parametrize(
    "overrides",
    [
        {"page": {"url": "http://a.example/"}},
        {"page": None},
        {"lane": ""},
        {"lane": "   "},
        {"lane": None},
        {"score": math.nan},
        {"score": math.inf},
        {"score": "1.0"},
        {"score": True},
        {"evidence_date": "last spring"},
        {"evidence_date": "2006-02-30"},
        {"evidence_date": 2006},
        {"evidence_basis": "tweet"},
        {"evidence_basis": ""},
        {"evidence_count": -1},
        {"evidence_count": 1.5},
        {"evidence_count": True},
        {"label": "P4"},
        {"label": "p1"},
        {"label": None},
        {"voice": None},
        {"hit_id": 7},
        {"extra": None},
        {"extra": {1: "x"}},
        {"extra": {"when": object()}},
        {"extra": {"bad": math.nan}},
    ],
)
def test_hit_refuses_bad_values(overrides: dict[str, object]) -> None:
    values: dict[str, object] = {"page": _page(), "lane": "local"}
    values.update(overrides)
    with pytest.raises(ValueError):
        Hit(**values)  # type: ignore[arg-type]


# ------------------------------------------------------- fixes from the M1a review


def test_a_hit_never_carries_per_person_identifiers_in_extra() -> None:
    from pastsearch import envelope

    upstream = {"author": "someuser", "_tags": ["story", "author_someuser"], "points": 7}
    hit = Hit(
        page=Page(url="http://example.com/", host="", source="hn"),
        lane="hn",
        extra={"hn": upstream, "user_id": "u-123", "tags": ["retro"]},
    )
    assert hit.extra == {"hn": {"_tags": ["story"], "points": 7}, "tags": ["retro"]}
    assert upstream["author"] == "someuser"  # the caller's dict is not changed
    hit.extra["owner"] = "someuser"  # set after the Hit was made
    text = json.dumps(envelope.ok({"results": [hit.to_dict()]}))
    for leak in ("someuser", "u-123"):
        assert leak not in text, leak


# ------------------------------------------------------- Build 2: reserved extra keys


def test_the_reserved_extra_keys_survive_the_scrub_and_identifiers_do_not() -> None:
    from pastsearch.licences import scrub_identifiers
    from pastsearch.models import RESERVED_EXTRA_KEYS

    assert RESERVED_EXTRA_KEYS == (
        "page_id", "input_id", "lanes", "families", "rrf", "raw_url", "tags", "points",
        "num_comments", "hn_id",
    )  # fmt: skip
    reserved = {
        "page_id": 12,
        "input_id": "cc-2009",
        "lanes": ["delicious", "local"],
        "families": ["crowd", "text"],
        "rrf": 0.0325,
        "raw_url": "https://web.archive.org/web/20050601000000id_/http://example.com/",
        # The tag values "author_x" and "author_someuser" name a person and go (contract 5.2:
        # the test is about the value; a key "author_x" is kept by the frozen scrub).
        "tags": ["zebra", "author_x", "author_someuser", "retro"],
        "points": 42,
        "num_comments": 7,
        "hn_id": "8863",
    }
    identifiers = {"author": "someuser", "user_id": "u-123"}
    hit = Hit(page=_page(), lane="hn", extra={**reserved, **identifiers})
    expected = {**reserved, "tags": ["zebra", "retro"]}
    assert hit.extra == expected
    assert hit.to_dict()["extra"] == expected
    assert scrub_identifiers({**reserved, **identifiers}) == expected
    assert scrub_identifiers({"tags": ["author_x"]}) == {"tags": []}
    text = json.dumps(hit.to_dict())
    for leak in ("someuser", "u-123", "author_x"):
        assert leak not in text, leak
    # author_x as a list item (Algolia's HN _tags form) is dropped at any depth.
    nested = Hit(page=_page(), lane="hn", extra={"hn_id": "1", "story": {"_tags": ["author_x"]}})
    assert nested.extra == {"hn_id": "1", "story": {"_tags": []}}
