"""Tests for pastsearch.voice: voice keys, voice kinds, and what a withdrawn voice may show."""

from __future__ import annotations

import pytest

from pastsearch import voice
from pastsearch.config import MODES
from pastsearch.voice import (
    PLATFORM_RULES,
    VISIBILITIES,
    VOICE_KEY_VERSION,
    VOICE_KINDS,
    WITHDRAWN_REASON,
    visibility,
    voice_key,
    voice_kind,
)

# (platform rule exercised, url, expected voice key). Every rule in PLATFORM_RULES
# appears at least once; "tilde" and "host" are the two rules outside the table.
CASES: list[tuple[str, str, str]] = [
    # GeoCities: /Neighbourhood[/Suburb]/NNNN, or a vanity /name
    ("geocities", "http://www.geocities.com/SiliconValley/Lakes/1234/index.html",
     "geocities.com/siliconvalley/lakes/1234"),
    ("geocities", "http://geocities.com/Athens/1234", "geocities.com/athens/1234"),
    ("geocities", "http://www.geocities.com/Athens/1234/pics/a.gif", "geocities.com/athens/1234"),
    ("geocities", "http://www.geocities.com/exampleuser/page.html", "geocities.com/exampleuser"),
    ("geocities", "http://www.geocities.com/Athens/", "geocities.com"),
    ("geocities", "http://www.geocities.com/Athens/Acropolis/", "geocities.com"),
    ("geocities", "http://www.geocities.com/index.html", "geocities.com"),
    ("geocities", "http://uk.geocities.com/exampleuser/", "uk.geocities.com/exampleuser"),
    # a mirror keys as the page it copies (Fable review truth-04)
    ("geocities", "http://www.oocities.org/athens/1234/", "geocities.com/athens/1234"),
    ("geocities", "http://www.geocities.co.jp/Playtown/1234/", "geocities.co.jp/playtown/1234"),
    ("fortunecity", "http://www.fortunecity.com/lavender/rampart/123/",
     "fortunecity.com/lavender/rampart/123"),
    # LiveJournal and its code's other homes: every spelling of a journal is one voice
    ("livejournal", "http://www.livejournal.com/users/examplejournal/123.html",
     "examplejournal.livejournal.com"),
    ("livejournal", "http://examplejournal.livejournal.com/123.html",
     "examplejournal.livejournal.com"),
    ("livejournal", "http://users.livejournal.com/examplejournal/",
     "examplejournal.livejournal.com"),
    ("livejournal", "http://www.livejournal.com/~examplejournal", "examplejournal.livejournal.com"),
    ("livejournal", "http://www.livejournal.com/users/example_journal/",
     "example-journal.livejournal.com"),
    ("livejournal", "http://example-journal.livejournal.com/", "example-journal.livejournal.com"),
    ("livejournal", "http://users.livejournal.com/_examplejournal_/",
     "-examplejournal-.livejournal.com"),
    ("livejournal", "http://community.livejournal.com/examplegroup/42.html",
     "examplegroup.livejournal.com"),
    ("livejournal", "http://www.livejournal.com/community/examplegroup/",
     "examplegroup.livejournal.com"),
    ("livejournal", "http://www.livejournal.com/support/faq.bml", "livejournal.com"),
    ("livejournal", "http://stat.livejournal.com/img/userinfo.gif", "stat.livejournal.com"),
    ("livejournal", "http://www.livejournal.com/users/", "livejournal.com"),
    ("livejournal", "http://examplejournal.dreamwidth.org/", "examplejournal.dreamwidth.org"),
    ("livejournal", "http://www.dreamwidth.org/users/examplejournal",
     "examplejournal.dreamwidth.org"),
    # Blogger: the country spellings of a blog are one voice
    ("blogspot", "http://exampleblog.blogspot.com/2009/05/post.html", "exampleblog.blogspot.com"),
    ("blogspot", "https://exampleblog.blogspot.co.uk/", "exampleblog.blogspot.com"),
    ("blogspot", "https://exampleblog.blogspot.de/p/about.html", "exampleblog.blogspot.com"),
    ("blogspot", "https://exampleblog.blogspot.com.au/", "exampleblog.blogspot.com"),
    ("blogspot", "http://www.blogspot.com/", "blogspot.com"),
    # Angelfire: /category/name
    ("angelfire", "http://www.angelfire.com/ca/examplepage/index.html",
     "angelfire.com/ca/examplepage"),
    ("angelfire", "http://www.angelfire.com/ca2/examplepage", "angelfire.com/ca2/examplepage"),
    ("angelfire", "http://www.angelfire.com/ca/", "angelfire.com"),
    ("angelfire", "http://www.angelfire.com/index.html", "angelfire.com"),
    # Member homepages (Tripod and the members.* style): ~name and name are one member
    ("member-homepages", "http://members.tripod.com/~examplepage/",
     "members.tripod.com/examplepage"),
    ("member-homepages", "http://members.tripod.com/examplepage/index.html",
     "members.tripod.com/examplepage"),
    ("member-homepages", "http://members.example.net/exampleuser/", "members.example.net/exampleuser"),
    ("member-homepages", "http://hometown.example.com/exampleuser/page.html",
     "hometown.example.com/exampleuser"),
    ("member-homepages", "http://homepages.example.org/~exampleuser", "homepages.example.org/exampleuser"),
    ("member-homepages", "http://members.example.net/index.html", "members.example.net"),
    ("member-homepages", "http://members.example.net/", "members.example.net"),
    # Google Sites
    ("google-sites", "https://sites.google.com/site/examplesite/home",
     "sites.google.com/site/examplesite"),
    ("google-sites", "https://sites.google.com/view/examplesite", "sites.google.com/view/examplesite"),
    ("google-sites", "https://sites.google.com/a/example.org/examplesite/",
     "sites.google.com/a/example.org/examplesite"),
    ("google-sites", "https://sites.google.com/", "sites.google.com"),
    # One homepage or blog per subdomain: the host is the voice
    ("subdomain-homepages", "http://examplepage.tripod.com/", "examplepage.tripod.com"),
    ("subdomain-homepages", "http://examplepage.angelfire.com/x.html", "examplepage.angelfire.com"),
    ("subdomain-homepages", "https://exampleblog.wordpress.com/2010/01/", "exampleblog.wordpress.com"),
    # ~user on any host
    ("tilde", "http://cs.example.org/~exampleuser/papers.html", "cs.example.org/~exampleuser"),
    ("tilde", "http://cs.example.org/%7Eexampleuser/", "cs.example.org/~exampleuser"),
    ("tilde", "http://CS.Example.ORG/~ExampleUser", "cs.example.org/~exampleuser"),
    ("tilde", "http://cs.example.org/~", "cs.example.org"),
    # everything else: one host, one voice
    ("host", "http://www.example.com/about/team.html", "example.com"),
    ("host", "https://example.com:8443/x?y=1#z", "example.com"),
    ("host", "example.com", "example.com"),
    ("host", "http://WWW2.Example.ORG/", "example.org"),
    ("host", "http://example.com/users/exampleuser/", "example.com"),
]  # fmt: skip


