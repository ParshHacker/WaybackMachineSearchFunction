"""The licence gate: what may be exported, what may be shown to other people, and identifier scrubbing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from pastsearch import licences
from pastsearch.licences import (
    CONTEXTS,
    IDENTIFIER_KEYS,
    LICENCE_REASON,
    SOURCE_FIELDS,
    gate,
    lane_allowed,
    load_sources,
    redistributable,
    scrub_identifiers,
    serve_shared_allowed,
)
from pastsearch.models import SOURCES, Hit, Page

ALL_SOURCE_IDS = (
    "live",
    "local",
    "wayback",
    "commoncrawl",
    "arquivo",
    "delicious",
    "hn",
    "dmoz",
    "wikipedia",
    "searxng",
    "bulk",
)


def entry(**overrides: Any) -> dict[str, Any]:
    """One valid manifest entry, with any field replaced."""
    base: dict[str, Any] = {
        "name": "A test source",
        "licence": "CC-BY-4.0",
        "licence_url": "https://example.org/licence",
        "redistributable": "yes",
        "commercial_ok": "yes",
        "serve_shared": True,
        "terms_checked_on": None,
        "notes": "",
    }
    base.update(overrides)
    return base


def write_manifest(tmp_path: Path, sources: dict[str, Any], **top: Any) -> Path:
    path = tmp_path / "sources.json"
    document = {"schema_version": 1, "sources": sources, **top}
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


# ------------------------------------------------------------- the packaged manifest


def test_the_packaged_manifest_loads_and_covers_every_source_id() -> None:
    sources = load_sources()
    assert set(SOURCES) <= set(sources)  # every source a Page may carry today
    assert set(ALL_SOURCE_IDS) <= set(sources)
    for source_id, item in sources.items():
        assert set(item) == set(SOURCE_FIELDS), source_id


def test_the_packaged_manifest_records_the_researched_facts() -> None:
    sources = load_sources()
    delicious = sources["delicious"]
    assert (delicious["redistributable"], delicious["serve_shared"]) == ("no", False)
    assert delicious["commercial_ok"] == "no"
    hn = sources["hn"]
    assert (hn["licence"], hn["redistributable"], hn["serve_shared"]) == (
        "unknown",
        "unknown",
        False,
    )
    assert sources["dmoz"]["licence"] == "CC-BY-3.0"
    assert sources["wikipedia"]["licence"] == "CC-BY-SA-4.0"
    assert sources["commoncrawl"]["redistributable"] == "no"  # extracted text never redistributed
    # Nobody on the team read a licence page today, so no entry claims a check date.
    assert all(item["terms_checked_on"] is None for item in sources.values())


def test_load_sources_returns_a_fresh_copy_each_time() -> None:
    first = load_sources()
    first["delicious"]["serve_shared"] = True
    first["hn"] = {}
    again = load_sources()
    assert again["delicious"]["serve_shared"] is False
    assert again["hn"]["licence"] == "unknown"
    # The functions that read the packaged manifest are not fooled by the edit either.
    assert serve_shared_allowed("delicious") is False


def test_the_cached_packaged_manifest_cannot_be_changed() -> None:
    cached = licences._packaged()
    with pytest.raises(TypeError):
        cached["delicious"]["serve_shared"] = True  # type: ignore[index]
    with pytest.raises(TypeError):
        cached["new"] = {}  # type: ignore[index]
    assert serve_shared_allowed("delicious") is False


def test_a_custom_manifest_path_is_read(tmp_path: Path) -> None:
    path = write_manifest(tmp_path, {"mine": entry()})
    assert load_sources(path) == {"mine": entry()}
    assert load_sources(str(path)) == {"mine": entry()}


# ------------------------------------------------------------------ export gate


def rows_from(*source_ids: str | None) -> list[dict[str, Any]]:
    return [{"url": f"http://example.com/{n}", "source": sid} for n, sid in enumerate(source_ids)]


def test_export_refuses_delicious_hn_commoncrawl_and_unknown_sources() -> None:
    rows = rows_from("delicious", "hn", "commoncrawl", "nope", None, "", "dmoz", "wikipedia")
    kept = gate(rows, "export")
    assert [row["source"] for row in kept] == ["dmoz", "wikipedia"]


def test_export_keeps_only_sources_marked_yes() -> None:
    sources = load_sources()
    for source_id, item in sources.items():
        expected = item["redistributable"] == "yes"
        assert redistributable(source_id) is expected, source_id
        assert bool(gate(rows_from(source_id), "export")) is expected, source_id


def test_redistributable_refuses_unknown_ids_and_rejects_bad_input() -> None:
    assert redistributable("no-such-source") is False
    assert redistributable("dmoz") is True
    with pytest.raises(ValueError, match="source id"):
        redistributable(None)  # type: ignore[arg-type]


def test_an_unknown_licence_is_never_redistributable(tmp_path: Path) -> None:
    path = write_manifest(
        tmp_path,
        {"unclear": entry(licence="unknown", redistributable="unknown", licence_url=None)},
    )
    sources = load_sources(path)
    assert redistributable("unclear", sources) is False
    assert gate(rows_from("unclear"), "export", sources) == []
    # Even a hand-built mapping that says "yes" next to an unknown licence is refused.
    forged = {"unclear": entry(licence="unknown", redistributable="yes")}
    assert redistributable("unclear", forged) is False
    assert gate(rows_from("unclear"), "export", forged) == []


def test_a_manifest_that_marks_an_unknown_licence_redistributable_is_malformed(
    tmp_path: Path,
) -> None:
    path = write_manifest(tmp_path, {"unclear": entry(licence="unknown", redistributable="yes")})
    with pytest.raises(ValueError, match=r"unclear.*redistributable"):
        load_sources(path)


# --------------------------------------------------------------- serving gates


def test_shared_serving_refuses_delicious_and_hn() -> None:
    rows = rows_from("delicious", "hn", "wayback", "live", "local", "arquivo", "dmoz")
    kept = gate(rows, "serve_shared")
    assert [row["source"] for row in kept] == ["wayback", "live", "local", "arquivo", "dmoz"]


def test_shared_serving_refuses_unknown_and_missing_sources() -> None:
    assert gate(rows_from("nope", None, ""), "serve_shared") == []
    assert gate([{"url": "http://example.com/"}], "serve_shared") == []


def test_local_serving_allows_every_row() -> None:
    rows = rows_from(*ALL_SOURCE_IDS, "nope", None)
    rows.append({"url": "http://example.com/no-source"})
    assert gate(rows, "serve_local") == rows


def test_gate_reads_pages_and_mappings_with_source_id() -> None:
    page = Page(url="http://example.com/a", host="", source="wayback")
    secret = Page(url="http://example.com/b", host="", source="delicious")
    mapped = {"url": "http://example.org/c", "source_id": "dmoz"}
    assert gate([page, secret, mapped], "serve_shared") == [page, mapped]
    assert gate([page, secret, mapped], "export") == [mapped]


def test_a_merged_row_is_refused_when_any_lane_that_found_it_is_refused() -> None:
    # A merged row may carry fields from every lane (n_users comes from Delicious).
    merged = Page(
        url="http://example.com/a", host="", source="wayback", lanes=["wayback", "delicious"]
    )
    clean = Page(url="http://example.com/b", host="", source="wayback", lanes=["wayback", "live"])
    assert gate([merged, clean], "serve_shared") == [clean]
    assert gate([merged, clean], "serve_local") == [merged, clean]
    as_dict = merged.to_dict()
    assert gate([as_dict], "serve_shared") == []
    assert (
        gate([{"url": "http://example.com/", "source": "wayback", "lanes": [3]}], "serve_shared")
        == []
    )


def test_gate_follows_the_manifest_it_is_given(tmp_path: Path) -> None:
    path = write_manifest(
        tmp_path,
        {
            "open": entry(),
            "closed": entry(serve_shared=False, redistributable="no"),
        },
    )
    sources = load_sources(path)
    rows = rows_from("open", "closed", "wayback")  # wayback is not in this manifest
    assert [r["source"] for r in gate(rows, "serve_shared", sources)] == ["open"]
    assert [r["source"] for r in gate(rows, "export", sources)] == ["open"]


def test_gate_rejects_a_bad_context_and_a_single_row() -> None:
    assert set(CONTEXTS) == {"export", "serve_shared", "serve_local"}
    with pytest.raises(ValueError, match="context"):
        gate([], "serve")
    with pytest.raises(ValueError, match="rows"):
        gate({"url": "http://example.com/", "source": "dmoz"}, "export")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="rows"):
        gate("dmoz", "export")  # type: ignore[arg-type]


def test_gate_returns_a_new_list_and_keeps_the_order() -> None:
    rows = rows_from("dmoz", "wikipedia", "dmoz")
    kept = gate(rows, "export")
    assert kept == rows and kept is not rows
    assert gate(iter(rows), "serve_local") == rows


# ---------------------------------------------------------------- lane_allowed


def test_lanes_whose_source_may_not_be_shown_are_refused_in_shared_mode() -> None:
    assert lane_allowed("delicious", "shared") == (False, LICENCE_REASON)
    assert lane_allowed("hn", "shared") == (False, "licence")
    assert lane_allowed("wayback", "shared") == (True, "")
    assert lane_allowed("arquivo", "shared") == (True, "")
    assert lane_allowed("no-such-lane", "shared") == (False, "licence")


def test_every_lane_is_allowed_in_local_mode() -> None:
    for lane in (*ALL_SOURCE_IDS, "no-such-lane"):
        assert lane_allowed(lane, "local") == (True, "")


def test_lane_allowed_rejects_a_bad_mode_or_lane() -> None:
    with pytest.raises(ValueError, match="mode"):
        lane_allowed("wayback", "public")
    with pytest.raises(ValueError, match="lane"):
        lane_allowed("", "shared")
    with pytest.raises(ValueError, match="lane"):
        lane_allowed(None, "shared")  # type: ignore[arg-type]


def test_lane_allowed_and_gate_agree_for_every_source() -> None:
    for source_id in ALL_SOURCE_IDS:
        allowed, _ = lane_allowed(source_id, "shared")
        assert bool(gate(rows_from(source_id), "serve_shared")) is allowed, source_id


# ------------------------------------------------------------ malformed manifests


@pytest.mark.parametrize(
    ("item", "field"),
    [
        (entry(serve_shared="true"), "serve_shared"),
        (entry(serve_shared=1), "serve_shared"),
        (entry(redistributable="maybe"), "redistributable"),
        (entry(commercial_ok=True), "commercial_ok"),
        (entry(licence=""), "licence"),
        (entry(licence="CC BY 4.0"), "licence"),
        (entry(licence_url="ftp://example.org/licence"), "licence_url"),
        (entry(licence_url=""), "licence_url"),
        (entry(terms_checked_on="last week"), "terms_checked_on"),
        (entry(terms_checked_on="2026-02-30"), "terms_checked_on"),
        (entry(name=""), "name"),
        (entry(notes=None), "notes"),
        (entry(colour="blue"), "colour"),
        ({k: v for k, v in entry().items() if k != "serve_shared"}, "serve_shared"),
        ("not an object", "test"),
    ],
)
def test_a_malformed_entry_is_refused_naming_the_field(
    tmp_path: Path, item: Any, field: str
) -> None:
    path = write_manifest(tmp_path, {"test": item})
    with pytest.raises(ValueError, match=field):
        load_sources(path)


def test_a_valid_check_date_is_accepted(tmp_path: Path) -> None:
    path = write_manifest(tmp_path, {"test": entry(terms_checked_on="2026-03-01")})
    assert load_sources(path)["test"]["terms_checked_on"] == "2026-03-01"


@pytest.mark.parametrize(
    ("text", "field"),
    [
        ("{not json", "JSON"),
        ("[]", "object"),
        (json.dumps({"sources": {"x": entry()}}), "schema_version"),
        (json.dumps({"schema_version": 2, "sources": {"x": entry()}}), "schema_version"),
        (json.dumps({"schema_version": 1}), "sources"),
        (json.dumps({"schema_version": 1, "sources": {}}), "sources"),
        (json.dumps({"schema_version": 1, "sources": []}), "sources"),
        (json.dumps({"schema_version": 1, "sources": {"Bad Id": entry()}}), "source id"),
        (json.dumps({"schema_version": 1, "sources": {"x": entry()}, "extra": 1}), "extra"),
    ],
)
def test_a_malformed_file_is_refused_naming_the_problem(
    tmp_path: Path, text: str, field: str
) -> None:
    path = tmp_path / "sources.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=field):
        load_sources(path)


def test_a_missing_manifest_file_raises_file_not_found(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_sources(tmp_path / "absent.json")


def test_load_sources_rejects_a_path_of_the_wrong_type() -> None:
    with pytest.raises(ValueError, match="path"):
        load_sources(3)  # type: ignore[arg-type]


# -------------------------------------------------------------------- scrubbing


def test_scrub_removes_identifier_keys_and_leaves_the_rest() -> None:
    row = {
        "url": "http://example.com/a",
        "tags": ["retro", "web"],
        "ts": "2006-05-01",
        "user_id": "8f3a",
        "username": "someone",
        "author": "someone",
        "email": "someone@example.com",
        "ip": "192.0.2.7",
        "by": "someone",
    }
    clean = scrub_identifiers(row)
    assert clean == {"url": "http://example.com/a", "tags": ["retro", "web"], "ts": "2006-05-01"}
    assert row["user_id"] == "8f3a"  # the input is not changed
    assert clean is not row


def test_scrub_matches_keys_whatever_their_spelling_and_depth() -> None:
    row = {
        "UserId": 1,
        "User-Name": "x",
        "IP_Address": "192.0.2.1",
        "meta": {"Author": "x", "title": "kept"},
        "comments": [{"by": "x", "text": "kept"}, "plain"],
        "zip": "kept",
        7: "kept",
    }
    assert scrub_identifiers(row) == {
        "meta": {"title": "kept"},
        "comments": [{"text": "kept"}, "plain"],
        "zip": "kept",
        7: "kept",
    }


def test_every_listed_identifier_key_is_removed() -> None:
    required = {"user_id", "username", "author", "email", "ip"}
    assert required <= IDENTIFIER_KEYS
    row = {key: "x" for key in IDENTIFIER_KEYS} | {"url": "http://example.com/"}
    assert scrub_identifiers(row) == {"url": "http://example.com/"}


def test_scrub_accepts_a_dataclass_and_rejects_other_input() -> None:
    page = Page(url="http://example.com/a", host="", source="wayback")
    assert scrub_identifiers(page) == page.to_dict() | {"lanes": []}
    with pytest.raises(ValueError, match="row"):
        scrub_identifiers(["user_id"])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="row"):
        scrub_identifiers(Page)  # type: ignore[arg-type]


def test_module_exports_are_present() -> None:
    for name in licences.__all__:
        assert hasattr(licences, name), name


# ------------------------------------------------------- fixes from the M1a review


def _hit(lane: str, source: str = "wayback", **fields: Any) -> Hit:
    page_fields = {k: fields.pop(k) for k in ("n_users", "lanes") if k in fields}
    page = Page(url="http://example.com/a", host="", source=source, **page_fields)
    return Hit(page=page, lane=lane, **fields)


def test_a_delicious_lane_hit_on_a_wayback_page_is_not_served_or_exported() -> None:
    hit = _hit("delicious", evidence_date="2006-03-01", evidence_basis="bookmark",
               evidence_count=12)  # fmt: skip
    assert hit.to_dict()["lanes"] == ["wayback"]  # the page alone would pass
    assert lane_allowed("delicious", "shared") == (False, "licence")
    for row in (hit, hit.to_dict()):
        assert gate([row], "serve_shared") == []
        assert gate([row], "export") == []
        assert gate([row], "serve_local") == [row]


@pytest.mark.parametrize("lane", ["hn", "searxng", "no-such-lane"])
def test_a_hit_from_any_refused_lane_is_refused_in_shared_mode(lane: str) -> None:
    hit = _hit(lane)
    assert gate([hit], "serve_shared") == [] and gate([hit.to_dict()], "serve_shared") == []


def test_hit_objects_are_gated_through_their_page() -> None:
    fine = _hit("wayback")
    assert gate([fine], "serve_shared") == [fine]  # before: dropped, a Hit has no .source
    assert gate([fine.to_dict()], "serve_shared") == [fine.to_dict()]
    hidden = _hit("wayback", source="delicious")
    assert gate([fine, hidden], "serve_shared") == [fine]
    merged = _hit("wayback", lanes=["wayback", "hn"])
    assert gate([merged], "serve_shared") == []


def test_delicious_fields_mark_a_row_as_delicious_whatever_its_lane() -> None:
    counted = _hit("wayback", n_users=37)
    bookmarked = _hit("wayback", evidence_date="2006", evidence_basis="bookmark")
    listed = _hit("wayback", evidence_date="2006", evidence_basis="listing")
    for row in (counted, counted.to_dict(), bookmarked, bookmarked.to_dict()):
        assert gate([row], "serve_shared") == []
    assert gate([listed], "serve_shared") == [listed]
    assert (
        gate([{"url": "http://example.com/", "source": "wayback", "lane": ""}], "serve_shared")
        == []
    )


def test_scrub_drops_plural_and_other_common_person_keys() -> None:
    row = {
        "dc:creator": "someone",
        "owner": "someone",
        "owner_id": 9,
        "creator": "someone",
        "first_name": "A",
        "last_name": "B",
        "user_ids": [1],
        "users": ["someone"],
        "authors": ["someone"],
        "name": "a site name",
        "title": "kept",
    }
    assert scrub_identifiers(row) == {"name": "a site name", "title": "kept"}


def test_scrub_drops_author_tags_held_as_values() -> None:
    hn = {
        "author": "someuser",
        "_tags": ["story", "author_someuser", "story_1", "AUTHOR_other"],
        "_highlightResult": {"author": {"value": "someuser"}, "title": {"value": "kept"}},
        "title": "kept",
    }
    clean = scrub_identifiers(hn)
    assert clean == {
        "_tags": ["story", "story_1"],
        "_highlightResult": {"title": {"value": "kept"}},
        "title": "kept",
    }
    assert "someuser" not in json.dumps(clean)
