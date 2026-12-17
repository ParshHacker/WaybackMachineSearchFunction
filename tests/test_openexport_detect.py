"""Tests for pastsearch.openexport.detect: licence evidence and tiers from one page.

Each case of the code_spec test list and of contract section 14.1 has its own
fixture under tests/fixtures/openexport_detect_*.html, and the reviewed rights
files are under tests/fixtures/openexport_rights/. Small variations of a
fixture are made in the test by replacing one exact piece of its text, which
the helper checks is there, so a changed fixture fails loudly.
"""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Any

import pytest
from lxml import html as lxml_html

from pastsearch.openexport import detect as detect_module
from pastsearch.openexport.detect import (
    DETECTOR_VERSION,
    FAMILIES,
    GRANT_PHRASES,
    LICENCE_NAMES,
    MACHINE_SIGNALS,
    REASONS,
    REGIONS,
    RESTRICTION_PHRASES,
    ROUTES,
    SYNDICATION_MARKERS,
    TIERS,
    UNKNOWN_REGION,
    VOICE_STATES,
    DomainReview,
    Evidence,
    EvidenceItem,
    FederalHost,
    Rights,
    default_regions,
    detect,
    is_restricted_licence_url,
    load_rights,
    normalise_licence_url,
    spdx_id,
)

FIXTURES = Path(__file__).parent / "fixtures"
RIGHTS_DIR = FIXTURES / "openexport_rights"
PAGE = "https://www.example.com/roses.html"
TS = "20080315120000"
REVIEWED = "https://www.example.org/garden/perennials.html"
FEDERAL = "https://agency.example.net/reports/2008/rivers.html"
PLANET = "https://planet.example.com/roses.html"
CC_BY_4 = "https://creativecommons.org/licenses/by/4.0/"
CC_BY_SA_4 = "https://creativecommons.org/licenses/by-sa/4.0/"
LINK_HEADER = ("Link", f'<{CC_BY_4}>; rel="license"')
LANGUAGES = {"en", "fr", "de", "es", "pt", "it"}


def _fixture(name: str) -> bytes:
    return (FIXTURES / f"openexport_detect_{name}.html").read_bytes()


def _variant(name: str, old: str, new: str) -> str:
    """The fixture's text with one exact piece replaced; the piece must be there once."""
    text = _fixture(name).decode("utf-8")
    assert text.count(old) == 1, f"{old!r} is not in {name} exactly once"
    return text.replace(old, new)


def _run(
    name: str,
    *,
    page_url: str = PAGE,
    capture_ts: str = TS,
    headers: Any = (),
    rights: Rights | None = None,
    regions: Any = None,
) -> Evidence:
    return detect(
        _fixture(name),
        page_url=page_url,
        capture_ts=capture_ts,
        headers=headers,
        rights=Rights() if rights is None else rights,
        regions=regions,
    )


def _items(evidence: Evidence, signal: str) -> list[EvidenceItem]:
    return [item for item in evidence.items if item.signal == signal]


def _assert_not_licensed(evidence: Evidence) -> None:
    assert evidence.family is None
    assert evidence.route is None
    assert evidence.licence_url is None
    assert evidence.spdx is None


@pytest.fixture(scope="module")
def rights_files() -> Rights:
    return load_rights(RIGHTS_DIR)


# --------------------------------------------------------------------------
# Constants.


def test_constants_match_the_contract() -> None:
    assert DETECTOR_VERSION == "pastsearch-licence-detect/1"
    assert FAMILIES == ("by", "by-sa", "cc0", "pdm")
    assert TIERS == ("A", "B", "C")
    assert REGIONS == ("head", "main", "footer", "sidebar", "header")
    assert ROUTES == ("detector", "domain_review", "statute")
    assert VOICE_STATES == ("ok", "failed", "undetermined", "not_checked")
    assert UNKNOWN_REGION == "unknown"
    assert MACHINE_SIGNALS == ("rel_license", "jsonld_license", "http_link_license")
    assert GRANT_PHRASES == (
        "licensed under",
        "licenced under",
        "released under",
        "available under",
        "published under",
        "dedicated to the public domain",
    )
    assert REASONS == (
        "restricted",
        "conflict",
        "image_only",
        "about_scoped",
        "licence_unlisted",
        "voice_failed",
        "voice_undetermined",
        "no_machine_signal",
        "no_words_in_main",
        "words_differ",
        "no_own_signal",
        "third_party_notice",
        "unparseable",
    )
    assert set(LICENCE_NAMES) == set(FAMILIES)
    assert "creative commons attribution-sharealike" in LICENCE_NAMES["by-sa"]
    assert LICENCE_NAMES["pdm"] == ("public domain mark",)
    assert set(RESTRICTION_PHRASES) == {"arr", "nc", "nd"}
    for languages in RESTRICTION_PHRASES.values():
        assert set(languages) == LANGUAGES
    assert set(SYNDICATION_MARKERS) == LANGUAGES
    assert "originally published at" in SYNDICATION_MARKERS["en"]


def test_every_contract_name_is_public() -> None:
    names = {
        "DETECTOR_VERSION",
        "FAMILIES",
        "TIERS",
        "REGIONS",
        "ROUTES",
        "VOICE_STATES",
        "UNKNOWN_REGION",
        "MACHINE_SIGNALS",
        "GRANT_PHRASES",
        "LICENCE_NAMES",
        "REASONS",
        "RESTRICTION_PHRASES",
        "SYNDICATION_MARKERS",
        "EvidenceItem",
        "Evidence",
        "DomainReview",
        "FederalHost",
        "Rights",
        "load_rights",
        "normalise_licence_url",
        "is_restricted_licence_url",
        "spdx_id",
        "default_regions",
        "detect",
    }
    assert names <= set(detect_module.__all__)
    for name in detect_module.__all__:
        assert hasattr(detect_module, name)


# --------------------------------------------------------------------------
# Tier A through the detector route.


def test_head_link_plus_words_in_main_is_tier_a() -> None:
    evidence = _run("tier_a")
    assert evidence.tier == "A"
    assert evidence.route == "detector"
    assert evidence.reasons == ()
    assert evidence.family == "by"
    assert evidence.licence_url == CC_BY_4
    assert evidence.spdx == "CC-BY-4.0"
    assert evidence.voice == "ok"
    assert evidence.conflicts == ()
    assert evidence.detector_version == DETECTOR_VERSION
    assert EvidenceItem("rel_license", CC_BY_4, "head", "page") in evidence.items
    assert EvidenceItem("licence_words", "by 4.0", "main", "page") in evidence.items


