"""Trails (pastsearch/trails.py): next steps from one hit, only to URLs the same answer returned."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

import httpx
import pytest

from pastsearch import store as store_module
from pastsearch import trails as trails_module
from pastsearch.app import App
from pastsearch.config import Config
from pastsearch.lanes import MAX_LANE_LIMIT, hit_id_for
from pastsearch.lanes import delicious as delicious_module
from pastsearch.models import Page
from pastsearch.store import ANSWER_RETENTION_S
from pastsearch.trails import MAX_LIMIT, TRAIL_KINDS, TRAIL_NOTES, Trail, trails
from pastsearch.util import DateLike, sha1_b32
from tests.helpers import FakeClock

HIT = "http://blog.example.com/2005/zebra.html"  # the hit the trails start from
LINKED = "http://linked.example.org/crossings"  # in the answer, an outlink of HIT
BOTH = "http://both.example.org/"  # in the answer, an outlink and in the blogroll
FRIEND = "http://friend.example.net/"  # in the answer, in HIT's blogroll only
SIBLING = "http://blog.example.com/2005/horses.html"  # in the answer, the same voice as HIT
PLAIN = "http://plain.example.net/zoo"  # in the answer, no relation to HIT
OUTSIDE = "http://outside.example.com/never-returned"  # linked from HIT, NOT in the answer
SPELLED = "https://www.spelled.example.org/page/"  # how HIT links to it
SPELLED_AS_RETURNED = "http://spelled.example.org/page"  # how the answer returned it


class NoNetwork:
    """A transport that fails the test on any request at all."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        raise AssertionError(f"trails sent a request to {request.url.host}")


@pytest.fixture
def transport() -> NoNetwork:
    return NoNetwork()


@pytest.fixture
def app(cfg: Config, clock: FakeClock, transport: NoNetwork) -> Iterator[App]:
    """An App whose every request fails the test; checked once more after the test."""
    with App(cfg, httpx.MockTransport(transport), clock=clock, sleep=clock.sleep,
             wall_clock=clock) as made:  # fmt: skip
        yield made
    assert transport.requests == []


def add_page(
    app: App, url: str, *, outlinks: Sequence[str] = (), blogroll: Sequence[str] = ()
) -> int:
    raw = f"<html><body>{url}</body></html>".encode()
    page = Page(url=url, host="", source="wayback", capture_ts="2005-06-01T00:00:00Z",
                digest=sha1_b32(raw))  # fmt: skip
    page_id, created = app.store.add_page(page, url, raw=raw, outlinks=outlinks, blogroll=blogroll)
    assert created
    return page_id


def id_of(url: str) -> str:
    return hit_id_for(Page(url=url, host="", source="wayback", capture_ts="2005-06-01T00:00:00Z"))


def put(app: App, urls: list[str]) -> str:
    """Log an answer that returned ``urls``, each with its hit id."""
    return app.store.answers.put(urls, hit_ids=[id_of(url) for url in urls])


@pytest.fixture
def answer(app: App) -> str:
    """HIT is stored with its links; the answer returned HIT and five related or plain URLs."""
    add_page(app, HIT, outlinks=[LINKED, BOTH, OUTSIDE, SPELLED, HIT], blogroll=[BOTH, FRIEND])
    return put(app, [HIT, LINKED, BOTH, FRIEND, SIBLING, PLAIN, SPELLED_AS_RETURNED])


def pairs(found: list[Trail]) -> list[tuple[str, str]]:
    return [(trail.kind, trail.url) for trail in found]


# --------------------------------------------------------- the central rule


def test_a_linked_url_the_answer_did_not_return_never_appears(app: App, answer: str) -> None:
    found = trails(app, answer, id_of(HIT))
    assert OUTSIDE in app.store.links_for(app.store.find_capture_id(HIT)[0], "outlink")  # type: ignore[index]
    assert OUTSIDE not in [trail.url for trail in found]
    # A URL another answer returned is still outside this one.
    put(app, [OUTSIDE])
    assert OUTSIDE not in [trail.url for trail in trails(app, answer, id_of(HIT))]
    # Control: once this answer returns it, the same link becomes a trail.
    with_outside = put(app, [HIT, OUTSIDE])
    assert ("outlink", OUTSIDE) in pairs(trails(app, with_outside, id_of(HIT)))
    for trail in found:
        assert app.store.answers.has(answer, trail.url)


def test_each_kind_is_found_and_ordered_by_kind_then_url(app: App, answer: str) -> None:
    assert pairs(trails(app, answer, id_of(HIT))) == [
        ("outlink", BOTH),
        ("outlink", LINKED),
        ("outlink", SPELLED_AS_RETURNED),
        ("blogroll", FRIEND),
        ("same_voice", SIBLING),
    ]