@pytest.mark.parametrize(("rule", "url", "key"), CASES, ids=[case[1] for case in CASES])
def test_voice_key(rule: str, url: str, key: str) -> None:
    assert voice_key(url) == key


def test_every_platform_rule_has_a_case() -> None:
    covered = {rule for rule, _, _ in CASES}
    assert {rule.platform for rule in PLATFORM_RULES} <= covered
    assert {"tilde", "host"} <= covered


def test_the_platform_table_is_one_table_of_plain_rules() -> None:
    names = [rule.platform for rule in PLATFORM_RULES]
    assert len(names) == len(set(names))
    for rule in PLATFORM_RULES:
        assert rule.kind in VOICE_KINDS
        assert rule.member in voice.MEMBER_FORMS


def test_the_two_livejournal_forms_agree() -> None:
    assert voice_key("http://www.livejournal.com/users/examplejournal/") == voice_key(
        "http://examplejournal.livejournal.com/"
    )
    assert voice_key("http://www.livejournal.com/users/example_journal/2004/") == voice_key(
        "https://example-journal.livejournal.com/2004/"
    )


@pytest.mark.parametrize(
    "spelling",
    [
        "http://exampleblog.blogspot.com/",
        "https://www.exampleblog.blogspot.com/2009/",
        "HTTPS://EXAMPLEBLOG.BLOGSPOT.FR/",
        "exampleblog.blogspot.com.br",
    ],
)
def test_spellings_of_one_blog_are_one_voice(spelling: str) -> None:
    assert voice_key(spelling) == "exampleblog.blogspot.com"