def test_json_ld_on_the_pages_own_article_is_a_machine_half() -> None:
    evidence = _run("jsonld_own")
    assert evidence.tier == "A"
    assert evidence.route == "detector"
    assert evidence.creator == "Example Garden Club"
    jsonld = _items(evidence, "jsonld_license")
    assert EvidenceItem("jsonld_license", CC_BY_4, "head", "page") in jsonld
    # The node under "image" is the photograph's licence, not the page's.
    assert EvidenceItem("jsonld_license", CC_BY_4, "head", "image") in jsonld


def test_a_link_header_is_a_machine_half() -> None:
    evidence = _run("link_header", headers=[LINK_HEADER])
    assert evidence.tier == "A"
    assert evidence.route == "detector"
    assert EvidenceItem("http_link_license", CC_BY_4, "http_header", "page") in evidence.items
    without = _run("link_header")
    assert without.tier == "B"
    assert "no_machine_signal" in without.reasons


def test_a_link_header_anchored_to_another_resource_is_not_a_machine_half() -> None:
    header = ("Link", f'<{CC_BY_4}>; rel="license"; anchor="https://www.example.com/images/a.jpg"')
    evidence = _run("link_header", headers={header[0]: header[1]})
    assert evidence.tier == "B"
    assert "no_machine_signal" in evidence.reasons
    assert _items(evidence, "http_link_license")[0].scope == "other"


def test_headers_may_be_a_mapping_in_any_case() -> None:
    evidence = _run("link_header", headers={"LINK": LINK_HEADER[1]})
    assert evidence.tier == "A"


# --------------------------------------------------------------------------
# One weak signal never gives tier A.


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("snippet_only", "no_machine_signal"),
        ("head_link_only", "no_words_in_main"),
        ("table_cell_words", "no_words_in_main"),
        ("footer_in_content", "no_words_in_main"),
        ("words_in_footer", "no_words_in_main"),
        ("badge_rel_no_words", "no_words_in_main"),
        ("footer_badge", "no_machine_signal"),
        ("dcrights_words", "no_machine_signal"),
        ("microdata_words", "no_machine_signal"),
        ("jsonld_other_page", "no_machine_signal"),
        ("more_permissions", "no_machine_signal"),
        ("about_image_badge", "no_machine_signal"),
        ("version_differs", "words_differ"),
        ("pdm_alone", "licence_unlisted"),
        ("unlisted", "licence_unlisted"),
        ("jsonld_broken", "unparseable"),
    ],
)
def test_one_weak_signal_reaches_tier_b_at_most(name: str, reason: str) -> None:
    evidence = _run(name)
    assert evidence.tier == "B"
    assert reason in evidence.reasons
    assert evidence.voice == "ok"
    _assert_not_licensed(evidence)


def test_the_pasted_snippet_alone_supplies_no_machine_half() -> None:
    evidence = _run("snippet_only")
    assert EvidenceItem("rel_license", CC_BY_4, "main", "page") in evidence.items
    assert EvidenceItem("licence_words", "by 4.0", "main", "page") in evidence.items
    assert evidence.reasons == ("no_machine_signal",)


def test_footer_badge_alone_is_tier_b() -> None:
    evidence = _run("footer_badge")
    assert _items(evidence, "rel_license") == [
        EvidenceItem("rel_license", CC_BY_4, "footer", "page")
    ]
    assert evidence.reasons == ("no_machine_signal", "no_words_in_main")


def test_a_badge_image_is_not_licence_words() -> None:
    evidence = _run("badge_rel_no_words")
    # The alt text names the licence, but alt text is not page text.
    assert _items(evidence, "licence_words") == []
    assert EvidenceItem("rel_license", CC_BY_4, "head", "page") in evidence.items
    assert evidence.reasons == ("no_words_in_main",)


def test_words_in_an_unmarked_table_cell_are_unknown_region() -> None:
    evidence = _run("table_cell_words")
    assert _items(evidence, "licence_words") == [
        EvidenceItem("licence_words", "by 4.0", UNKNOWN_REGION, "page")
    ]


def test_a_footer_inside_the_content_wrapper_is_still_footer() -> None:
    evidence = _run("footer_in_content")
    assert _items(evidence, "licence_words") == [
        EvidenceItem("licence_words", "by 4.0", "footer", "page")
    ]


def test_words_only_in_a_footer_region_give_tier_b() -> None:
    evidence = _run("words_in_footer")
    assert [item.location for item in _items(evidence, "licence_words")] == ["footer"]


def test_dublin_core_and_microdata_are_evidence_only() -> None:
    dc = _run("dcrights_words")
    assert EvidenceItem("dc_rights", CC_BY_4, "head", "page") in dc.items
    microdata = _run("microdata_words")
    assert EvidenceItem("microdata_license", CC_BY_4, "main", "page") in microdata.items


def test_json_ld_naming_another_page_is_not_the_pages_own() -> None:
    evidence = _run("jsonld_other_page")
    assert [item.scope for item in _items(evidence, "jsonld_license")] == ["other"]


def test_more_permissions_is_evidence_only() -> None:
    evidence = _run("more_permissions")
    more = _items(evidence, "ccrel_more_permissions")
    assert more == [
        EvidenceItem(
            "ccrel_more_permissions", "https://www.example.com/permissions.html", "main", "page"
        )
    ]


def test_an_about_scoped_image_badge_is_not_a_page_licence() -> None:
    evidence = _run("about_image_badge")
    assert _items(evidence, "rel_license") == [
        EvidenceItem("rel_license", CC_BY_4, "head", "image")
    ]
    assert evidence.tier != "A"


def test_the_public_domain_mark_alone_is_not_approved() -> None:
    evidence = _run("pdm_alone")
    assert EvidenceItem(
        "rel_license", "https://creativecommons.org/publicdomain/mark/1.0/", "head", "page"
    ) in (evidence.items)
    assert EvidenceItem("licence_words", "pdm 1.0", "main", "page") in evidence.items
    assert evidence.reasons == ("licence_unlisted",)


def test_an_unlisted_licence_url_is_recorded_as_written_and_blocks_tier_a() -> None:
    evidence = _run("unlisted")
    values = [item.value for item in _items(evidence, "rel_license")]
    assert values == [CC_BY_4, "https://www.example.org/licences/house-licence.html"]
    assert evidence.reasons == ("licence_unlisted",)