def test_an_address_found_by_two_kinds_keeps_the_first_kind(app: App, answer: str) -> None:
    found = trails(app, answer, id_of(HIT))
    assert [trail.kind for trail in found if trail.url == BOTH] == ["outlink"]
    # A hub page lists a page of its own voice in its blogroll: blogroll comes before same_voice.
    add_page(app, "http://hub.example.com/", blogroll=[SIBLING, "http://hub.example.com/b"])
    hub = put(app, ["http://hub.example.com/", SIBLING, "http://hub.example.com/b"])
    # hub.example.com/b is also the hub's own voice; the blogroll kind still wins.
    assert pairs(trails(app, hub, id_of("http://hub.example.com/"))) == [
        ("blogroll", SIBLING),
        ("blogroll", "http://hub.example.com/b"),
    ]


def test_the_hit_itself_is_never_a_trail(app: App, answer: str) -> None:
    # HIT links to itself and shares its own voice; neither makes it a trail.
    assert HIT not in [trail.url for trail in trails(app, answer, id_of(HIT))]


def test_a_trail_shows_the_address_as_the_answer_returned_it(app: App, answer: str) -> None:
    found = {trail.url: trail for trail in trails(app, answer, id_of(HIT))}
    assert SPELLED_AS_RETURNED in found and SPELLED not in found


def test_same_voice_without_a_stored_page(app: App) -> None:
    # Nothing stored for the hit: no outlink or blogroll, but the voice still leads on.
    answer = put(app, [HIT, SIBLING, PLAIN])
    assert pairs(trails(app, answer, id_of(HIT))) == [("same_voice", SIBLING)]
    assert trails(app, answer, id_of(PLAIN)) == []


def test_notes_and_to_dict(app: App, answer: str) -> None:
    found = trails(app, answer, id_of(HIT))
    for trail in found:
        assert trail.note == TRAIL_NOTES[trail.kind]
        assert list(trail.to_dict()) == ["kind", "url", "hit_id", "note"]
    assert (
        set(TRAIL_NOTES) == set(TRAIL_KINDS) == {"outlink", "blogroll", "same_voice", "co_tagged"}
    )
    assert Trail("outlink", LINKED, None, "linked from the page").to_dict() == {
        "kind": "outlink", "url": LINKED, "hit_id": None, "note": "linked from the page",
    }  # fmt: skip


@pytest.mark.parametrize(
    "args",
    [
        ("link", LINKED, None, ""),
        ("outlink", "  ", None, ""),
        ("outlink", None, None, ""),
        ("outlink", LINKED, 7, ""),
        ("outlink", LINKED, None, None),
    ],
)
def test_a_bad_trail_raises_value_error(args: tuple[Any, ...]) -> None:
    with pytest.raises(ValueError):
        Trail(*args)


# ---------------------------------------------------------------- hit ids


def test_the_logged_hit_id_is_given(app: App, answer: str) -> None:
    # The real answers log (Answers.hit_id_of) gives each trail the id logged with its URL.
    found = trails(app, answer, id_of(HIT))
    assert found and all(trail.hit_id == id_of(trail.url) for trail in found)
    # Every id given is one the answer log resolves back to that URL.
    for trail in found:
        assert app.store.answers.url_of(answer, trail.hit_id) == trail.url  # type: ignore[arg-type]


def test_a_url_logged_without_a_hit_id_gives_none(app: App) -> None:
    # An archived copy of a dead page is logged with no hit id (contract 11.2 step 8).
    answer = app.store.answers.put([HIT, SIBLING], hit_ids=[id_of(HIT), None])
    assert pairs(trails(app, answer, id_of(HIT))) == [("same_voice", SIBLING)]
    assert [trail.hit_id for trail in trails(app, answer, id_of(HIT))] == [None]