@pytest.mark.parametrize("bad", [None, 42, "", "   ", "mailto:someone@example.com", "http://"])
def test_voice_key_bad_input(bad: object) -> None:
    with pytest.raises(ValueError):
        voice_key(bad)  # type: ignore[arg-type]


def test_the_version_is_a_plain_string() -> None:
    assert isinstance(VOICE_KEY_VERSION, str) and VOICE_KEY_VERSION


# -------------------------------------------------------------------- voice_kind


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        ("http://www.example.com/", "unknown"),  # a custom domain says nothing by itself
        ("http://news.example.org/2009/05/story.html", "unknown"),
        ("http://example.net/about/company.html", "unknown"),
        ("http://www.geocities.com/Athens/1234/", "personal"),
        ("http://www.geocities.com/exampleuser/", "personal"),
        ("http://members.tripod.com/~examplepage/", "personal"),
        ("http://www.angelfire.com/ca/examplepage/", "personal"),
        ("http://cs.example.org/~exampleuser/", "personal"),
        ("http://examplejournal.livejournal.com/", "personal"),
        ("http://www.livejournal.com/users/examplejournal/", "personal"),
        ("http://exampleblog.blogspot.com/", "personal"),
        ("http://examplepage.tripod.com/", "personal"),
        # groups and platform pages are nobody's personal voice
        ("http://community.livejournal.com/examplegroup/", "unknown"),
        ("http://www.livejournal.com/community/examplegroup/", "unknown"),
        ("http://www.livejournal.com/support/", "unknown"),
        ("http://www.geocities.com/Athens/", "unknown"),
        ("http://members.example.net/", "unknown"),
        # the first rule that matches decides: members.tripod.com is a member host,
        # so its own front page is not taken for a one-person subdomain
        ("http://members.tripod.com/", "unknown"),
        ("http://www.blogspot.com/", "unknown"),
        ("https://sites.google.com/site/examplesite/", "unknown"),
    ],
)
def test_voice_kind_from_the_url(url: str, kind: str) -> None:
    assert voice_kind(url) == kind


@pytest.mark.parametrize(
    ("url", "card", "kind"),
    [
        ("http://www.example.com/", {"voice_kind": "organisation"}, "organisation"),
        ("http://www.example.com/", {"voice_kind": "media"}, "media"),
        ("http://www.geocities.com/Athens/1234/", {"voice_kind": "unknown"}, "personal"),
        ("http://www.example.com/", {"dir_paths": ["Top/News/Newspapers/Regional"]}, "media"),
        ("http://www.example.com/", {"dir_paths": ["Top/Business/Food_and_Related_Products"]},
         "organisation"),
        ("http://www.example.com/", {"dir_paths": ["Top/Society/Organizations/Clubs"]},
         "organisation"),
        ("http://www.example.com/", {"dir_paths": ["Top/Society/People/Personal_Homepages/E"]},
         "personal"),
        # the deepest hint in one path wins: newspapers listed under Business are media
        ("http://www.example.com/", {"dir_paths": ["Top/Business/News_and_Media/Newspapers"]},
         "media"),
        # paths that disagree say nothing
        ("http://www.example.com/", {"dir_paths": ["Top/News/X", "Top/Business/Y"]}, "unknown"),
        ("http://www.example.com/", {"dir_paths": ["Top/News/X", "Top/News/Y"]}, "media"),
        ("http://www.example.com/", {"dir_paths": ["Top/Arts/Music"]}, "unknown"),
        ("http://www.example.com/", {"dir_paths": []}, "unknown"),
        ("http://www.example.com/", {"title": "Example Daily News"}, "unknown"),
        # a directory listing never overrides a personal address (Fable review
        # truth-03): DMOZ filed fan pages under topical folders; only the card's
        # own voice_kind can
        ("http://www.geocities.com/Athens/1234/", {"dir_paths": ["Top/Business/Small"]},
         "personal"),
        ("http://www.geocities.com/Athens/1234/", {"voice_kind": "organisation"},
         "organisation"),
        ("http://www.example.com/", None, "unknown"),
    ],
)  # fmt: skip
def test_voice_kind_from_a_card(url: str, card: dict[str, object] | None, kind: str) -> None:
    assert voice_kind(url, card) == kind