def test_words_naming_another_version_differ() -> None:
    evidence = _run("version_differs")
    assert EvidenceItem("licence_words", "by 3.0", "main", "page") in evidence.items
    assert evidence.reasons == ("words_differ",)


def test_unparseable_json_ld_adds_a_reason_and_no_item() -> None:
    evidence = _run("jsonld_broken")
    assert _items(evidence, "jsonld_license") == []
    assert evidence.reasons == ("unparseable",)


def test_a_grant_phrase_without_a_licence_name_gives_no_words() -> None:
    page = _variant(
        "tier_a",
        "licensed under the Creative Commons Attribution 4.0 International License",
        "released under the terms of our club",
    )
    evidence = detect(page, page_url=PAGE, capture_ts=TS)
    assert _items(evidence, "licence_words") == []
    assert evidence.reasons == ("no_words_in_main",)


def test_a_licence_link_in_the_statement_names_the_licence() -> None:
    page = _variant(
        "tier_a",
        "the Creative Commons Attribution 4.0 International License",
        f'<a href="{CC_BY_4}">these terms</a>',
    )
    evidence = detect(page, page_url=PAGE, capture_ts=TS)
    assert evidence.tier == "A"
    assert EvidenceItem("licence_words", "by 4.0", "main", "page") in evidence.items


# --------------------------------------------------------------------------
# Tier C comes first and is final.


@pytest.mark.parametrize(
    ("name", "page_url", "reason"),
    [
        ("cc_arr", PAGE, "restricted"),
        ("nc_footer", PAGE, "restricted"),
        ("nc_french", PAGE, "restricted"),
        ("nd_link", PAGE, "restricted"),
        ("review_nc", REVIEWED, "restricted"),
        ("federal_nd", FEDERAL, "restricted"),
        ("image_only", PAGE, "image_only"),
        ("about_other", PAGE, "about_scoped"),
        ("head_by_words_bysa", PAGE, "conflict"),
        ("review_other_licence", REVIEWED, "conflict"),
    ],
)
def test_tier_c_cases(name: str, page_url: str, reason: str, rights_files: Rights) -> None:
    evidence = _run(name, page_url=page_url, rights=rights_files)
    assert evidence.tier == "C"
    assert evidence.reasons[0] == reason
    assert evidence.voice == "not_checked"
    _assert_not_licensed(evidence)


def test_all_rights_reserved_beside_a_cc_licence_is_tier_c() -> None:
    evidence = _run("cc_arr")
    assert _items(evidence, "restriction_words") == [
        EvidenceItem("restriction_words", "arr", UNKNOWN_REGION, "page")
    ]


def test_non_commercial_in_an_unmarked_footer_cell_lowers_a_tier_a_page() -> None:
    evidence = _run("nc_footer")
    assert EvidenceItem("restriction_words", "nc", UNKNOWN_REGION, "page") in evidence.items
    assert evidence.reasons == ("restricted",)


def test_a_non_english_nc_phrase_is_tier_c() -> None:
    evidence = _run("nc_french")
    assert EvidenceItem("restriction_words", "nc", "main", "page") in evidence.items


def test_a_link_to_a_no_derivatives_licence_in_a_sidebar_is_tier_c() -> None:
    evidence = _run("nd_link")
    assert _items(evidence, "licence_url_restricted") == [
        EvidenceItem(
            "licence_url_restricted",
            "https://creativecommons.org/licenses/by-nd/4.0/",
            "sidebar",
            "page",
        )
    ]


def test_a_licence_only_on_images_is_tier_c() -> None:
    evidence = _run("image_only")
    assert {item.scope for item in evidence.items if item.signal in MACHINE_SIGNALS} == {"image"}


def test_conflicting_families_are_listed() -> None:
    evidence = _run("head_by_words_bysa")
    # "Attribution-ShareAlike" is never read as plain "Attribution".
    assert _items(evidence, "licence_words") == [
        EvidenceItem("licence_words", "by-sa 4.0", "main", "page")
    ]
    assert evidence.conflicts == ("by", "by-sa")


@pytest.mark.parametrize(
    ("name", "page_url", "clean_name"),
    [
        ("nc_footer", PAGE, "tier_a"),
        ("review_nc", REVIEWED, "review_ok"),
        ("federal_nd", FEDERAL, "federal_ok"),
    ],
)
def test_tier_c_wins_over_every_route(
    name: str, page_url: str, clean_name: str, rights_files: Rights
) -> None:
    clean = _run(clean_name, page_url=page_url, rights=rights_files)
    assert clean.tier == "A"
    restricted = _run(name, page_url=page_url, rights=rights_files)
    assert restricted.tier == "C"
    assert restricted.reasons == ("restricted",)


@pytest.mark.parametrize(
    "statement",
    [
        "licensed under CC BY-NC 4.0",
        "licensed under the Creative Commons Attribution-NonCommercial 4.0 License",
        "licensed under the Creative Commons Attribution-NoDerivs 3.0 License",
        "licensed under CC BY 4.0 and CC BY-SA 4.0",
    ],
)
def test_restricted_or_double_licence_words_are_tier_c(statement: str) -> None:
    page = _variant(
        "tier_a",
        "licensed under the Creative Commons Attribution 4.0 International License",
        statement,
    )
    evidence = detect(page, page_url=PAGE, capture_ts=TS)
    assert evidence.tier == "C"
    assert evidence.reasons[0] in ("restricted", "conflict")


def test_a_restricted_badge_image_is_tier_c() -> None:
    page = _variant(
        "tier_a",
        '<div class="footer">',
        '<div class="footer"><img src="https://i.creativecommons.org/l/by-nc/4.0/88x31.png" '
        'alt="">',
    )
    evidence = detect(page, page_url=PAGE, capture_ts=TS)
    assert evidence.tier == "C"
    assert [item.location for item in _items(evidence, "licence_url_restricted")] == ["footer"]


def test_a_restricted_licence_in_a_header_is_tier_c() -> None:
    header = ("Link", '<https://creativecommons.org/licenses/by-nc/4.0/>; rel="license"')
    evidence = _run("tier_a", headers=[header])
    assert evidence.tier == "C"
    assert evidence.reasons == ("restricted",)


# --------------------------------------------------------------------------
# The voice rule.


