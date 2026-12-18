"""The citation check (pastsearch/citecheck.py): every rule fails alone, nothing is ever repaired."""

from __future__ import annotations

import copy
import json
import random
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any

import httpx
import pytest

from pastsearch import answer_extractive as ae
from pastsearch.answer_extractive import (
    NO_PERIOD_EVIDENCE,
    Answer,
    count_words,
    extractive_answer,
    word_ceiling,
)
from pastsearch.app import App
from pastsearch.citecheck import (
    ANSWER_RULES,
    MESSAGES,
    QUOTE_RULES,
    RULES,
    Issue,
    ValidationReport,
    validate,
)
from pastsearch.config import Config
from pastsearch.extract import decode_html, extract
from pastsearch.lanes import Window
from pastsearch.models import Hit, Page
from tests.helpers import FakeClock

FIXTURES = Path(__file__).parent / "fixtures"
QUESTION = "zebra crossings"

# (fixture, address, capture time, source): three pages dated in 2005 and captured in
# 2005 (P1 for the window 2005), and one dated 2005 but held only as a 2011 copy (P3).
PAGES = (
    ("answer_council_2005.html", "http://www.example.com/roads/zebra.html",
     "2005-06-01T00:00:00Z", "wayback"),
    ("answer_blog_2005.html", "http://walker.example.org/2005/08/crossings.html",
     "2005-08-20T00:00:00Z", "wayback"),
    ("answer_forum_2005.html", "http://forum.example.net/thread/42",
     "2005-12-01T00:00:00Z", "bulk"),
    ("answer_guide_2005.html", "http://guide.example.net/crossings",
     "2011-04-01T00:00:00Z", "wayback"),
)  # fmt: skip