@pytest.mark.parametrize(
    "card",
    [
        "Top/News",
        ["voice_kind", "media"],
        {"voice_kind": "blogger"},
        {"voice_kind": 3},
        {"dir_paths": "Top/News"},
        {"dir_paths": [3]},
    ],
)
def test_voice_kind_bad_card(card: object) -> None:
    with pytest.raises(ValueError):
        voice_kind("http://www.example.com/", card)  # type: ignore[arg-type]


def test_voice_kind_bad_url() -> None:
    with pytest.raises(ValueError):
        voice_kind("")


def test_the_kinds_are_the_four_the_design_names() -> None:
    assert set(VOICE_KINDS) == {"personal", "organisation", "media", "unknown"}


# -------------------------------------------------------------------- visibility

PERSONAL = "http://www.geocities.com/Athens/1234/"


def test_a_withdrawn_personal_voice_is_hidden_in_shared_mode() -> None:
    record = {"url": PERSONAL, "withdrawn": True}
    assert visibility(record, "shared") == ("hidden", WITHDRAWN_REASON)
    # the local-mode option never reaches shared mode
    assert visibility(record, "shared", {"show_withdrawn_pointers": True}) == (
        "hidden",
        WITHDRAWN_REASON,
    )


def test_a_withdrawn_personal_voice_is_hidden_in_local_mode_by_default() -> None:
    record = {"url": PERSONAL, "withdrawn": True}
    assert visibility(record, "local") == ("hidden", WITHDRAWN_REASON)
    assert visibility(record, "local", {}) == ("hidden", WITHDRAWN_REASON)
    assert visibility(record, "local", {"show_withdrawn_pointers": False})[0] == "hidden"


def test_local_mode_may_show_a_withdrawn_personal_voice_as_a_pointer_with_the_reason() -> None:
    record = {"url": PERSONAL, "withdrawn": True}
    shown, reason = visibility(record, "local", {"show_withdrawn_pointers": True, "other": 1})
    assert shown == "pointer_only"
    assert reason == WITHDRAWN_REASON and "withdrawn" in reason


def test_a_closed_host_is_never_a_withdrawal() -> None:
    assert visibility({"url": PERSONAL, "closed": True}, "shared") == ("visible", "")
    # The host shut, so every page is gone: a withdrawal inferred from that is no withdrawal.
    # (Before the M1a review closed=True also overrode an explicit withdrawal; see below.)
    inferred = {"url": PERSONAL, "closed": True, "withdrawn": True, "withdrawal_source": "inferred"}
    assert visibility(inferred, "shared") == ("visible", "")
    assert visibility(inferred, "local") == ("visible", "")


@pytest.mark.parametrize("source", [None, "explicit"])
def test_an_explicit_withdrawal_counts_on_a_host_that_later_closed(source: str | None) -> None:
    record = {
        "url": "http://www.geocities.com/Athens/1234/",
        "withdrawn": True,
        "closed": True,
        "withdrawal_source": source,
    }
    assert visibility(record, "shared") == ("hidden", WITHDRAWN_REASON)
    assert visibility(record, "local") == ("hidden", WITHDRAWN_REASON)
    pointers = {"show_withdrawn_pointers": True}
    assert visibility(record, "local", pointers) == ("pointer_only", WITHDRAWN_REASON)
    # Inferred from absence on a host that is still up, it counts too.
    open_host = {"url": PERSONAL, "withdrawn": True, "withdrawal_source": "inferred"}
    assert visibility(open_host, "shared") == ("hidden", WITHDRAWN_REASON)