@pytest.mark.parametrize(
    ("name", "page_url"),
    [
        ("aggregator", PLANET),
        ("canonical_elsewhere", PAGE),
        ("byline_mismatch", PAGE),
        ("syndicated", PAGE),
        ("comments", PAGE),
    ],
)
def test_voice_failures_exclude(name: str, page_url: str, rights_files: Rights) -> None:
    evidence = _run(name, page_url=page_url, rights=rights_files)
    assert evidence.tier is None
    assert evidence.voice == "failed"
    assert evidence.reasons == ("voice_failed",)
    _assert_not_licensed(evidence)


def test_the_aggregator_page_passes_on_its_own_host(rights_files: Rights) -> None:
    # Same page, same licence: only the platform host excluded it above.
    evidence = _run("aggregator", page_url=PAGE, rights=rights_files)
    assert evidence.tier == "A"


def test_a_subdomain_of_a_platform_host_is_a_platform_too(rights_files: Rights) -> None:
    evidence = _run(
        "aggregator", page_url="https://club.planet.example.com/roses.html", rights=rights_files
    )
    assert evidence.voice == "failed"


def test_a_byline_that_matches_the_attribution_keeps_tier_a() -> None:
    evidence = _run("byline_match")
    assert evidence.tier == "A"
    assert evidence.voice == "ok"
    # The creator keeps the page's own letter case.
    assert evidence.creator == "Example Garden Club"
    assert EvidenceItem("ccrel_attribution", "Example Garden Club", "main", "page") in (
        evidence.items
    )


def test_a_byline_paragraph_that_differs_fails_the_voice() -> None:
    page = _variant(
        "byline_match",
        '<p class="byline">By Example Garden Club</p>',
        '<p class="byline">By Example Travel Desk</p>',
    )
    evidence = detect(page, page_url=PAGE, capture_ts=TS)
    assert evidence.voice == "failed"
    assert evidence.tier is None


def test_a_byline_with_nothing_to_compare_is_undetermined() -> None:
    evidence = _run("byline_undetermined")
    assert evidence.tier is None
    assert evidence.voice == "undetermined"
    assert evidence.reasons == ("voice_undetermined",)
    assert evidence.creator == "Example Garden Club"


def test_a_site_name_can_confirm_a_byline() -> None:
    page = _variant(
        "byline_undetermined",
        '<meta name="author" content="Example Garden Club">',
        '<meta name="author" content="Example Garden Club">'
        '<meta property="og:site_name" content="Example Garden Club">',
    )
    evidence = detect(page, page_url=PAGE, capture_ts=TS)
    assert evidence.tier == "A"


def test_the_attribution_name_leaves_out_script_text() -> None:
    page = _variant(
        "byline_match",
        '<span property="cc:attributionName">Example Garden Club</span>',
        '<span property="cc:attributionName">Example <script>var x = 1;</script>'
        "Garden   Club</span>",
    )
    evidence = detect(page, page_url=PAGE, capture_ts=TS)
    assert evidence.creator == "Example Garden Club"


def test_a_canonical_link_to_the_same_host_is_fine() -> None:
    page = _variant(
        "canonical_elsewhere",
        "https://www.example.org/original.html",
        "https://example.com/roses.html",
    )
    assert detect(page, page_url=PAGE, capture_ts=TS).tier == "A"


def test_the_word_via_without_a_link_elsewhere_is_no_syndication() -> None:
    page = _variant(
        "tier_a",
        "</main>",
        '<p>We came via the garden gate, <a href="/gate.html">see the map</a>.</p></main>',
    )
    evidence = detect(page, page_url=PAGE, capture_ts=TS)
    assert evidence.tier == "A"
    assert evidence.voice == "ok"


def test_a_syndication_marker_in_another_language_fails_the_voice() -> None:
    page = _variant(
        "syndicated",
        "Originally published at",
        "Publié à l’origine",
    )
    assert detect(page, page_url=PAGE, capture_ts=TS).voice == "failed"


# --------------------------------------------------------------------------
# The domain review route.


def test_a_reviewed_domain_with_its_own_signal_is_tier_a(rights_files: Rights) -> None:
    evidence = _run("review_ok", page_url=REVIEWED, rights=rights_files)
    assert evidence.tier == "A"
    assert evidence.route == "domain_review"
    assert evidence.family == "by-sa"
    assert evidence.licence_url == CC_BY_SA_4
    assert evidence.spdx == "CC-BY-SA-4.0"
    assert EvidenceItem("domain_review", CC_BY_SA_4, UNKNOWN_REGION, "page") in evidence.items


def test_a_reviewed_domain_page_with_no_own_signal_is_tier_b(rights_files: Rights) -> None:
    evidence = _run("review_no_own", page_url=REVIEWED, rights=rights_files)
    assert evidence.tier == "B"
    assert "no_own_signal" in evidence.reasons


def test_a_reviewed_domain_page_naming_another_licence_is_tier_c(rights_files: Rights) -> None:
    evidence = _run("review_other_licence", page_url=REVIEWED, rights=rights_files)
    assert evidence.tier == "C"
    assert evidence.reasons == ("conflict",)
    assert evidence.conflicts == ("by", "by-sa")


@pytest.mark.parametrize(
    ("page_url", "capture_ts"),
    [
        (REVIEWED, "20030101000000"),  # before valid_from
        (REVIEWED, "20130101000000"),  # after valid_to
        ("https://www.example.org/gardening/perennials.html", TS),  # not at a "/" boundary
        ("https://shop.example.org/garden/perennials.html", TS),  # another host
    ],
)
def test_a_review_covers_only_its_host_path_and_period(
    page_url: str, capture_ts: str, rights_files: Rights
) -> None:
    evidence = _run("review_ok", page_url=page_url, capture_ts=capture_ts, rights=rights_files)
    assert _items(evidence, "domain_review") == []
    assert evidence.tier == "B"


def test_a_review_period_is_inclusive_and_may_be_open(rights_files: Rights) -> None:
    last_day = _run(
        "review_ok", page_url=REVIEWED, capture_ts="20121231235959", rights=rights_files
    )
    assert last_day.tier == "A"
    open_review = Rights(
        domains=(
            DomainReview(
                host="www.example.org",
                path_prefix="/garden/",
                licence_url=CC_BY_SA_4,
                valid_from="2004-01-01",
                valid_to=None,
                reviewed_on="2026-12-01",
            ),
        )
    )
    later = _run("review_ok", page_url=REVIEWED, capture_ts="20200101000000", rights=open_review)
    assert later.route == "domain_review"


def test_a_review_without_the_rights_files_is_nothing() -> None:
    evidence = _run("review_ok", page_url=REVIEWED)
    assert evidence.tier == "B"