class NoNetwork:
    """A transport that fails the test on any request at all."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        raise AssertionError(f"the citation check sent a request to {request.url.host}")


@pytest.fixture
def transport() -> NoNetwork:
    return NoNetwork()


@pytest.fixture
def app(
    cfg: Config, clock: FakeClock, transport: NoNetwork, monkeypatch: pytest.MonkeyPatch
) -> Iterator[App]:
    made = App(
        cfg, httpx.MockTransport(transport), clock=clock, sleep=clock.sleep, wall_clock=clock
    )

    def keep_order(lane_results: Mapping[str, Sequence[Hit]], window: Window) -> list[Hit]:
        return list(lane_results["local"])  # the stand-in for pastsearch.rank

    monkeypatch.setattr(ae, "_rank", keep_order)
    try:
        yield made
    finally:
        made.close()
    assert transport.requests == []  # validation and the answer never reach the network


@pytest.fixture
def pages(app: App) -> dict[str, int]:
    """The answer fixtures, extracted and stored as their archives served them."""
    ids: dict[str, int] = {}
    for name, url, capture_ts, source in PAGES:
        raw = (FIXTURES / name).read_bytes()
        ex = extract(decode_html(raw, "text/html; charset=utf-8"), url, capture_ts)
        page = Page(url=url, host="", title=ex.title, source=source, capture_ts=capture_ts,
                    dateline=ex.dateline,
                    replay_url=f"https://web.archive.org/web/{capture_ts[:4]}/{url}")  # fmt: skip
        page_id, created = app.store.add_page(
            page, ex.text, raw=raw, http_headers=[("Content-Type", "text/html")],
            outlinks=ex.outlinks,
        )  # fmt: skip
        assert created
        ids[name] = page_id
    return ids


def build(app: App, mode: str = "shared") -> Answer:
    return extractive_answer(app, QUESTION, "2005", "2005", mode)


def rules(report: ValidationReport) -> list[tuple[str, int | None]]:
    return [(issue.rule, issue.n) for issue in report.errors]


@pytest.fixture
def shared(app: App, pages: dict[str, int]) -> dict[str, Any]:
    """A shared-mode answer from the fixtures, as a dict: quotes 1-3 period (P1), 4 later (P3)."""
    data = build(app).to_dict()
    assert [q["label"] for q in data["period"]] == ["P1", "P1", "P1"]
    assert [q["label"] for q in data["later_copies"]] == ["P3"]
    assert data["opening"] is None
    return data


# ------------------------------------------------------------ answers that pass


def test_an_answer_built_from_the_fixtures_validates_in_both_modes(
    app: App, pages: dict[str, int]
) -> None:
    for mode in ("shared", "local"):
        made = build(app, mode)
        assert made.period and made.later_copies
        assert {q.page_id for q in made.period} == {
            pages[name] for name in ("answer_council_2005.html", "answer_blog_2005.html",
                                     "answer_forum_2005.html")
        }  # fmt: skip
        report = validate(made, app, mode)
        assert report.ok and report.errors == [] and report.dropped == []
        assert validate(made.to_dict(), app, mode) == report
        assert validate(json.loads(json.dumps(made.to_dict())), app, mode).ok
    local = build(app, "local")
    assert any(len(q.text or "") > 0 and len((q.text or "").split()) > 25 for q in local.period)
    assert len(local.period) > 3  # several quotes per page in local mode


def test_a_local_answer_is_over_the_ceilings_in_shared_mode(
    app: App, pages: dict[str, int]
) -> None:
    report = validate(build(app, "local"), app, "shared")
    assert not report.ok
    assert {rule for rule, _ in rules(report)} <= {"over_ceiling", "opening"}
    assert ("over_ceiling", 1) in rules(report)


def test_validation_makes_no_change_to_the_answer(shared: dict[str, Any], app: App) -> None:
    before = copy.deepcopy(shared)
    shared["period"][0]["text"] = shared["period"][0]["text"].upper()
    spoiled = copy.deepcopy(shared)
    validate(shared, app, "shared")
    assert shared == spoiled and shared != before


WORDS = ("zebra", "Zebra", "crossing", "crossings,", "road", "stripes", "beacon", "the", "a",
         "park", "gate", "rain", "van", "school")  # fmt: skip
# Few voices (www.example.com and example.com are one), so shared answers meet the voice ceiling.
HOSTS = ("www.example.com", "example.com", "blog.example.org", "forum.example.net")


def test_random_answers_always_validate_in_their_own_mode(app: App, clock: FakeClock) -> None:
    rng = random.Random(19990101)
    quoted = pointers = later = 0
    for case in range(60):
        hits = []
        for i in range(rng.randint(1, 14)):
            capture = date(rng.randint(2003, 2012), rng.randint(1, 12), rng.randint(1, 28))
            dateline = None if rng.random() < 0.3 else capture - timedelta(days=rng.randint(0, 900))
            url = f"http://{rng.choice(HOSTS)}/{case}/{i}.html"
            text = " ".join(rng.choice(WORDS) for _ in range(rng.randint(3, 300)))
            page = Page(url=url, host="", title="t", source=rng.choice(("wayback", "bulk")),
                        capture_ts=f"{capture.isoformat()}T00:00:00Z",
                        dateline=None if dateline is None else dateline.isoformat())  # fmt: skip
            page_id, _ = app.store.add_page(page, text)
            stored = app.store.get_page(page_id)
            assert stored is not None
            hits.append(Hit(page=stored, lane="local", extra={"page_id": page_id}))
        if rng.random() < 0.3:
            clock.advance(rng.randint(1, 60) * 86400.0)  # some stored copies become stale
        start = rng.randint(2003, 2008)
        window = (str(start), str(start + rng.randint(0, 2)))
        mode = rng.choice(("shared", "local"))
        question = " ".join(rng.sample(("zebra", "crossings", "beacon", "park", "unicorn"), 2))
        made = extractive_answer(app, question, *window, mode, hits=hits)
        report = validate(made, app, mode)
        assert report.ok, (case, report.errors)
        assert validate(made.to_dict(), app, mode).ok
        everything = [*made.period, *made.later_copies]
        quoted += sum(1 for q in everything if q.text is not None)
        pointers += sum(1 for q in everything if q.text is None)
        later += len(made.later_copies)
    assert quoted > 60 and pointers > 0 and later > 0  # the property ran on real answers


# ------------------------------------------------------- each rule, broken alone


def test_unknown_page_another_address(shared: dict[str, Any], app: App) -> None:
    assert validate(shared, app, "shared").ok  # control
    shared["period"][0]["url"] = "http://www.example.com/roads/another.html"
    report = validate(shared, app, "shared")
    assert rules(report) == [("unknown_page", 1)] and report.dropped == [1]


def test_unknown_page_no_such_row(shared: dict[str, Any], app: App) -> None:
    shared["later_copies"][0].update(page_id=999999, text=None, start=None, end=None)
    report = validate(shared, app, "shared")
    assert rules(report) == [("unknown_page", 4)] and report.dropped == [4]


@pytest.mark.parametrize(
    "spoil",
    [
        pytest.param(lambda q: q.update(text=q["text"][:-1] + "X"), id="one-letter"),
        pytest.param(lambda q: q.update(text=q["text"].upper()), id="case"),
        pytest.param(lambda q: q.update(text=q["text"].replace(" ", "  ", 1)), id="space"),
        pytest.param(lambda q: q.update(start=q["start"] + 1, end=q["end"] + 1), id="shifted"),
        pytest.param(lambda q: q.update(end=q["end"] - 1), id="short-span"),
    ],
)
def test_not_exact_a_near_miss_is_dropped_not_snapped(
    shared: dict[str, Any], app: App, spoil: Any
) -> None:
    spoil(shared["period"][1])
    report = validate(shared, app, "shared")
    assert rules(report) == [("not_exact", 2)] and report.dropped == [2]


def test_excluded(shared: dict[str, Any], app: App) -> None:
    app.exclusions.add(shared["period"][2]["url"], reason="owner_request")
    report = validate(shared, app, "shared")
    assert rules(report) == [("excluded", 3)] and report.dropped == [3]
    assert not validate(shared, app, "local").ok  # an exclusion holds in every mode


def test_excluded_only_inside_its_time_range(shared: dict[str, Any], app: App) -> None:
    app.exclusions.add(shared["period"][2]["url"], "2009", "2010", reason="legal")
    assert validate(shared, app, "shared").ok  # the capture lies outside the range
    app.exclusions.add(shared["period"][2]["url"], "2005", "2005", reason="legal")
    assert rules(validate(shared, app, "shared")) == [("excluded", 3)]


def test_an_unreadable_address_counts_as_excluded(shared: dict[str, Any], app: App) -> None:
    shared["period"][0]["url"] = "not an address"
    assert [rule for rule, _ in rules(validate(shared, app, "shared"))] == [
        "unknown_page",
        "excluded",
    ]


def test_licence(shared: dict[str, Any], app: App, pages: dict[str, int]) -> None:
    sources = {sid: dict(entry) for sid, entry in app.sources.items()}
    sources["bulk"]["serve_shared"] = False
    app.sources = MappingProxyType(sources)  # type: ignore[misc]
    forum = next(
        q["n"] for q in shared["period"] if q["page_id"] == pages["answer_forum_2005.html"]
    )
    report = validate(shared, app, "shared")
    assert rules(report) == [("licence", forum)] and report.dropped == [forum]
    assert validate(shared, app, "local").ok  # the operator's own answers are not gated


def test_label_mismatch(shared: dict[str, Any], app: App) -> None:
    shared["period"][0]["label"] = "P2"
    report = validate(shared, app, "shared")
    assert rules(report) == [("label_mismatch", 1)] and report.dropped == [1]


def test_label_mismatch_against_the_answer_window(shared: dict[str, Any], app: App) -> None:
    shared["window"] = {"from": "2005-06-01", "to": "2005-12-31"}  # the council page: E, not P1
    report = validate(shared, app, "shared")
    assert ("label_mismatch", 1) in rules(report)


def test_wrong_section_p3_moved_into_period(shared: dict[str, Any], app: App) -> None:
    shared["period"].append(shared["later_copies"].pop())
    report = validate(shared, app, "shared")
    assert rules(report) == [("wrong_section", 4)] and report.dropped == [4]


def test_wrong_section_p1_moved_into_later_copies(shared: dict[str, Any], app: App) -> None:
    shared["later_copies"].insert(0, shared["period"].pop())
    report = validate(shared, app, "shared")
    assert rules(report) == [("wrong_section", 3)] and report.dropped == [3]


def test_over_ceiling_too_many_words(shared: dict[str, Any], app: App) -> None:
    quote = shared["period"][0]
    stored = app.store.get_text(quote["page_id"])
    starts = [m.start() for m in re.finditer(r"\S+", stored)]
    ends = [m.end() for m in re.finditer(r"\S+", stored)]
    first = starts.index(quote["start"])
    quote.update(end=ends[first + 19], text=stored[quote["start"] : ends[first + 19]])
    assert count_words(quote["text"]) == 20 > word_ceiling(app.cfg, "shared", count_words(stored))
    report = validate(shared, app, "shared")
    assert rules(report) == [("over_ceiling", 1)] and report.dropped == [1]
    assert validate(shared, app, "local").ok  # local mode has no ceilings


def _two_quotes_per_page(app: App) -> None:
    """Let the answer builder take two quotes from a page, which no configuration may ask for.

    ``Config`` refuses ``quotes_per_result`` above 1, so the value is set on
    the object in memory: the tests below need an answer that breaks the
    ceiling, to see the validator catch it.
    """
    app.cfg = replace(app.cfg)
    app.cfg.quotes_per_result = 2


def test_over_ceiling_too_many_quotes_per_page(app: App, pages: dict[str, int]) -> None:
    _two_quotes_per_page(app)
    made = build(app)
    assert len(made.period) == 6 and validate(made, app, "shared").ok
    app.cfg = replace(app.cfg, quotes_per_result=1)
    report = validate(made, app, "shared")
    assert rules(report) == [
        ("over_ceiling", 2), ("over_ceiling", 4), ("over_ceiling", 6), ("over_ceiling", 8),
    ]  # fmt: skip
    assert report.dropped == [2, 4, 6, 8]


def test_over_ceiling_too_many_quotes_per_voice(app: App, pages: dict[str, int]) -> None:
    _two_quotes_per_page(app)
    made = build(app)
    app.cfg.quotes_per_voice = 1
    report = validate(made, app, "shared")
    assert rules(report) == [
        ("over_ceiling", 2), ("over_ceiling", 4), ("over_ceiling", 6), ("over_ceiling", 8),
    ]  # fmt: skip
    assert validate(made, app, "local").ok


def test_over_ceiling_counts_the_voice_of_the_address_not_the_claimed_one(
    app: App, pages: dict[str, int]
) -> None:
    _two_quotes_per_page(app)
    made = build(app).to_dict()
    for n, quote in enumerate((*made["period"], *made["later_copies"])):
        quote["voice"] = f"invented{n}.example.org"  # every quote claims a voice of its own
    assert validate(made, app, "shared").ok  # control: within the default 3 per voice
    app.cfg.quotes_per_voice = 1
    report = validate(made, app, "shared")
    assert rules(report) == [
        ("over_ceiling", 2), ("over_ceiling", 4), ("over_ceiling", 6), ("over_ceiling", 8),
    ]  # fmt: skip


def test_opening_claimed_when_there_is_evidence(shared: dict[str, Any], app: App) -> None:
    shared["opening"] = NO_PERIOD_EVIDENCE
    report = validate(shared, app, "shared")
    assert rules(report) == [("opening", None)] and report.dropped == []


def test_opening_missing_when_there_is_too_little(app: App, pages: dict[str, int]) -> None:
    hit_page = app.store.get_page(pages["answer_forum_2005.html"])
    assert hit_page is not None
    hit = Hit(page=hit_page, lane="local", extra={"page_id": pages["answer_forum_2005.html"]})
    made = extractive_answer(app, QUESTION, "2005", "2005", "shared", hits=[hit]).to_dict()
    assert made["opening"] == NO_PERIOD_EVIDENCE and validate(made, app, "shared").ok
    made["opening"] = None
    assert rules(validate(made, app, "shared")) == [("opening", None)]


def test_the_opening_counts_only_quotes_that_survive(app: App, pages: dict[str, int]) -> None:
    hits = []
    for name in ("answer_council_2005.html", "answer_blog_2005.html"):
        page = app.store.get_page(pages[name])
        assert page is not None
        hits.append(Hit(page=page, lane="local", extra={"page_id": pages[name]}))
    made = extractive_answer(app, QUESTION, "2005", "2005", "shared", hits=hits).to_dict()
    assert made["opening"] is None and validate(made, app, "shared").ok
    made["period"][1]["text"] = made["period"][1]["text"].upper()
    assert rules(validate(made, app, "shared")) == [("not_exact", 2), ("opening", None)]


def test_numbering(shared: dict[str, Any], app: App) -> None:
    shared["period"][0]["n"], shared["period"][1]["n"] = 2, 1
    report = validate(shared, app, "shared")
    assert rules(report) == [("numbering", None)] and report.dropped == []
    shared["period"][0]["n"], shared["period"][1]["n"] = 1, 2
    assert validate(shared, app, "shared").ok  # control
    for q in (*shared["period"], *shared["later_copies"]):
        q["n"] += 1  # 2..5: in order, but not from 1
    assert rules(validate(shared, app, "shared")) == [("numbering", None)]


# ------------------------------------------------------------- many failures


def test_every_failure_is_reported_in_answer_order(shared: dict[str, Any], app: App) -> None:
    shared["period"][0]["label"] = "B"  # label_mismatch and wrong_section on one quote
    shared["period"][2]["text"] = shared["period"][2]["text"].lower() + "!"
    shared["later_copies"][0]["url"] = "http://guide.example.net/other"
    shared["later_copies"][0]["n"] = 9
    report = validate(shared, app, "shared")
    assert rules(report) == [
        ("label_mismatch", 1),
        ("wrong_section", 1),
        ("not_exact", 3),
        ("unknown_page", 9),
        ("opening", None),
        ("numbering", None),
    ]
    assert report.dropped == [1, 3, 9] and not report.ok


def test_messages_are_fixed_and_hold_no_url_or_page_text(shared: dict[str, Any], app: App) -> None:
    quoted = shared["period"][1]["text"]
    shared["period"][1]["text"] = quoted[:-1] + "#"
    shared["period"][0]["url"] = "http://www.example.com/roads/secret.html"
    report = validate(shared, app, "shared")
    assert report.errors
    for issue in report.errors:
        assert issue.message == MESSAGES[issue.rule]
        assert "http" not in issue.message and quoted[:20] not in issue.message
        assert "zebra" not in issue.message.lower()
    data = report.to_dict()
    assert list(data) == ["ok", "errors", "dropped"]
    assert data["errors"][0] == {
        "rule": "unknown_page",
        "n": 1,
        "message": MESSAGES["unknown_page"],
    }
    assert json.loads(json.dumps(data)) == data


# ------------------------------------------------------------- shapes and types


def test_rule_lists() -> None:
    assert RULES == (
        "unknown_page", "not_exact", "excluded", "licence", "label_mismatch", "wrong_section",
        "over_ceiling", "opening", "numbering",
    )  # fmt: skip
    assert QUOTE_RULES + ANSWER_RULES == RULES
    assert set(MESSAGES) == set(RULES)


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "an answer",
        [],
        {"question": "zebra"},
        {"question": "q", "window": {"from": None, "to": None}, "mode": "shared",
         "opening": None, "period": [{"n": 1}], "later_copies": [], "notes": [],
         "coverage": {}},
    ],
)  # fmt: skip
def test_a_shape_that_cannot_be_read_raises(app: App, bad: Any) -> None:
    with pytest.raises(ValueError):
        validate(bad, app, "shared")


@pytest.mark.parametrize("blank", ["", "   ", "\n\t"])
def test_a_quote_of_no_words_is_refused_as_a_shape(
    shared: dict[str, Any], app: App, blank: str
) -> None:
    # An empty slice is "exact" anywhere; it must not count as a page of evidence.
    for quote in shared["period"]:
        quote.update(text=blank, end=quote["start"] + len(blank))
    with pytest.raises(ValueError):
        validate(shared, app, "shared")


def test_a_bad_mode_raises(shared: dict[str, Any], app: App) -> None:
    with pytest.raises(ValueError):
        validate(shared, app, "public")


def test_issue_and_report_check_their_values() -> None:
    assert Issue("opening", None, "x").to_dict() == {"rule": "opening", "n": None, "message": "x"}
    for args in (("guess", 1, "x"), ("opening", True, "x"), ("opening", "1", "x"),
                 ("opening", None, 3)):  # fmt: skip
        with pytest.raises(ValueError):
            Issue(*args)  # type: ignore[arg-type]
    issue = Issue("numbering", None, MESSAGES["numbering"])
    assert ValidationReport(True, [], []).ok
    with pytest.raises(ValueError):
        ValidationReport(True, [issue], [])
    with pytest.raises(ValueError):
        ValidationReport(False, [], [])
    with pytest.raises(ValueError):
        ValidationReport(False, ["issue"], [])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        ValidationReport(False, [issue], ["1"])  # type: ignore[list-item]
    errors = [issue]
    report = ValidationReport(False, errors, [])
    errors.clear()
    assert report.errors == [issue]  # copied