def test_the_lookup_is_the_answers_log(
    app: App, answer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A planted lookup shows trails take the id from Answers.hit_id_of and nowhere else.
    monkeypatch.setattr(store_module.Answers, "hit_id_of", lambda self, answer_id, url: "hx")
    assert {trail.hit_id for trail in trails(app, answer, id_of(HIT))} == {"hx"}


# --------------------------------------------------------------- refusals


def test_an_expired_answer_raises(app: App, answer: str, clock: FakeClock) -> None:
    clock.advance(ANSWER_RETENTION_S - 1)
    assert trails(app, answer, id_of(HIT))  # control: one second before, it still works
    clock.advance(2)
    with pytest.raises(ValueError, match="unknown or expired answer id"):
        trails(app, answer, id_of(HIT))


def test_an_unknown_answer_raises(app: App, answer: str) -> None:
    for bad in ("a" + "b" * 26, "not an id", ""):
        with pytest.raises(ValueError, match="unknown or expired answer id"):
            trails(app, bad, id_of(HIT))


def test_a_foreign_hit_id_raises(app: App, answer: str) -> None:
    other = put(app, ["http://elsewhere.example.com/"])
    assert app.store.answers.url_of(other, id_of("http://elsewhere.example.com/"))  # control
    for bad in (id_of("http://elsewhere.example.com/"), id_of(OUTSIDE), "h" + "a" * 16, ""):
        with pytest.raises(ValueError, match="that hit is not part of this answer"):
            trails(app, answer, bad)


def test_an_excluded_url_is_dropped(app: App, answer: str) -> None:
    assert LINKED in [trail.url for trail in trails(app, answer, id_of(HIT))]  # control
    app.exclusions.add("http://linked.example.org/")
    app.exclusions.add(SIBLING)
    found = [trail.url for trail in trails(app, answer, id_of(HIT))]
    assert LINKED not in found and SIBLING not in found
    assert BOTH in found


@pytest.mark.parametrize(
    "kwargs",
    [
        {"mode": "LOCAL"},
        {"mode": None},
        {"limit": 0},
        {"limit": MAX_LIMIT + 1},
        {"limit": True},
        {"limit": 2.0},
    ],  # fmt: skip
)
def test_bad_arguments_raise_value_error(app: App, answer: str, kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        trails(app, answer, id_of(HIT), **kwargs)


def test_the_limit_cuts_after_ordering(app: App, answer: str) -> None:
    assert pairs(trails(app, answer, id_of(HIT), limit=2)) == [
        ("outlink", BOTH),
        ("outlink", LINKED),
    ]
    assert len(trails(app, answer, id_of(HIT), limit=MAX_LIMIT)) == 5


def test_trails_write_nothing(app: App, answer: str) -> None:
    before = (app.store.stats(), app.store.answers.urls(answer))
    for mode in ("shared", "local"):
        trails(app, answer, id_of(HIT), mode=mode)
    assert (app.store.stats(), app.store.answers.urls(answer)) == before


# -------------------------------------------------------------- co-tagged


class StandInDelicious:
    """Stand-in for lanes.delicious.DeliciousLane (contract 9.1): the exact signature, no **kwargs."""

    name = "delicious"
    source_id = "delicious"
    remote = False
    made: list[StandInDelicious] = []
    pool: list[str] = []
    is_available = True
    refuse_url = False

    def __init__(self, app: App) -> None:
        self.app = app
        self.calls: list[tuple[str, DateLike, DateLike, int]] = []
        type(self).made.append(self)

    def available(self, app: App) -> tuple[bool, str]:
        return (True, "") if self.is_available else (False, "no data ingested yet")

    def co_tagged(
        self, url: str, date_from: DateLike, date_to: DateLike, limit: int = 10
    ) -> list[str]:
        self.calls.append((url, date_from, date_to, limit))
        if self.refuse_url:
            raise ValueError("url must be an http(s) address with a host")
        return list(self.pool)[:limit]


@pytest.fixture
def delicious(monkeypatch: pytest.MonkeyPatch) -> type[StandInDelicious]:
    monkeypatch.setattr(delicious_module, "DeliciousLane", StandInDelicious)
    monkeypatch.setattr(StandInDelicious, "made", [])
    # A long pool: the answer's co-tagged URL sits far down it, past any small limit.
    filler = [f"http://filler{i}.example.com/" for i in range(40)]
    monkeypatch.setattr(StandInDelicious, "pool", [*filler, PLAIN, OUTSIDE])
    return StandInDelicious


def test_co_tagged_is_used_only_in_local_mode(
    app: App, answer: str, delicious: type[StandInDelicious]
) -> None:
    shared = trails(app, answer, id_of(HIT))
    assert "co_tagged" not in {trail.kind for trail in shared}
    assert delicious.made == []  # the lane is not even built in shared mode
    local = trails(app, answer, id_of(HIT), mode="local")
    assert ("co_tagged", PLAIN) in pairs(local)
    assert OUTSIDE not in [trail.url for trail in local]  # co-tagged, but not in the answer
    assert pairs(local)[-1] == ("co_tagged", PLAIN)  # the last kind
    [lane] = delicious.made
    assert lane.calls == [(HIT, None, None, MAX_LANE_LIMIT)]  # an open window, the whole pool
    assert [trail.note for trail in local if trail.kind == "co_tagged"] == [
        TRAIL_NOTES["co_tagged"]
    ]


def test_co_tagged_needs_the_lane_to_be_available(
    app: App, answer: str, delicious: type[StandInDelicious], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(delicious, "is_available", False)
    local = trails(app, answer, id_of(HIT), mode="local")
    assert "co_tagged" not in {trail.kind for trail in local}
    assert [lane.calls for lane in delicious.made] == [[]]


def test_a_co_tagged_address_found_another_way_keeps_the_earlier_kind(
    app: App, answer: str, delicious: type[StandInDelicious], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(delicious, "pool", [LINKED, SIBLING, PLAIN])
    local = trails(app, answer, id_of(HIT), mode="local")
    assert [trail.kind for trail in local if trail.url == LINKED] == ["outlink"]
    assert [trail.kind for trail in local if trail.url == SIBLING] == ["same_voice"]
    assert [trail.kind for trail in local if trail.url == PLAIN] == ["co_tagged"]


def test_an_address_the_lane_cannot_read_has_no_co_tagged_trails(
    app: App, answer: str, delicious: type[StandInDelicious], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(delicious, "refuse_url", True)
    local = trails(app, answer, id_of(HIT), mode="local")
    assert "co_tagged" not in {trail.kind for trail in local}
    assert pairs(local) == pairs(trails(app, answer, id_of(HIT)))


def test_the_module_imports_the_delicious_lane_only_when_used() -> None:
    assert "DeliciousLane" not in vars(trails_module)