# --------------------------------------------------------------------------
# The statute route.


def test_a_reviewed_federal_host_is_tier_a_by_statute(rights_files: Rights) -> None:
    evidence = _run("federal_ok", page_url=FEDERAL, rights=rights_files)
    assert evidence.tier == "A"
    assert evidence.route == "statute"
    assert evidence.family == "pdm"
    assert evidence.licence_url is None
    assert evidence.spdx is None
    statute = _items(evidence, "federal_statute")
    assert len(statute) == 1
    assert "federal employee authorship" in statute[0].value


def test_a_reviewed_federal_host_with_a_third_party_notice_is_not_tier_a(
    rights_files: Rights,
) -> None:
    evidence = _run("federal_notice", page_url=FEDERAL, rights=rights_files)
    assert evidence.tier == "B"
    assert "third_party_notice" in evidence.reasons
    assert EvidenceItem("third_party_notice", "©", "main", "page") in evidence.items


def test_an_unreviewed_federal_host_is_tier_b(rights_files: Rights) -> None:
    evidence = _run(
        "federal_unreviewed",
        page_url="https://bureau.example.net/reports/2008/rivers.html",
        rights=rights_files,
    )
    assert evidence.tier == "B"
    assert _items(evidence, "federal_statute") == []


@pytest.mark.parametrize(
    "page_url",
    [
        "https://water.agency.example.net/reports/2008/rivers.html",  # no suffix rule
        "https://dnr.state.example.net/reports/2008/rivers.html",
        "https://agency.example.net/news/2008/rivers.html",  # outside the prefix
        "https://agency.example.net/reportsarchive/rivers.html",  # not at a "/" boundary
    ],
)
def test_a_state_host_or_another_path_gets_no_statute_signal(
    page_url: str, rights_files: Rights
) -> None:
    evidence = _run("state_host", page_url=page_url, rights=rights_files)
    assert _items(evidence, "federal_statute") == []
    assert evidence.tier == "B"


def test_notices_in_a_footer_or_a_licence_statement_do_not_block_the_statute(
    rights_files: Rights,
) -> None:
    page = _variant(
        "federal_ok",
        "</main>",
        "<p>This report is dedicated to the public domain; no copyright is claimed.</p>"
        "</main><footer><p>Copyright policy and privacy</p></footer>",
    )
    evidence = detect(page, page_url=FEDERAL, capture_ts=TS, rights=rights_files)
    assert evidence.tier == "A"
    assert evidence.route == "statute"
    assert _items(evidence, "third_party_notice") == []


# --------------------------------------------------------------------------
# Licence URLs.

_UNPORTED = [
    (code, version) for code in ("by", "by-sa") for version in ("1.0", "2.0", "2.5", "3.0", "4.0")
]


@pytest.mark.parametrize(("code", "version"), _UNPORTED)
def test_every_unported_cc_by_and_by_sa_url_is_listed(code: str, version: str) -> None:
    canonical = f"https://creativecommons.org/licenses/{code}/{version}/"
    variants = [
        canonical,
        canonical.rstrip("/"),
        canonical.replace("https://", "http://"),
        canonical.replace("https://", "https://www."),
        canonical.upper(),
        canonical + "legalcode",
        canonical + "legalcode.de",
        canonical + "deed.fr",
        canonical + "deed.zh-hans",
        canonical + "rdf",
        canonical + "?ref=chooser-v1",
    ]
    for variant in variants:
        assert normalise_licence_url(variant) == (code, canonical), variant


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://creativecommons.org/licenses/by/2.0/uk/",
            ("by", "https://creativecommons.org/licenses/by/2.0/uk/"),
        ),
        (
            "http://creativecommons.org/licenses/by-sa/3.0/de/deed.de",
            ("by-sa", "https://creativecommons.org/licenses/by-sa/3.0/de/"),
        ),
        (
            "https://creativecommons.org/licenses/by/2.5/scotland/",
            ("by", "https://creativecommons.org/licenses/by/2.5/scotland/"),
        ),
        (
            "https://creativecommons.org/licenses/by/3.0/us/legalcode",
            ("by", "https://creativecommons.org/licenses/by/3.0/us/"),
        ),
        (
            "https://creativecommons.org/licenses/by-sa/2.5/es-es/",
            ("by-sa", "https://creativecommons.org/licenses/by-sa/2.5/es-es/"),
        ),
        (
            "https://creativecommons.org/licenses/by/1.0/fi",
            ("by", "https://creativecommons.org/licenses/by/1.0/fi/"),
        ),
    ],
)
def test_ports_stay_in_their_family_with_the_ports_url(url: str, expected: tuple[str, str]) -> None:
    assert normalise_licence_url(url) == expected


@pytest.mark.parametrize(
    ("url", "family"),
    [
        ("https://creativecommons.org/publicdomain/zero/1.0/", "cc0"),
        ("http://www.creativecommons.org/publicdomain/zero/1.0/legalcode", "cc0"),
        ("https://creativecommons.org/publicdomain/zero/1.0/deed.en", "cc0"),
        ("https://creativecommons.org/publicdomain/mark/1.0/", "pdm"),
        ("http://creativecommons.org/publicdomain/mark/1.0", "pdm"),
    ],
)
def test_cc0_and_the_public_domain_mark_are_listed(url: str, family: str) -> None:
    kind = "zero" if family == "cc0" else "mark"
    assert normalise_licence_url(url) == (
        family,
        f"https://creativecommons.org/publicdomain/{kind}/1.0/",
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://creativecommons.org/licenses/by-nc/4.0/",
        "https://creativecommons.org/licenses/by-nd/4.0/",
        "https://creativecommons.org/licenses/by-nc-sa/3.0/",
        "https://creativecommons.org/licenses/by-nc-nd/2.5/",
        "https://creativecommons.org/licenses/nc/1.0/",
        "https://creativecommons.org/licenses/nd/1.0/",
        "https://creativecommons.org/licenses/sa/1.0/",
        "https://creativecommons.org/licenses/sampling/1.0/",
        "https://creativecommons.org/licenses/sampling+/1.0/",
        "https://creativecommons.org/licenses/devnations/2.0/",
        "https://creativecommons.org/licenses/GPL/2.0/",
        "https://creativecommons.org/licenses/LGPL/2.1/",
        "https://creativecommons.org/licenses/by/4.0/de/",  # no 4.0 ports
        "https://creativecommons.org/licenses/by/3.0/xyz/",
        "https://creativecommons.org/licenses/by/5.0/",
        "https://creativecommons.org/licenses/by/3.1/",
        "https://creativecommons.org/licenses/by/4.0/extra/part/",
        "https://creativecommons.org/licenses/by//4.0/",
        "https://creativecommons.org/publicdomain/zero/2.0/",
        "https://creativecommons.org/publicdomain/",
        "https://www.example.org/licenses/by/4.0/",
        "ftp://creativecommons.org/licenses/by/4.0/",
        "creativecommons.org/licenses/by/4.0/",
        "//creativecommons.org/licenses/by/4.0/",
        "https://www.gnu.org/licenses/fdl-1.3.html",
        "",
    ],
)
def test_unlisted_licence_urls_give_none(url: str) -> None:
    assert normalise_licence_url(url) is None