@pytest.mark.parametrize("source", ["", "maybe", 1, True])
def test_an_unknown_withdrawal_source_is_refused(source: object) -> None:
    with pytest.raises(ValueError):
        visibility({"url": PERSONAL, "withdrawn": True, "withdrawal_source": source}, "shared")


@pytest.mark.parametrize("kind", ["organisation", "media"])
def test_organisation_and_media_voices_are_not_hidden_when_withdrawn(kind: str) -> None:
    record = {"url": PERSONAL, "voice_kind": kind, "withdrawn": True}
    assert visibility(record, "shared") == ("visible", "")


def test_a_record_kind_of_unknown_falls_back_to_the_address() -> None:
    # Fable review truth-01: "unknown" says nothing, so the address decides.
    record = {"url": PERSONAL, "voice_kind": "unknown", "withdrawn": True}
    assert visibility(record, "shared") == ("hidden", WITHDRAWN_REASON)


def test_a_voice_that_was_not_withdrawn_is_visible() -> None:
    for mode in MODES:
        assert visibility({"url": PERSONAL}, mode) == ("visible", "")
        assert visibility({"url": PERSONAL, "withdrawn": False}, mode) == ("visible", "")
        assert visibility({"voice_kind": "personal", "withdrawn": 0}, mode) == ("visible", "")


def test_the_kind_comes_from_the_record_then_the_url_and_card() -> None:
    assert visibility({"voice_kind": "personal", "withdrawn": 1}, "shared")[0] == "hidden"
    # An explicit withdrawal of unknown kind hides (Fable review truth-01); an
    # inferred one does not, and a card that names an organisation shows it.
    custom = {"url": "http://www.example.com/", "withdrawn": True}
    assert visibility(custom, "shared")[0] == "hidden"
    assert visibility({**custom, "withdrawal_source": "inferred"}, "shared")[0] == "visible"
    assert visibility({**custom, "card": {"voice_kind": "organisation"}}, "shared")[0] == (
        "visible"
    )
    with_card = {"url": "http://www.example.com/", "card": {"voice_kind": "personal"}}
    assert visibility({**with_card, "withdrawn": True}, "shared")[0] == "hidden"
    assert visibility({"withdrawn": True}, "shared") == ("hidden", WITHDRAWN_REASON)


def test_every_answer_is_one_of_the_three_visibilities() -> None:
    assert set(VISIBILITIES) == {"visible", "pointer_only", "hidden"}
    for record in ({"url": PERSONAL, "withdrawn": True}, {"url": PERSONAL}):
        for mode in MODES:
            for settings in (None, {"show_withdrawn_pointers": True}):
                shown, reason = visibility(record, mode, settings)
                assert shown in VISIBILITIES
                assert bool(reason) is (shown != "visible")


@pytest.mark.parametrize(
    ("record", "mode", "settings"),
    [
        ({"url": PERSONAL, "withdrawn": True}, "public", None),
        ({"url": PERSONAL, "withdrawn": True}, "SHARED", None),
        ({"url": PERSONAL, "withdrawn": True}, None, None),
        ([("withdrawn", True)], "shared", None),
        (None, "shared", None),
        ({"url": PERSONAL, "withdrawn": "yes"}, "shared", None),
        ({"url": PERSONAL, "closed": "no"}, "shared", None),
        ({"url": PERSONAL, "withdrawn": 2}, "shared", None),
        ({"voice_kind": "blogger", "withdrawn": True}, "shared", None),
        ({"voice_kind": "blogger"}, "shared", None),
        ({"url": PERSONAL, "withdrawn": True}, "local", ["show_withdrawn_pointers"]),
        ({"url": PERSONAL, "withdrawn": True}, "local", {"show_withdrawn_pointers": "false"}),
        ({"url": "", "withdrawn": True}, "shared", None),
    ],
)
def test_visibility_bad_input(record: object, mode: object, settings: object) -> None:
    with pytest.raises(ValueError):
        visibility(record, mode, settings)  # type: ignore[arg-type]
