"""The extractive answer (pastsearch/answer_extractive.py): exact quotes, ceilings, sections, no network."""

from __future__ import annotations

import json
import random
import re
import sys
import types
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from typing import Any

import httpx
import pytest

from pastsearch import answer_extractive as ae
from pastsearch.answer_extractive import (
    LATER_HEADING,
    LOCAL_QUOTE_WORDS,
    NO_PERIOD_EVIDENCE,
    PERIOD_HEADING,
    POINTER_NOTE,
    Answer,
    Quote,
    count_words,
    extractive_answer,
    opening_for,
    query_terms,
    quote_spans,
    quotes_per_result,
    voice_group,
    word_ceiling,
)
from pastsearch.app import App
from pastsearch.config import Config
from pastsearch.coverage import render_coverage
from pastsearch.lanes import Window, finish_hits
from pastsearch.lanes.local import LocalLane
from pastsearch.models import Hit, Page
from pastsearch.net import Offline
from tests.helpers import DAY, FakeClock

WINDOW = ("2005", "2005")


class NoNetwork:
    """A transport that fails the test on any request at all."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        raise AssertionError(f"the extractive answer sent a request to {request.url.host}")


@pytest.fixture
def transport() -> NoNetwork:
    return NoNetwork()


@pytest.fixture
def app(cfg: Config, clock: FakeClock, transport: NoNetwork) -> Iterator[App]:
    made = App(
        cfg, httpx.MockTransport(transport), clock=clock, sleep=clock.sleep, wall_clock=clock
    )
    try:
        yield made
    finally:
        made.close()
    assert transport.requests == []  # no test in this file may reach the network


def add(
    app: App,
    url: str,
    text: str,
    *,
    capture_ts: str | None = "2005-06-01T00:00:00Z",
    dateline: str | None = "2005-05-10",
    source: str = "wayback",
    raw: bool = False,
) -> int:
    """Store a page (text only unless ``raw``) and return its row id."""
    page = Page(url=url, host="", title="t", source=source, capture_ts=capture_ts,
                dateline=dateline, replay_url=f"https://web.archive.org/web/2005/{url}")  # fmt: skip
    body = f"<html><body>{url} {text}</body></html>".encode() if raw else None
    page_id, created = app.store.add_page(page, text, raw=body)
    assert created
    return page_id


def hit_for(app: App, page_id: int, *, lane: str = "local", **extra: Any) -> Hit:
    page = app.store.get_page(page_id)
    assert page is not None
    return Hit(page=page, lane=lane, score=1.0, extra={"page_id": page_id, **extra})


def words(n: int, word: str = "filler") -> str:
    return " ".join(f"{word}{i}" for i in range(n))


def answer(app: App, ids: Sequence[int], question: str = "zebra", mode: str = "shared",
           window: tuple[str | None, str | None] = WINDOW, **kwargs: Any) -> Answer:  # fmt: skip
    hits = [hit_for(app, page_id) for page_id in ids]
    return extractive_answer(app, question, window[0], window[1], mode, hits=hits, **kwargs)


def quotes(result: Answer) -> list[Quote]:
    return [*result.period, *result.later_copies]


# ---------------------------------------------------------------- exactness

VOCAB = (
    "zebra", "Zebra", "ZEBRA", "zebras,", "(zebra)", "crossing", "Crossings.", "road",
    "stripes", "beacon", "İstanbul", "straße", "naïve", "café", "x", "of", "the", "a",
    "flashing", "amber", "walk", "Zebra-crossing",
)  # fmt: skip
SEPARATORS = (" ", " ", " ", "  ", "\n", "\t", " \n ")
QUESTION_WORDS = (
    "zebra", "crossing", "beacon", "istanbul", "café", "naive", "the", "unicorn",
    "STRIPES", "Road", "an", "amber",
)  # fmt: skip


def _starts_word(text: str, at: int) -> bool:
    return at == 0 or bool(re.match(r"\s", text[at - 1]))


def _ends_word(text: str, at: int) -> bool:
    return at == len(text) or bool(re.match(r"\s", text[at]))


def test_every_quote_is_an_exact_slice_over_200_random_pages(app: App) -> None:
    rng = random.Random(20051231)
    total = 0
    for case in range(200):
        body = rng.choice(("", " ", "\n")) + "".join(
            rng.choice(VOCAB) + rng.choice(SEPARATORS) for _ in range(rng.randint(0, 400))
        )
        page_id = add(app, f"http://site{case % 7}.example.com/page{case}.html", body)
        stored = app.store.get_text(page_id)
        question = " ".join(rng.sample(QUESTION_WORDS, rng.randint(1, 4)))
        mode = rng.choice(("shared", "local"))
        result = answer(app, [page_id], question, mode)
        terms = query_terms(question)
        ceiling = word_ceiling(app.cfg, mode, len(stored.split()))
        found = quotes(result)
        assert len(found) <= quotes_per_result(app.cfg, mode)
        spans = []
        for quote in found:
            assert quote.text is not None and quote.start is not None and quote.end is not None
            assert quote.text == stored[quote.start : quote.end]
            assert any(re.search(re.escape(t), quote.text, re.IGNORECASE) for t in terms)
            assert 1 <= count_words(quote.text) <= ceiling
            assert _starts_word(stored, quote.start) and _ends_word(stored, quote.end)
            assert not quote.text[0].isspace() and not quote.text[-1].isspace()
            spans.append((quote.start, quote.end))
        spans.sort()
        assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:], strict=False))
        has_match = any(re.search(re.escape(t), stored, re.IGNORECASE) for t in terms)
        assert bool(found) == has_match  # a page that holds a term is always quoted
        total += len(found)
    assert total > 150  # the property ran on real quotes, not on empty answers


def test_a_letter_whose_lower_case_is_longer_falls_back_to_a_regex(app: App) -> None:
    text = "İİ Old İstanbul trams ran past the zebra crossing by the İnn."
    assert len(text.lower()) != len(text)
    page_id = add(app, "http://trams.example.org/", text)
    result = answer(app, [page_id], "istanbul zebra", "local")
    found = quotes(result)
    assert [q.text for q in found] == [text[q.start : q.end] for q in found]
    assert "İstanbul" in found[0].text and "zebra" in found[0].text


# ------------------------------------------------------------------ ceilings


def test_shared_quotes_are_at_most_25_words(app: App) -> None:
    text = words(500) + " zebra " + words(500, "more")
    page_id = add(app, "http://long.example.com/", text)
    found = quotes(answer(app, [page_id]))
    assert len(found) == 1 and count_words(found[0].text or "") == 25
    assert "zebra" in (found[0].text or "")
    app.cfg = replace(app.cfg, quote_max_words=7)
    assert count_words(quotes(answer(app, [page_id]))[0].text or "") == 7


def test_shared_quotes_are_at_most_a_tenth_of_the_page(app: App) -> None:
    text = words(49) + " zebra " + words(50, "more")
    assert count_words(text) == 100
    found = quotes(answer(app, [add(app, "http://short.example.com/", text)]))
    assert len(found) == 1 and count_words(found[0].text or "") == 10
    tiny = quotes(answer(app, [add(app, "http://tiny.example.com/", "the zebra")]))
    assert [q.text for q in tiny] == ["zebra"]  # at least one word, however short the page


def test_one_quote_per_result_in_shared_mode_and_three_in_local(app: App) -> None:
    text = " ".join(["zebra " + words(100, f"w{i}x") for i in range(4)])
    page_id = add(app, "http://many.example.com/", text)
    assert len(quotes(answer(app, [page_id], mode="shared"))) == 1
    local = quotes(answer(app, [page_id], mode="local"))
    assert len(local) == 3
    assert all(count_words(q.text or "") == LOCAL_QUOTE_WORDS for q in local[1:])
    starts = [q.start or 0 for q in local]
    assert starts == sorted(starts)


def test_three_quotes_per_voice_in_shared_mode_and_no_voice_ceiling_in_local(app: App) -> None:
    ids = [add(app, f"http://www.example.com/{n}.html", f"zebra page {n}") for n in "abcd"]
    shared = answer(app, ids, mode="shared")
    assert [q.page_id for q in shared.period] == ids[:3]
    assert {q.voice for q in shared.period} == {"example.com"}
    assert len(answer(app, ids, mode="local").period) == 4
    app.cfg = replace(app.cfg, quotes_per_voice=1)
    assert [q.page_id for q in answer(app, ids, mode="shared").period] == ids[:1]


def test_local_quotes_never_overlap(app: App) -> None:
    # words 0-9 filler, 10 zebra, 11 x, 12 zebra, 13-82 filler, 83 zebra, then filler
    text = words(10) + " zebra x zebra " + words(70) + " zebra " + words(200)
    found = quotes(answer(app, [add(app, "http://near.example.com/", text)], mode="local"))
    assert len(found) == 2  # the match at word 12 lies inside the first quote
    first, second = found
    assert first.start == 0 and (first.text or "").split()[-1] == "filler46"  # words 0-59
    assert (first.end or 0) < (second.start or 0)
    assert (second.text or "").startswith("filler47 ")  # cut at word 60, not reaching back
    assert count_words(first.text or "") == count_words(second.text or "") == LOCAL_QUOTE_WORDS


# ------------------------------------------------------------------- opening


def test_the_opening_counts_pages_not_quotes(app: App) -> None:
    one = add(app, "http://one.example.com/",
              "zebra " + words(100) + " zebra " + words(100) + " zebra " + words(30))  # fmt: skip
    two = add(app, "http://two.example.org/", "a zebra here")
    unrelated = add(app, "http://three.example.net/", "nothing to see")
    assert answer(app, []).opening == NO_PERIOD_EVIDENCE
    assert answer(app, [unrelated]).opening == NO_PERIOD_EVIDENCE
    assert answer(app, [one]).opening == NO_PERIOD_EVIDENCE
    local_one = answer(app, [one], mode="local")
    assert len(local_one.period) == 3 and local_one.opening == NO_PERIOD_EVIDENCE
    assert answer(app, [one, two]).opening is None
    assert answer(app, [one, two], mode="local").opening is None


def test_pointers_and_later_copies_do_not_open_the_answer(app: App, clock: FakeClock) -> None:
    period = add(app, "http://one.example.com/", "a zebra")
    later = add(app, "http://two.example.org/", "a zebra", capture_ts="2011-01-01T00:00:00Z")
    result = answer(app, [period, later])
    assert len(result.period) == 1 and len(result.later_copies) == 1
    assert result.opening == NO_PERIOD_EVIDENCE
    clock.advance(31 * DAY)
    fresh = add(app, "http://three.example.net/", "a zebra")
    stale = answer(app, [period, fresh])
    assert [q.is_pointer for q in stale.period] == [True, False]
    assert stale.opening == NO_PERIOD_EVIDENCE


# ------------------------------------------------------------ passed-in hits


def test_an_excluded_hit_passed_in_is_never_quoted(app: App) -> None:
    kept = add(app, "http://open.example.com/", "a zebra")
    gone = add(app, "http://private.example.org/diary.html", "a zebra")
    assert {q.page_id for q in answer(app, [kept, gone]).period} == {kept, gone}  # control
    app.exclusions.add("http://private.example.org/diary.html", reason="owner_request")
    for mode in ("shared", "local"):
        assert {q.page_id for q in answer(app, [kept, gone], mode=mode).period} == {kept}


def test_a_delicious_hit_passed_in_is_not_quoted_in_shared_mode(app: App) -> None:
    page_id = add(app, "http://bookmarked.example.com/", "a zebra")
    hit = hit_for(app, page_id, lane="delicious")
    shared = extractive_answer(app, "zebra", *WINDOW, "shared", hits=[hit])
    assert quotes(shared) == []
    local = extractive_answer(app, "zebra", *WINDOW, "local", hits=[hit])
    assert [q.page_id for q in local.period] == [page_id]  # the gate, not the text, refused it


def test_a_page_row_not_served_in_shared_mode_is_not_quoted(app: App) -> None:
    page_id = add(app, "http://meta.example.com/", "a zebra", source="searxng")
    row = app.store.get_page(page_id)
    assert row is not None
    hit = Hit(page=replace(row, source="wayback"), lane="local", extra={"page_id": page_id})
    assert quotes(extractive_answer(app, "zebra", *WINDOW, "shared", hits=[hit])) == []
    assert len(quotes(extractive_answer(app, "zebra", *WINDOW, "local", hits=[hit]))) == 1


def test_a_hit_must_name_its_own_page(app: App) -> None:
    mine = add(app, "http://mine.example.com/a", "a zebra here")
    other = add(app, "http://other.example.org/b", "another zebra there")
    page = app.store.get_page(mine)
    assert page is not None
    good = Hit(page=page, lane="local", extra={"page_id": mine})
    same_page = Hit(page=replace(page, url="https://www.mine.example.com/a/"), lane="local",
                    extra={"page_id": mine})  # fmt: skip
    assert [q.page_id for q in quotes(extractive_answer(app, "zebra", *WINDOW, hits=[good]))] == [
        mine
    ]
    assert len(quotes(extractive_answer(app, "zebra", *WINDOW, hits=[same_page]))) == 1
    for extra in ({"page_id": other}, {"page_id": 99999}, {}, {"page_id": str(mine)},
                  {"page_id": True}):  # fmt: skip
        hit = Hit(page=page, lane="local", extra=extra)
        assert quotes(extractive_answer(app, "zebra", *WINDOW, hits=[hit])) == []


def test_one_page_is_quoted_once(app: App) -> None:
    page_id = add(app, "http://twice.example.com/", "zebra " + words(100) + " zebra")
    hit = hit_for(app, page_id)
    result = extractive_answer(app, "zebra", *WINDOW, "local", hits=[hit, hit])
    assert len(result.period) == 2  # two quotes of one page, not four


def test_limit_caps_the_hits_considered(app: App) -> None:
    ids = [add(app, f"http://p{n}.example.com/", "a zebra") for n in range(3)]
    assert [q.page_id for q in answer(app, ids, limit=2).period] == ids[:2]
    assert [q.page_id for q in answer(app, ids, limit=3).period] == ids


# ------------------------------------------------------------------ sections


def test_a_p3_page_goes_to_later_copies_only(app: App) -> None:
    page_id = add(app, "http://later.example.com/", "a zebra", capture_ts="2011-04-01T00:00:00Z",
                  dateline="2005-03-01")  # fmt: skip
    result = answer(app, [page_id])
    assert result.period == []
    assert [(q.page_id, q.label) for q in result.later_copies] == [(page_id, "P3")]


def test_b_l_and_u_are_left_out_with_a_note(app: App) -> None:
    before = add(app, "http://before.example.com/", "a zebra", capture_ts="2004-06-01T00:00:00Z",
                 dateline=None)  # fmt: skip
    after = add(app, "http://after.example.com/", "a zebra", capture_ts="2011-01-01T00:00:00Z",
                dateline=None)  # fmt: skip
    unknown = add(app, "http://unknown.example.com/", "a zebra", capture_ts=None, dateline=None,
                  source="local")  # fmt: skip
    kept = add(app, "http://kept.example.com/", "a zebra")
    labels = {
        h.extra["page_id"]: h.label
        for h in finish_hits(app, [hit_for(app, i) for i in (before, after, unknown)],
                                Window.of(*WINDOW), "shared")
    }  # fmt: skip
    assert labels == {before: "B", after: "L", unknown: "U"}
    result = answer(app, [before, after, unknown, kept])
    assert [q.page_id for q in quotes(result)] == [kept]
    assert result.notes == ["3 results outside the period were not quoted"]
    assert answer(app, [before, kept]).notes == ["1 result outside the period was not quoted"]
    assert answer(app, [kept]).notes == []


# ------------------------------------------------------------------ pointers


def test_a_stale_copy_is_a_pointer_in_shared_mode_only(app: App, clock: FakeClock) -> None:
    page_id = add(app, "http://stale.example.com/", "a zebra " + words(100) + " zebra")
    assert all(not q.is_pointer for q in answer(app, [page_id]).period)  # control: fresh
    clock.advance((app.cfg.recheck_days + 1) * DAY)
    shared = answer(app, [page_id])
    assert len(shared.period) == 1
    pointer = shared.period[0]
    assert (pointer.text, pointer.start, pointer.end) == (None, None, None)
    assert pointer.note == POINTER_NOTE and pointer.is_pointer
    local = answer(app, [page_id], mode="local")
    assert len(local.period) == 2 and all(not q.is_pointer for q in local.period)


def test_no_match_gives_no_pointer_either(app: App, clock: FakeClock) -> None:
    page_id = add(app, "http://stale.example.com/", "horses only")
    clock.advance((app.cfg.recheck_days + 1) * DAY)
    assert quotes(answer(app, [page_id])) == []


# ------------------------------------------------------------- bases and order


def test_every_quote_names_its_date_and_voice_basis(app: App) -> None:
    dated = add(app, "http://dated.example.com/", "a zebra")
    captured = add(app, "http://captured.example.org/", "a zebra", dateline=None)
    for quote in quotes(answer(app, [dated, captured])):
        assert quote.voice_basis == "voice_key" and quote.voice
        assert quote.date_basis == ("dateline" if quote.page_id == dated else "capture")
        assert quote.hit_id.startswith("h") and quote.replay_url


def test_order_is_label_then_year_then_voice_then_hit(app: App) -> None:
    window = ("2004", "2006")
    p1_2006 = add(app, "http://a.example.com/1", "a zebra", capture_ts="2006-02-01T00:00:00Z",
                  dateline="2006-01-01")  # fmt: skip
    p1_2004_b = add(app, "http://b.example.com/1", "a zebra", capture_ts="2004-02-01T00:00:00Z",
                    dateline="2004-01-01")  # fmt: skip
    p1_2004_a = add(app, "http://a.example.com/2", "a zebra", capture_ts="2004-03-01T00:00:00Z",
                    dateline="2004-02-01")  # fmt: skip
    p1_2004_a2 = add(app, "http://a.example.com/3", "a zebra", capture_ts="2004-04-01T00:00:00Z",
                     dateline="2004-03-01")  # fmt: skip
    p2 = add(app, "http://c.example.com/", "a zebra", capture_ts="2004-05-01T00:00:00Z",
             dateline=None)  # fmt: skip
    e = add(app, "http://d.example.com/", "a zebra", capture_ts="2005-05-01T00:00:00Z",
            dateline="2003-01-01")  # fmt: skip
    p3 = add(app, "http://e.example.com/", "a zebra", capture_ts="2011-01-01T00:00:00Z",
             dateline="2005-01-01")  # fmt: skip
    order = [p3, e, p2, p1_2006, p1_2004_a2, p1_2004_b, p1_2004_a]
    result = answer(app, order, window=window, mode="local")
    assert [q.page_id for q in result.period] == [
        p1_2004_a2, p1_2004_a, p1_2004_b, p1_2006, p2, e,
    ]  # fmt: skip
    assert [q.label for q in result.period] == ["P1", "P1", "P1", "P1", "P2", "E"]
    assert [q.page_id for q in result.later_copies] == [p3]
    assert [q.n for q in quotes(result)] == list(range(1, 8))


# ------------------------------------------------------------- the candidates


def test_without_hits_the_local_lane_is_searched_and_ranked(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [add(app, f"http://p{n}.example.com/", f"zebra crossing {n}") for n in range(3)]
    add(app, "http://late.example.com/", "zebra", capture_ts="2009-01-01T00:00:00Z", dateline=None)
    searches: list[tuple[Any, ...]] = []
    ranked: list[tuple[dict[str, list[Hit]], Window]] = []

    class RecordingLane(LocalLane):
        def search(self, query: str, date_from: Any, date_to: Any, limit: int) -> Any:
            searches.append((query, date_from, date_to, limit))
            return super().search(query, date_from, date_to, limit)

    def fake_rank(lane_results: Mapping[str, Sequence[Hit]], window: Window) -> list[Hit]:
        ranked.append(({k: list(v) for k, v in lane_results.items()}, window))
        return list(reversed(lane_results["local"]))

    monkeypatch.setattr(ae, "LocalLane", RecordingLane)
    monkeypatch.setattr(ae, "_rank", fake_rank)
    result = extractive_answer(app, "  zebra crossing  ", "2005", "2005", "local", limit=7)
    assert searches == [("zebra crossing", "2005", "2005", 14)]
    (lane_results, window), = ranked  # fmt: skip
    assert list(lane_results) == ["local"] and window == Window.of("2005", "2005")
    assert all(h.hit_id and h.label == "P1" for h in lane_results["local"])  # finished first
    assert {h.extra["page_id"] for h in lane_results["local"]} == set(ids)
    assert sorted(q.page_id for q in result.period) == ids
    assert result.question == "zebra crossing"
    lane = result.coverage["lanes"]["local"]
    assert (lane["status"], lane["hits"]) == ("searched", 3)
    assert lane["window"] == {"from": "2005-01-01", "to": "2005-12-31"}


def test_the_default_rank_is_pastsearch_rank(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, ...]] = []

    def rank(lane_results: Mapping[str, Sequence[Hit]], window: Window,
             weights: Mapping[str, float] | None = None, rank_mode: str = "gated") -> list[Hit]:  # fmt: skip
        calls.append((lane_results, window, weights, rank_mode))
        return []

    stand_in = types.ModuleType("pastsearch.rank")
    stand_in.rank = rank  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pastsearch.rank", stand_in)
    window = Window.of("2005", "2005")
    assert ae._rank({"local": []}, window) == []
    assert calls == [({"local": []}, window, None, "gated")]


def test_a_failed_local_lane_is_a_coverage_skip(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    def offline(*args: object, **kwargs: object) -> None:
        raise Offline("http://private.example.com/")

    monkeypatch.setattr(app.store, "search_fts_ids", offline)
    monkeypatch.setattr(ae, "_rank", lambda lane_results, window: list(lane_results["local"]))
    result = extractive_answer(app, "zebra", *WINDOW)
    assert quotes(result) == [] and result.opening == NO_PERIOD_EVIDENCE
    lane = result.coverage["lanes"]["local"]
    assert (lane["status"], lane["hits"]) == ("skipped_offline", None)
    assert "private" not in json.dumps(result.to_dict())


def test_the_coverage_names_window_lane_and_ledger(app: App) -> None:
    page_id = add(app, "http://cov.example.com/", "a zebra")
    app.exclusions.add("http://elsewhere.example.org/", reason="operator")
    result = answer(app, [page_id, page_id])
    cov = result.coverage
    assert cov["window"] == {"from": "2005", "to": "2005"}
    assert cov["lanes"]["local"]["status"] == "searched" and cov["lanes"]["local"]["hits"] == 2
    assert cov["exclusions"]["version"] == app.exclusions.version()
    assert cov["exclusions"]["freshness"]["active"] == 1


def test_the_question_is_never_recorded(app: App) -> None:
    page_id = add(app, "http://private.example.com/", "a zebra")
    before = app.store.asks.count()
    answer(app, [page_id], "zebra secret question")
    assert app.store.asks.count() == before


@pytest.mark.parametrize(
    ("question", "date_from", "date_to", "mode", "limit", "hits"),
    [
        ("", "2005", "2005", "shared", 30, []),
        ("   ", "2005", "2005", "shared", 30, []),
        ("q" * 501, "2005", "2005", "shared", 30, []),
        (None, "2005", "2005", "shared", 30, []),
        ("zebra", None, None, "shared", 30, []),
        ("zebra", "2005-13", None, "shared", 30, []),
        ("zebra", "2006", "2005", "shared", 30, []),
        ("zebra", "2005", "2005", "public", 30, []),
        ("zebra", "2005", "2005", "shared", 0, []),
        ("zebra", "2005", "2005", "shared", 101, []),
        ("zebra", "2005", "2005", "shared", True, []),
        ("zebra", "2005", "2005", "shared", 30, "not hits"),
        ("zebra", "2005", "2005", "shared", 30, [{"url": "http://example.com/"}]),
    ],
)
def test_argument_errors(app: App, question: Any, date_from: Any, date_to: Any, mode: Any,
                         limit: Any, hits: Any) -> None:  # fmt: skip
    with pytest.raises(ValueError):
        extractive_answer(app, question, date_from, date_to, mode, hits=hits, limit=limit)


def test_the_largest_arguments_are_accepted(app: App) -> None:
    page_id = add(app, "http://big.example.com/", "a zebra")
    result = answer(app, [page_id], "zebra " + "q" * 494, limit=100)
    assert len(result.period) == 1


# --------------------------------------------------------------- round trip


def test_from_dict_of_to_dict_is_the_same_answer(app: App, clock: FakeClock) -> None:
    ids = [add(app, f"http://r{n}.example.com/", "zebra " + words(30)) for n in range(2)]
    ids.append(add(app, "http://later.example.org/", "zebra", capture_ts="2011-01-01T00:00:00Z"))
    first = answer(app, ids)
    clock.advance(40 * DAY)
    pointers = answer(app, ids)
    for original in (first, pointers):
        data = original.to_dict()
        assert list(data) == ["question", "window", "mode", "opening", "period",
                              "later_copies", "notes", "coverage"]  # fmt: skip
        assert Answer.from_dict(data) == original
        assert Answer.from_dict(json.loads(json.dumps(data))) == original
        data["period"].clear()  # to_dict is a copy
        assert original.period
    assert any(q.is_pointer for q in pointers.period)


def _good_dict(app: App) -> dict[str, Any]:
    return answer(app, [add(app, "http://good.example.com/", "a zebra")]).to_dict()


@pytest.mark.parametrize(
    "spoil",
    [
        lambda d: d.pop("coverage"),
        lambda d: d.update(extra=1),
        lambda d: d.update(window={"from": "2005"}),
        lambda d: d.update(window={"from": "2005-13", "to": None}),
        lambda d: d.update(window={"from": "2006", "to": "2005"}),
        lambda d: d.update(mode="public"),
        lambda d: d.update(opening="Some other sentence."),
        lambda d: d.update(period="not a list"),
        lambda d: d.update(notes=[1]),
        lambda d: d.update(coverage=[]),
        lambda d: d.update(question=None),
        lambda d: d["period"][0].update(label="P9"),
        lambda d: d["period"][0].update(n=0),
        lambda d: d["period"][0].update(n=True),
        lambda d: d["period"][0].update(start=None),
        lambda d: d["period"][0].update(start=5, end=2),
        lambda d: d["period"][0].update(start=-1),
        lambda d: d["period"][0].update(text="", end=d["period"][0]["start"]),
        lambda d: d["period"][0].update(text=" \n ", end=d["period"][0]["start"] + 3),
        lambda d: d["period"][0].update(page_id="1"),
        lambda d: d["period"][0].update(voice_basis="guess"),
        lambda d: d["period"][0].update(date_basis="vibes"),
        lambda d: d["period"][0].update(url=""),
        lambda d: d["period"][0].update(colour="red"),
        lambda d: d["period"][0].pop("hit_id"),
        lambda d: d["period"].append("quote"),
    ],
)
def test_from_dict_refuses_a_bad_shape(app: App, spoil: Any) -> None:
    data = _good_dict(app)
    assert Answer.from_dict(data)  # control
    spoil(data)
    with pytest.raises(ValueError):
        Answer.from_dict(data)


def test_from_dict_refuses_what_is_not_a_mapping() -> None:
    for bad in (None, "answer", [1, 2]):
        with pytest.raises(ValueError):
            Answer.from_dict(bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Quote.from_dict("quote")  # type: ignore[arg-type]


def test_a_quote_may_leave_out_its_note(app: App) -> None:
    data = _good_dict(app)["period"][0]
    del data["note"]
    assert Quote.from_dict(data).note == ""


# ------------------------------------------------------------------ rendering


def test_render_text_writes_every_citation_and_ends_with_the_coverage(
    app: App, clock: FakeClock
) -> None:
    first = add(app, "http://one.example.com/", "the\n\nzebra   crossing")
    second = add(app, "http://two.example.org/", "zebra again", dateline=None)
    later = add(app, "http://three.example.net/", "zebra later",
                capture_ts="2011-01-01T00:00:00Z")  # fmt: skip
    outside = add(app, "http://four.example.net/", "zebra", capture_ts="2001-01-01T00:00:00Z")
    result = answer(app, [first, second, later, outside], "zebra crossing", mode="local")
    text = result.render_text()
    assert text.endswith(render_coverage(result.coverage))
    blocks = text.split("\n\n")
    assert blocks[0].splitlines()[0] == PERIOD_HEADING  # two pages: no opening
    assert blocks[0].splitlines()[1] == (
        '[1] "the zebra crossing" (one.example.com, dated 2005-05-10 (dateline), '
        "captured 2005-06-01T00:00:00Z, P1) https://web.archive.org/web/2005/http://one.example.com/"
    )
    assert '[2] "zebra again" (two.example.org, undated (capture), captured' in blocks[0]
    assert blocks[1].splitlines()[0] == LATER_HEADING
    assert blocks[1].splitlines()[1].startswith('[3] "zebra later" (three.example.net, dated')
    assert blocks[2] == "1 result outside the period was not quoted"
    clock.advance(40 * DAY)
    shared = answer(app, [first], "zebra")
    lines = shared.render_text().split("\n\n")
    assert lines[0] == NO_PERIOD_EVIDENCE
    assert lines[1].splitlines()[1] == (
        "[1] (one.example.com, dated 2005-05-10 (dateline), captured 2005-06-01T00:00:00Z, P1) "
        f"https://web.archive.org/web/2005/http://one.example.com/ [{POINTER_NOTE}]"
    )


def test_render_text_of_an_empty_answer_and_of_missing_fields() -> None:
    quote = Quote(n=1, hit_id="h", page_id=1, url="http://x.example.com/", text="zebra", start=0,
                  end=5, label="P2", voice="", voice_basis="voice_key", dateline=None,
                  capture_ts=None, date_basis="unknown", replay_url=None)  # fmt: skip
    made = Answer(question="zebra", window={"from": "2005", "to": None}, mode="shared",
                  opening=None, period=[quote], later_copies=[], notes=[], coverage={})  # fmt: skip
    assert made.render_text().splitlines()[1] == (
        '[1] "zebra" (unknown voice, undated (unknown), captured unknown, P2) http://x.example.com/'
    )
    empty = Answer(question="zebra", window={"from": "2005", "to": None}, mode="shared",
                   opening=NO_PERIOD_EVIDENCE, period=[], later_copies=[], notes=[],
                   coverage={})  # fmt: skip
    assert empty.render_text() == NO_PERIOD_EVIDENCE + "\n\n" + render_coverage({})


# -------------------------------------------------------------------- helpers


def test_query_terms() -> None:
    assert query_terms("Zebra crossings, ZEBRA! of a ﬁle") == ["zebra", "crossings", "file"]
    assert query_terms(" ".join(f"word{i}" for i in range(20))) == [f"word{i}" for i in range(10)]
    assert query_terms("a b c") == []


def test_quote_spans_cuts_whole_words_around_the_match() -> None:
    text = "one two three zebra five six seven"
    assert quote_spans(text, ["zebra"], 3, 1) == [(text.index("three"), text.index(" five") + 5)]
    assert quote_spans(text, ["zebra"], 1, 1) == [(14, 19)]
    assert quote_spans(text, ["one"], 3, 1) == [(0, len("one two three"))]
    assert quote_spans(text, ["seven"], 2, 1) == [(text.index("six"), len(text))]
    assert quote_spans(text, ["unicorn"], 3, 1) == []
    assert quote_spans(text, [], 3, 1) == []
    assert quote_spans("", ["zebra"], 3, 1) == []
    assert quote_spans("zebra zebra zebra", ["zebra"], 1, 5) == [(0, 5), (6, 11), (12, 17)]
    with pytest.raises(ValueError):
        quote_spans(text, ["zebra"], 0, 1)
    with pytest.raises(ValueError):
        quote_spans(text, ["zebra"], 3, 0)


def test_word_ceiling_and_quotes_per_result(cfg: Config) -> None:
    assert word_ceiling(cfg, "shared", 1000) == 25
    assert word_ceiling(cfg, "shared", 100) == 10
    assert word_ceiling(cfg, "shared", 5) == 1
    assert word_ceiling(cfg, "shared", 0) == 1
    assert word_ceiling(cfg, "local", 5) == LOCAL_QUOTE_WORDS
    assert quotes_per_result(cfg, "shared") == 1 and quotes_per_result(cfg, "local") == 3
    for bad in (("public", 10), ("shared", -1), ("shared", 1.5)):
        with pytest.raises(ValueError):
            word_ceiling(cfg, *bad)  # type: ignore[arg-type]


def test_voice_group_and_opening_for() -> None:
    base = Quote(n=1, hit_id="h", page_id=1, url="http://www.x.example.com/a", text="z", start=0,
                 end=1, label="P1", voice="x.example.com", voice_basis="voice_key",
                 dateline=None, capture_ts=None, date_basis="unknown", replay_url=None)  # fmt: skip
    assert voice_group(base) == "x.example.com"
    # The voice is read again from the address; a claimed voice is never trusted.
    assert voice_group(replace(base, voice="")) == "x.example.com"
    assert voice_group(replace(base, voice="elsewhere.example.org")) == "x.example.com"
    assert voice_group(replace(base, url="not an address")) == "url:not an address"
    other = replace(base, page_id=2)
    pointer = replace(base, page_id=3, text=None, start=None, end=None)
    assert opening_for([base, replace(base, n=2)]) == NO_PERIOD_EVIDENCE
    assert opening_for([base, pointer]) == NO_PERIOD_EVIDENCE
    assert opening_for([base, other]) is None
    with pytest.raises(ValueError):
        opening_for(["quote"])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        voice_group("quote")  # type: ignore[arg-type]