def test_normalise_licence_url_refuses_a_non_string() -> None:
    with pytest.raises(ValueError):
        normalise_licence_url(None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("url", "restricted"),
    [
        ("https://creativecommons.org/licenses/by-nc/4.0/", True),
        ("https://creativecommons.org/licenses/by-nd/4.0/", True),
        ("https://creativecommons.org/licenses/by-nc-sa/3.0/de/", True),
        ("https://creativecommons.org/licenses/by-nc-nd/2.0/", True),
        ("https://creativecommons.org/licenses/nc/1.0/", True),
        ("https://creativecommons.org/licenses/nd-nc/1.0/", True),
        ("https://creativecommons.org/licenses/nc-sampling+/1.0/", True),
        ("HTTP://WWW.CREATIVECOMMONS.ORG/LICENSES/BY-NC/3.0/", True),
        ("//creativecommons.org/licenses/by-nd/2.5/", True),
        ("https://i.creativecommons.org/l/by-nc/4.0/88x31.png", True),
        ("https://licensebuttons.net/l/by-nd/3.0/80x15.png", True),
        ("https://creativecommons.org/licenses/by/4.0/", False),
        ("https://creativecommons.org/licenses/by-sa/4.0/", False),
        ("https://creativecommons.org/licenses/sampling/1.0/", False),
        ("https://creativecommons.org/publicdomain/zero/1.0/", False),
        ("https://i.creativecommons.org/l/by-sa/4.0/88x31.png", False),
        ("https://www.example.org/licenses/by-nc/4.0/", False),
    ],
)
def test_is_restricted_licence_url(url: str, restricted: bool) -> None:
    assert is_restricted_licence_url(url) is restricted


def test_is_restricted_licence_url_refuses_a_non_string() -> None:
    with pytest.raises(ValueError):
        is_restricted_licence_url(b"https://creativecommons.org/licenses/by-nc/4.0/")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("family", "url", "expected"),
    [
        ("by", CC_BY_4, "CC-BY-4.0"),
        ("by", "https://creativecommons.org/licenses/by/2.5/legalcode", "CC-BY-2.5"),
        ("by-sa", "http://creativecommons.org/licenses/by-sa/3.0/", "CC-BY-SA-3.0"),
        ("by-sa", "https://creativecommons.org/licenses/by-sa/1.0/", "CC-BY-SA-1.0"),
        ("cc0", "https://creativecommons.org/publicdomain/zero/1.0/", "CC0-1.0"),
        ("by", "https://creativecommons.org/licenses/by/3.0/us/", None),
        ("by-sa", "https://creativecommons.org/licenses/by-sa/2.5/scotland/", None),
        ("pdm", "https://creativecommons.org/publicdomain/mark/1.0/", None),
    ],
)
def test_spdx_id(family: str, url: str, expected: str | None) -> None:
    assert spdx_id(family, url) == expected


@pytest.mark.parametrize(
    ("family", "url"),
    [
        ("by-sa", CC_BY_4),
        ("cc-by", CC_BY_4),
        ("by", "https://creativecommons.org/licenses/by-nc/4.0/"),
        ("by", None),
    ],
)
def test_spdx_id_refuses_a_mismatch(family: str, url: Any) -> None:
    with pytest.raises(ValueError):
        spdx_id(family, url)


# --------------------------------------------------------------------------
# Regions.

_REGIONS_PAGE = """<html class="content"><head><title>t</title></head>
<body class="main">
<div id="top-header"><p id="h">h</p></div>
<div id="content"><p id="m">m</p><div class="footer"><p id="mf">mf</p></div></div>
<div class="main-nav"><p id="n">n</p></div>
<div class="maintenance"><p id="u1">u1</p></div>
<div role="main"><p id="r">r</p></div>
<article><p id="a">a</p></article>
<aside><p id="s">s</p></aside>
<footer><p id="f">f</p></footer>
<div class="post-body"><p id="pb">pb</p></div>
<div id="copyright"><p id="c">c</p></div>
<div id="masthead"><p id="mh">mh</p></div>
<p id="u2">u2</p>
</body></html>"""


def test_default_regions_never_guess_main() -> None:
    root = lxml_html.document_fromstring(_REGIONS_PAGE)
    regions = default_regions(root)
    by_id = {element.get("id"): regions[element] for element in root.iter() if element.get("id")}
    assert by_id["h"] == "header"
    assert by_id["m"] == "main"
    assert by_id["mf"] == "footer"  # the nearest marked ancestor decides
    assert by_id["n"] == "sidebar"  # footer, sidebar, header, main: sidebar wins
    assert by_id["u1"] == UNKNOWN_REGION  # "maintenance" is not the token "main"
    assert by_id["r"] == "main"
    assert by_id["a"] == "main"
    assert by_id["s"] == "sidebar"
    assert by_id["f"] == "footer"
    assert by_id["pb"] == "main"
    assert by_id["c"] == "footer"
    assert by_id["mh"] == "header"
    assert by_id["u2"] == UNKNOWN_REGION
    assert regions[root] == UNKNOWN_REGION  # a class on <html> is ignored
    assert regions[root.find("body")] == UNKNOWN_REGION  # and one on <body>
    assert regions[root.find("head")] == "head"
    assert regions[root.find("head").find("title")] == "head"
    assert set(regions.values()) <= {*REGIONS, UNKNOWN_REGION}


def test_a_page_that_marks_nothing_is_all_unknown_below_the_head() -> None:
    root = lxml_html.document_fromstring(_fixture("table_cell_words"))
    regions = default_regions(root)
    body = root.find("body")
    assert {regions[element] for element in body.iter()} == {UNKNOWN_REGION}


def test_default_regions_refuses_a_non_element() -> None:
    with pytest.raises(ValueError):
        default_regions("<html></html>")


