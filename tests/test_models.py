"""Tests for pastsearch.models: the Page object and its date basis."""

from __future__ import annotations

import json

import pytest

from pastsearch.models import DATE_BASES, SOURCES, Page, date_basis_for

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
    assert set(SOURCES) == {
        "live",
        "local",
        "wayback",
        "commoncrawl",
        "arquivo",
        "delicious",
        "hn",
        "searxng",
    }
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