def test_a_caller_supplied_regions_callable_decides_the_regions() -> None:
    def cells_are_main(root: Any) -> dict[Any, str]:
        found = default_regions(root)
        for cell in root.iter("td"):
            if "licensed under" in cell.text_content():
                found[cell] = "main"
        return found

    evidence = _run("table_cell_words", regions=cells_are_main)
    assert evidence.tier == "A"
    assert evidence.route == "detector"


def test_an_element_the_regions_callable_leaves_out_is_unknown() -> None:
    evidence = _run("tier_a", regions=lambda root: {})
    assert evidence.tier == "B"
    assert {item.location for item in evidence.items} == {UNKNOWN_REGION}


@pytest.mark.parametrize(
    "regions",
    [
        lambda root: {root: "body"},
        lambda root: [(root, "main")],
        "default",
    ],
)
def test_a_bad_regions_argument_is_refused(regions: Any) -> None:
    with pytest.raises(ValueError):
        _run("tier_a", regions=regions)


# --------------------------------------------------------------------------
# Inputs.


def test_bytes_are_decoded_with_the_header_charset() -> None:
    page = (
        "<html><head><title>Notes</title>"
        f'<link rel="license" href="{CC_BY_4}"></head><body><main>'
        "<p>This article is licensed under the Creative Commons Attribution 4.0 License.</p>"
        "<p>Tous droits réservés.</p></main></body></html>"
    ).encode("iso-8859-1")
    headers = [("Content-Type", "text/html; charset=iso-8859-1")]
    evidence = detect(page, page_url=PAGE, capture_ts=TS, headers=headers)
    assert evidence.tier == "C"
    assert EvidenceItem("restriction_words", "arr", "main", "page") in evidence.items


def test_str_and_bytes_give_the_same_evidence() -> None:
    raw = _fixture("tier_a")
    as_text = detect(raw.decode("utf-8"), page_url=PAGE, capture_ts=TS)
    as_bytes = detect(raw, page_url=PAGE, capture_ts=TS)
    assert as_text == as_bytes


def test_a_replay_link_is_unwrapped_to_the_page_url() -> None:
    # Only the string is built here; nothing is requested.
    replay = f"https://web.archive.org/web/{TS}/{PAGE}"
    evidence = _run("jsonld_own", page_url=replay)
    assert evidence.tier == "A"
    assert _items(evidence, "jsonld_license")[0].scope == "page"


def test_an_iso_capture_time_is_exact(rights_files: Rights) -> None:
    evidence = _run(
        "review_ok", page_url=REVIEWED, capture_ts="2008-03-15T12:00:00Z", rights=rights_files
    )
    assert evidence.route == "domain_review"


@pytest.mark.parametrize(
    "capture_ts", ["2008", "20080315", "2008-03-15", 20080315120000, None, "noTadate", ""]
)
def test_a_capture_time_that_is_not_exact_is_refused(capture_ts: Any) -> None:
    with pytest.raises(ValueError):
        _run("tier_a", capture_ts=capture_ts)


@pytest.mark.parametrize(
    "page_url",
    ["ftp://www.example.com/a.html", "www.example.com/a.html", "", "https:///a.html", 42, None],
)
def test_a_page_url_that_is_not_http_is_refused(page_url: Any) -> None:
    with pytest.raises(ValueError):
        _run("tier_a", page_url=page_url)


@pytest.mark.parametrize(
    "headers",
    ["Link: <x>", [("Link",)], [("Link", 3)], 5, [(None, "x")]],
)
def test_bad_headers_are_refused(headers: Any) -> None:
    with pytest.raises(ValueError):
        _run("tier_a", headers=headers)


@pytest.mark.parametrize("html", [None, 5, ["<html></html>"]])
def test_html_that_is_not_text_is_refused(html: Any) -> None:
    with pytest.raises(ValueError):
        detect(html, page_url=PAGE, capture_ts=TS)


def test_rights_must_be_a_rights_value() -> None:
    with pytest.raises(ValueError):
        detect(_fixture("tier_a"), page_url=PAGE, capture_ts=TS, rights={})  # type: ignore[arg-type]


def test_an_empty_or_odd_page_is_tier_b_without_error() -> None:
    for html in ("", b"", "   ", "<?xml version='1.0'?><html></html>", "plain words"):
        evidence = detect(html, page_url=PAGE, capture_ts=TS)
        assert evidence.tier == "B"
        assert evidence.reasons == ("no_machine_signal", "no_words_in_main")


def test_detect_is_deterministic(rights_files: Rights) -> None:
    first = _run("cc_arr", rights=rights_files)
    second = _run("cc_arr", rights=rights_files)
    assert first == second


def test_every_fixture_gives_a_consistent_evidence_value(rights_files: Rights) -> None:
    for path in sorted(FIXTURES.glob("openexport_detect_*.html")):
        evidence = detect(path.read_bytes(), page_url=PAGE, capture_ts=TS, rights=rights_files)
        assert all(reason in REASONS for reason in evidence.reasons), path.name
        assert (evidence.tier == "A") == (evidence.reasons == ()), path.name
        assert evidence.detector_version == DETECTOR_VERSION
        assert all(isinstance(item, EvidenceItem) for item in evidence.items)
        if evidence.tier == "C":
            assert evidence.voice == "not_checked"


# --------------------------------------------------------------------------
# Value types.


def test_evidence_values_refuse_bad_values() -> None:
    with pytest.raises(ValueError):
        EvidenceItem("licence_text", "x", "main", "page")
    with pytest.raises(ValueError):
        EvidenceItem("rel_license", "x", "body", "page")
    with pytest.raises(ValueError):
        EvidenceItem("rel_license", "x", "main", "site")
    with pytest.raises(ValueError):
        EvidenceItem("rel_license", None, "main", "page")  # type: ignore[arg-type]
    base: dict[str, Any] = {
        "items": (),
        "tier": "B",
        "family": None,
        "spdx": None,
        "licence_url": None,
        "route": None,
        "conflicts": (),
        "voice": "ok",
        "creator": None,
        "reasons": ("no_machine_signal",),
        "detector_version": DETECTOR_VERSION,
    }
    Evidence(**base)
    for change in (
        {"tier": "D"},
        {"family": "by-nc"},
        {"route": "trust"},
        {"voice": "maybe"},
        {"reasons": ("unknown_reason",)},
        {"tier": "A", "family": "by", "route": "detector"},  # tier A with reasons
        {"tier": "A", "reasons": ()},  # tier A without family or route
        {"items": ("rel_license",)},
    ):
        with pytest.raises(ValueError):
            Evidence(**{**base, **change})


def test_rights_values_refuse_bad_values() -> None:
    by_nc = "https://creativecommons.org/licenses/by-nc/4.0/"
    with pytest.raises(ValueError):
        DomainReview("www.example.org", "/", by_nc, "2004-01-01", None, "2026-12-01")
    with pytest.raises(ValueError):
        DomainReview("www.example.org", "/", CC_BY_4, "2012-01-01", "2004-01-01", "2026-12-01")
    with pytest.raises(ValueError):
        DomainReview("www.example.org", "garden", CC_BY_4, "2004-01-01", None, "2026-12-01")
    with pytest.raises(ValueError):
        DomainReview("not a host", "/", CC_BY_4, "2004-01-01", None, "2026-12-01")
    with pytest.raises(ValueError):
        DomainReview("www.example.org", "/", CC_BY_4, "2004-02-30", None, "2026-12-01")
    with pytest.raises(ValueError):
        FederalHost("agency.example.net", "/", ())
    with pytest.raises(ValueError):
        FederalHost("agency.example.net", "/", "one criterion")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Rights(platform_hosts="planet.example.com")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Rights(domains=("www.example.org",))  # type: ignore[arg-type]
    review = DomainReview(
        "WWW.Example.org.", "/", CC_BY_4 + "legalcode", "2004-01-01", None, "2026-12-01"
    )
    assert review.host == "www.example.org"
    assert review.licence_url == CC_BY_4


# --------------------------------------------------------------------------
# Rights files.


def test_load_rights_reads_the_three_files(rights_files: Rights) -> None:
    assert rights_files.domains == (
        DomainReview(
            host="www.example.org",
            path_prefix="/garden",
            licence_url=CC_BY_SA_4,
            valid_from="2004-01-01",
            valid_to="2012-12-31",
            reviewed_on="2026-12-01",
        ),
    )
    (federal,) = rights_files.federal_hosts
    assert federal.host == "agency.example.net"
    assert federal.path_prefix == "/reports"
    assert len(federal.criteria) == 5
    assert rights_files.platform_hosts == frozenset({"planet.example.com"})


def test_every_rights_file_is_optional(tmp_path: Path) -> None:
    assert load_rights(tmp_path) == Rights()


def test_a_domain_entry_without_a_path_prefix_covers_the_whole_host(tmp_path: Path) -> None:
    (tmp_path / "reviewed_domains.yaml").write_text(
        "schema_version: 1\ndomains:\n  - host: www.example.org\n"
        f"    licence_url: {CC_BY_SA_4}\n    valid_from: 2004-01-01\n"
        "    valid_to: null\n    reviewed_on: 2026-12-01\n",
        encoding="utf-8",
    )
    (review,) = load_rights(tmp_path).domains
    assert review.path_prefix == "/"
    assert review.valid_to is None


_DOMAIN_ENTRY = (
    "  - host: www.example.org\n    path_prefix: /garden\n"
    f"    licence_url: {CC_BY_SA_4}\n    valid_from: 2004-01-01\n"
    "    valid_to: null\n    reviewed_on: 2026-12-01\n"
)


@pytest.mark.parametrize(
    ("file_name", "content"),
    [
        (
            "reviewed_domains.yaml",
            "schema_version: 1\ndomains:\n" + _DOMAIN_ENTRY + "    note: x\n",
        ),
        ("reviewed_domains.yaml", "schema_version: 2\ndomains:\n" + _DOMAIN_ENTRY),
        ("reviewed_domains.yaml", "schema_version: 1\ndomains: []\nextra: 1\n"),
        ("reviewed_domains.yaml", "schema_version: 1\ndomains: {}\n"),
        (
            "reviewed_domains.yaml",
            "schema_version: 1\ndomains:\n"
            + _DOMAIN_ENTRY.replace(CC_BY_SA_4, "https://creativecommons.org/licenses/by-nc/4.0/"),
        ),
        (
            "reviewed_domains.yaml",
            "schema_version: 1\ndomains:\n"
            + _DOMAIN_ENTRY.replace(CC_BY_SA_4, "https://www.example.org/house-licence"),
        ),
        (
            "reviewed_domains.yaml",
            "schema_version: 1\ndomains:\n"
            + _DOMAIN_ENTRY.replace("    reviewed_on: 2026-12-01\n", ""),
        ),
        ("reviewed_domains.yaml", "schema_version: 1\ndomains: [\n"),
        ("federal_hosts.yaml", "schema_version: 1\nhosts:\n  - host: agency.example.net\n"),
        (
            "federal_hosts.yaml",
            "schema_version: 1\nhosts:\n  - host: agency.example.net\n"
            "    path_prefix: /reports\n    criteria: []\n",
        ),
        (
            "federal_hosts.yaml",
            "schema_version: 1\nhosts:\n  - host: agency.example.net\n"
            "    path_prefix: /reports\n    criteria: reviewed\n",
        ),
        (
            "federal_hosts.yaml",
            "schema_version: 1\nhosts:\n  - host: agency.example.net\n"
            "    path_prefix: /reports\n    criteria: [a]\n    pattern: '*.gov'\n",
        ),
        ("platform_hosts.yaml", "schema_version: 1\nhosts:\n  - not a host\n"),
        ("platform_hosts.yaml", "schema_version: 1\nhosts:\n  - {host: planet.example.com}\n"),
    ],
)
def test_load_rights_refuses_bad_files(tmp_path: Path, file_name: str, content: str) -> None:
    (tmp_path / file_name).write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        load_rights(tmp_path)


def test_load_rights_refuses_a_remote_path() -> None:
    with pytest.raises(ValueError, match="remote inputs are refused"):
        load_rights("https://www.example.com/rights")


def test_load_rights_needs_an_existing_folder(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_rights(tmp_path / "missing")


# --------------------------------------------------------------------------
# No network.


class _NoSocket:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise OSError("sockets are refused in this test")


def test_no_socket_is_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", _NoSocket)
    with pytest.raises(OSError):
        socket.socket()
    rights = load_rights(RIGHTS_DIR)
    assert _run("tier_a", rights=rights).tier == "A"
    assert _run("review_ok", page_url=REVIEWED, rights=rights).route == "domain_review"
    assert _run("federal_ok", page_url=FEDERAL, rights=rights).route == "statute"
