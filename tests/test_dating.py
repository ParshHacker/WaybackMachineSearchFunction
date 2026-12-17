"""Tests for pastsearch.dating: the period labels and evidence intervals (DESIGN.md section 2, invariants 2 and 3)."""

from __future__ import annotations

import dataclasses
import random
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from pastsearch.dating import (
    INTERVAL_BASES,
    PERIOD_EVIDENCE,
    PERIOD_ORDER,
    Interval,
    interval_for,
    is_period_evidence,
    label_text,
    period_label,
    weakest,
)
from pastsearch.models import Page
from pastsearch.util import in_window, parse_date


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


# ------------------------------------------------------------------ constants


def test_the_label_set_and_its_order() -> None:
    assert PERIOD_ORDER == ("P1", "P2", "E", "P3", "B", "L", "U")
    assert PERIOD_EVIDENCE == ("P1", "P2", "E")
    assert INTERVAL_BASES == (
        "dateline",
        "capture",
        "bookmark",
        "listing",
        "citation",
        "post",
        "url_date",
        "unknown",
    )


def test_the_vocabulary_agrees_with_models() -> None:
    # models.py may repeat the labels and the human-signal bases; they must not drift apart.
    from pastsearch import models

    if hasattr(models, "PERIOD_LABELS"):
        assert tuple(models.PERIOD_LABELS) == PERIOD_ORDER
    if hasattr(models, "PERIOD_EVIDENCE_LABELS"):
        assert tuple(models.PERIOD_EVIDENCE_LABELS) == PERIOD_EVIDENCE
    for basis in getattr(models, "EVIDENCE_BASES", ()):
        assert basis in INTERVAL_BASES
        assert interval_for({"evidence_date": "2007-02-03", "evidence_basis": basis}).basis == basis


# ------------------------------------------------------- the table (invariant 3)

# The window is the whole of 2009, written as two partial bounds.
WINDOW = ("2009", "2009")

CAPTURES = {
    "before": "20080615120000",
    "in": "20090615120000",
    "after": "20140615120000",
}
DATELINES = {
    "none": None,
    "before": "2008-03-01",
    "in": "2009-03-01",
    "after": "2011-03-01",
}

# DESIGN.md section 2, invariant 3, copied cell by cell. The "U (first rule)"
# cells are U because the dateline is later than the capture.
TABLE = {
    ("before", "none"): "B",
    ("before", "before"): "B",
    ("before", "in"): "U",
    ("before", "after"): "U",
    ("in", "none"): "P2",
    ("in", "before"): "E",
    ("in", "in"): "P1",
    ("in", "after"): "U",
    ("after", "none"): "L",
    ("after", "before"): "L",
    ("after", "in"): "P3",
    ("after", "after"): "L",
}


def test_the_table_covers_every_cell() -> None:
    assert set(TABLE) == {(c, d) for c in CAPTURES for d in DATELINES}


@pytest.mark.parametrize(("capture", "dateline"), sorted(TABLE))
def test_the_exhaustive_table(capture: str, dateline: str) -> None:
    got = period_label(DATELINES[dateline], CAPTURES[capture], *WINDOW)
    assert got == TABLE[(capture, dateline)]


@pytest.mark.parametrize(
    ("dateline", "capture", "expected"),
    [
        # The same cells, the dates given as objects, numbers and other text forms.
        (date(2009, 3, 1), datetime(2009, 6, 15, 12, 0, tzinfo=UTC), "P1"),
        (None, datetime(2009, 6, 15, 12, 0), "P2"),  # a naive datetime is UTC
        (20080301, 20090615120000, "E"),
        ("2009-03-01", "2014-06-15T12:00:00Z", "P3"),
        (None, "2008-06-15T12:00:00+02:00", "B"),
        ("2008-03-01", "20140615", "L"),
        ("2011-03-01", 20090615120000, "U"),
    ],
)
def test_the_table_reads_every_date_form(dateline: object, capture: object, expected: str) -> None:
    assert period_label(dateline, capture, *WINDOW) == expected


# ------------------------------------------------- first rule: conflict -> U


def test_a_dateline_later_than_the_capture_day_is_u() -> None:
    # Both are in the window, so without the first rule this would be P1.
    assert period_label("2009-06-16", "20090615235959", *WINDOW) == "U"
    assert period_label("2009-07", "20090615120000", *WINDOW) == "U"
    assert period_label("2010", "20090615120000", None, None) == "U"


def test_a_dateline_is_compared_by_day() -> None:
    # Written on the day of the capture: a date-only dateline is no conflict.
    assert period_label("2009-06-15", "20090615000001", *WINDOW) == "P1"
    # A time with no zone could be in any zone, so it is read by its day too.
    assert period_label("2009-06-15T23:00:00", "20090615010000", *WINDOW) == "P1"
    # A zoned instant is compared as an instant (Fable review truth-18): written
    # 22 hours after the copy was made is U, written before it is P1.
    assert period_label("2009-06-15T23:00:00Z", "20090615010000", *WINDOW) == "U"
    assert period_label("2009-06-15T00:30:00Z", "20090615010000", *WINDOW) == "P1"
    # 2009-06-16T01:00+05:00 is 2009-06-15T20:00 UTC: after a 01:00 copy, before a 21:00 one.
    assert period_label("2009-06-16T01:00:00+05:00", "20090615010000", *WINDOW) == "U"
    assert period_label("2009-06-16T01:00:00+05:00", "20090615210000", *WINDOW) == "P1"
    # A partial dateline that starts on or before the capture's day is no conflict.
    assert period_label("2009-06", "20090601000000", *WINDOW) == "P1"


# ------------------------------------------------------------- unreadable -> U

UNREADABLE = ["soon", "2009-13-01", "2009-02-30", "20091301", "123", 3.5, True, b"2009", ["2009"]]


@pytest.mark.parametrize("bad", UNREADABLE)
def test_an_unreadable_dateline_is_u(bad: object) -> None:
    assert period_label(bad, "20090615120000", *WINDOW) == "U"


@pytest.mark.parametrize("bad", UNREADABLE)
def test_an_unreadable_capture_is_u(bad: object) -> None:
    assert period_label(None, bad, *WINDOW) == "U"
    assert period_label("2009-03-01", bad, *WINDOW) == "U"


def test_a_blank_dateline_counts_as_none() -> None:
    assert period_label("", "20090615120000", *WINDOW) == "P2"
    assert period_label("   ", "20090615120000", *WINDOW) == "P2"


@pytest.mark.parametrize("dateline", list(DATELINES.values()))
@pytest.mark.parametrize("missing", [None, "", "  "])
def test_a_missing_capture_is_u(dateline: str | None, missing: str | None) -> None:
    # The design's table has no row for a missing capture; the weakest label is used.
    assert period_label(dateline, missing, *WINDOW) == "U"


# --------------------------------------------------- a later capture is never evidence


def test_a_later_capture_is_never_period_evidence() -> None:
    datelines = [None, "1990", "2005-01-01", "2008-12-31", "2009", "2009-01-01", "2009-12-31"]
    datelines += ["2010-01-01", "2013-05", "2014-06-15"]
    captures = ["20100101000000", "2010", "201001", "20140615120000", date(2014, 6, 15)]
    for dateline in datelines:
        for capture in captures:
            label = period_label(dateline, capture, *WINDOW)
            assert label in ("P3", "L", "U"), (dateline, capture, label)
            assert not is_period_evidence(label)


def test_an_in_window_dateline_with_a_later_capture_is_p3_never_p1() -> None:
    assert period_label("2009-12-31", "20100101000000", *WINDOW) == "P3"


# --------------------------------------------------------- inclusive bounds


@pytest.mark.parametrize(
    ("capture", "expected"),
    [
        ("2008-12-31T23:59:59Z", "B"),
        ("2009-01-01T00:00:00Z", "P2"),
        ("2009-12-31T23:59:59Z", "P2"),
        ("2010-01-01T00:00:00Z", "L"),
    ],
)
def test_bounds_are_inclusive_to_the_second(capture: str, expected: str) -> None:
    assert period_label(None, capture, "2009-01-01T00:00:00Z", "2009-12-31T23:59:59Z") == expected
    # A partial bound means the start or the end of the period it names.
    assert period_label(None, capture, "2009", "2009") == expected
    assert period_label(None, capture, "2009-01-01", "2009-12-31") == expected


def test_a_mid_day_bound_is_exact_to_the_second() -> None:
    window = ("2009-06-01T12:00:00Z", "2009-06-30T12:00:00Z")
    assert period_label(None, "2009-06-01T11:59:59Z", *window) == "B"
    assert period_label(None, "2009-06-01T12:00:00Z", *window) == "P2"
    assert period_label(None, "2009-06-30T12:00:00Z", *window) == "P2"
    assert period_label(None, "2009-06-30T12:00:01Z", *window) == "L"


def test_a_midnight_upper_bound_means_the_whole_day_as_in_util() -> None:
    window = ("2009-06-01", "2009-06-30T00:00:00Z")
    assert period_label(None, "2009-06-30T18:00:00Z", *window) == "P2"
    assert in_window("2009-06-30T18:00:00Z", *window)
    assert period_label(None, "2009-07-01T00:00:00Z", *window) == "L"


def test_a_capture_with_fractions_of_a_second_is_read_to_the_second() -> None:
    assert period_label(None, "2009-12-31T23:59:59.900Z", *WINDOW) == "P2"


def test_a_dateline_on_a_boundary_day() -> None:
    assert period_label("2009-01-01", "2009-01-01T00:00:00Z", *WINDOW) == "P1"
    assert period_label("2008-12-31", "2009-01-01T00:00:00Z", *WINDOW) == "E"
    assert period_label("2009-12-31", "2009-12-31T23:59:59Z", *WINDOW) == "P1"
    assert period_label("2009-12-31", "2010-01-01T00:00:00Z", *WINDOW) == "P3"
    assert period_label("2010-01-01", "2010-01-01T00:00:00Z", *WINDOW) == "L"


# ------------------------------------- a date that straddles a bound takes the weaker label


def test_a_dateline_day_split_by_the_upper_bound() -> None:
    window = ("2009-01-01", "2009-12-31T12:00:00Z")
    # Copied at 10:00, so written before 10:00, so inside the window.
    assert period_label("2009-12-31", "2009-12-31T10:00:00Z", *window) == "P1"
    # Copied at 14:00: written before noon (P3) or after it (L); the weaker is L.
    assert period_label("2009-12-31", "2009-12-31T14:00:00Z", *window) == "L"


def test_a_dateline_day_split_by_the_lower_bound() -> None:
    window = ("2009-06-01T12:00:00Z", "2009-12-31")
    # Written that morning (E) or that afternoon (P1); the weaker is E.
    assert period_label("2009-06-01", "2009-06-01T13:00:00Z", *window) == "E"
    # Copied before the window opened, so written before it too.
    assert period_label("2009-06-01", "2009-06-01T11:00:00Z", *window) == "B"


def test_a_partial_dateline_takes_the_weaker_label() -> None:
    window = ("2009-06", "2009-12")
    # "2009" may be before June (E) or inside the window (P1).
    assert period_label("2009", "2009-08-01T00:00:00Z", *window) == "E"
    # With a later capture it may be before the window (L) or in it (P3).
    assert period_label("2009", "2014-08-01T00:00:00Z", *window) == "L"
    # A whole month inside the window is simply in it.
    assert period_label("2009-07", "2009-08-01T00:00:00Z", *window) == "P1"


def test_a_partial_capture_takes_the_weaker_label() -> None:
    window = ("2009-06-01", "2009-06-30")
    # A capture known only to the year may be before, in or after June.
    assert period_label(None, "2009", *window) == "L"
    # A capture known to the month of June is in the window.
    assert period_label(None, "200906", *window) == "P2"
    assert period_label(None, date(2009, 6, 15), *window) == "P2"


def test_a_partial_capture_is_no_earlier_than_the_dateline() -> None:
    window = ("2009-09-21", "2010")
    # Copied some time in 2009: before the window (B) or in it (P2).
    assert period_label(None, "2009", *window) == "B"
    # Written on 21 September, so copied on or after it: inside the window.
    assert period_label("2009-09-21", "2009", *window) == "P1"
    # Written on 20 September: copied before the window (B) or in it (E).
    assert period_label("2009-09-20", "2009", *window) == "B"


# -------------------------------------------------------------- the window


def test_an_open_window() -> None:
    assert period_label(None, "20090615120000", None, None) == "P2"
    assert period_label("2001-01-01", "20090615120000", None, None) == "P1"
    assert period_label(None, "20090615120000", "", "  ") == "P2"


def test_a_window_open_on_one_side() -> None:
    assert period_label(None, "19990615120000", None, "2009") == "P2"
    assert period_label(None, "20100615120000", None, "2009") == "L"
    assert period_label(None, "20080615120000", "2009", None) == "B"
    assert period_label("1999-01-01", "20200615120000", "2009", None) == "E"


@pytest.mark.parametrize("bad", ["soon", "2009-13", 3.5, ["2009"]])
def test_an_unreadable_window_bound_raises(bad: object) -> None:
    with pytest.raises(ValueError, match="window_from"):
        period_label(None, "20090615120000", bad, "2009")
    with pytest.raises(ValueError, match="window_to"):
        period_label(None, "20090615120000", "2009", bad)


def test_a_window_that_ends_before_it_starts_raises() -> None:
    with pytest.raises(ValueError, match="ends before it starts"):
        period_label(None, "20090615120000", "2010", "2009")
    # A bad window raises even when the page's own dates would give U.
    with pytest.raises(ValueError):
        period_label("soon", None, "2010", "2009")


# ---------------------------------------------------------------- weakest


def test_weakest_of_nothing_is_u() -> None:
    assert weakest([]) == "U"
    assert weakest(iter(())) == "U"


def test_weakest_label_demotes_a_claim() -> None:
    assert weakest(["P1", "P1", "P1"]) == "P1"
    assert weakest(["P1", "P2"]) == "P2"
    assert weakest(["P1", "E", "P2"]) == "E"
    # One later source demotes the whole claim out of the period section.
    assert weakest(["P1", "P1", "P3"]) == "P3"
    assert weakest(["P1", "L", "P2"]) == "L"
    assert weakest(["P1", "U"]) == "U"
    assert weakest(label for label in ("E", "B")) == "B"


def test_weakest_follows_the_period_order_for_every_pair() -> None:
    for i, a in enumerate(PERIOD_ORDER):
        for j, b in enumerate(PERIOD_ORDER):
            assert weakest([a, b]) == PERIOD_ORDER[max(i, j)]


@pytest.mark.parametrize("bad", [["P1", "P4"], ["p1"], [None], [1], "P1"])
def test_weakest_refuses_unknown_labels(bad: object) -> None:
    with pytest.raises(ValueError):
        weakest(bad)  # type: ignore[arg-type]


# ------------------------------------------------------- period evidence


def test_only_p1_p2_and_e_are_period_evidence() -> None:
    assert [label for label in PERIOD_ORDER if is_period_evidence(label)] == ["P1", "P2", "E"]


def test_p3_is_not_period_evidence() -> None:
    assert is_period_evidence("P3") is False


@pytest.mark.parametrize("bad", ["P4", "", "p1", None, 1])
def test_is_period_evidence_refuses_unknown_labels(bad: object) -> None:
    with pytest.raises(ValueError):
        is_period_evidence(bad)  # type: ignore[arg-type]


# ------------------------------------------------------------- label_text


def test_every_label_has_one_short_plain_sentence() -> None:
    texts = [label_text(label) for label in PERIOD_ORDER]
    assert len(set(texts)) == len(texts)
    for text in texts:
        assert text.endswith(".") and text.count(".") == 1
        assert text[0].isupper() and len(text) <= 160
        assert not any(code in text.split() for code in PERIOD_ORDER)


def test_p3_text_says_only_a_later_copy_is_held() -> None:
    text = label_text("P3")
    assert "later" in text and "may have changed" in text


def test_label_texts_never_claim_more_than_the_label() -> None:
    hedges = ("may have changed", "not known", "does not show", "cannot")
    for label in PERIOD_ORDER:
        text = label_text(label)
        if is_period_evidence(label):
            assert not any(hedge in text for hedge in hedges), label
        else:
            assert any(hedge in text for hedge in hedges), label
            assert "existed during the period" not in text, label
    assert "before the period" in label_text("B")
    assert "after the period" in label_text("L")


def test_label_text_with_a_record_names_its_dates() -> None:
    page = Page(
        url="http://example.com/diary/1",
        host="",
        dateline="2009-05-01",
        capture_ts="2014-03-02T10:00:00Z",
    )
    text = label_text("P3", page)
    assert text.startswith(label_text("P3"))
    assert "2009-05-01" in text and "2014-03-02" in text


def test_label_text_names_partial_and_unreadable_dates_honestly() -> None:
    text = label_text("U", {"dateline": "2009", "capture_ts": "soon"})
    assert "2009" in text and "2009-01-01" not in text
    assert "unreadable" in text
    assert "no capture" in label_text("U", {"dateline": "2009-05"}).lower()
    assert "2009-05" in label_text("U", {"dateline": "2009-05"})


def test_a_bookmark_with_a_later_capture_stays_later_with_a_warning() -> None:
    # Invariant 2: a 2006 bookmark plus a 2014 capture does not make the text "from 2006".
    record = {"first_bookmarked": "2006-04-01", "capture_ts": "20140302100000"}
    assert period_label(record.get("dateline"), record["capture_ts"], "2006", "2006") == "L"
    with_dateline = dict(record, dateline="2006-03-15")
    assert period_label(with_dateline["dateline"], record["capture_ts"], "2006", "2006") == "P3"
    interval = interval_for(record)
    assert interval.basis == "capture"
    assert interval.lo == interval.hi == utc(2014, 3, 2, 10, 0, 0)
    text = label_text("L", record)
    assert "2006-04-01" in text and "2014-03-02" in text
    assert "not what it said" in text


@pytest.mark.parametrize(
    ("basis", "phrase"),
    [("bookmark", "bookmarked"), ("listing", "listed"), ("citation", "cited"), ("post", "post")],
)
def test_label_text_explains_other_evidence(basis: str, phrase: str) -> None:
    record = {"evidence_date": "2007-02-03", "evidence_basis": basis, "capture_ts": "2012"}
    text = label_text("L", record)
    assert phrase in text and "2007-02-03" in text
    assert "not what it said" in text


def test_label_text_explains_a_date_in_the_address() -> None:
    text = label_text("U", {"url_date": "2009-05"})
    assert "address" in text and "2009-05" in text and "not a reading of the page" in text


@pytest.mark.parametrize("bad", ["P4", "", None])
def test_label_text_refuses_unknown_labels(bad: object) -> None:
    with pytest.raises(ValueError):
        label_text(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", ["2009", 5, ["2009"]])
def test_label_text_refuses_a_record_that_is_not_one(bad: object) -> None:
    with pytest.raises(ValueError):
        label_text("P1", bad)


# ------------------------------------------------------------------- Interval


def test_interval_is_frozen() -> None:
    interval = Interval(utc(2009, 1, 1), utc(2009, 1, 1, 23, 59, 59), "dateline")
    with pytest.raises(dataclasses.FrozenInstanceError):
        interval.lo = None  # type: ignore[misc]


def test_interval_normalises_to_utc() -> None:
    plus_two = timezone(timedelta(hours=2))
    interval = Interval(
        datetime(2009, 1, 1, 2, 0, tzinfo=plus_two),
        datetime(2009, 1, 1, 2, 0, tzinfo=plus_two),
        "capture",
    )
    assert interval.lo == utc(2009, 1, 1) and interval.lo.tzinfo is UTC


def test_interval_to_dict() -> None:
    interval = Interval(utc(2009, 5, 1), utc(2009, 5, 1, 23, 59, 59), "dateline")
    assert interval.to_dict() == {
        "lo": "2009-05-01T00:00:00Z",
        "hi": "2009-05-01T23:59:59Z",
        "basis": "dateline",
    }
    assert Interval(None, None, "unknown").to_dict() == {"lo": None, "hi": None, "basis": "unknown"}


@pytest.mark.parametrize(
    ("lo", "hi", "basis"),
    [
        (utc(2009, 1, 1), utc(2009, 1, 1), "evidence"),  # not a basis
        (utc(2009, 1, 2), utc(2009, 1, 1), "dateline"),  # ends before it starts
        (datetime(2009, 1, 1), utc(2009, 1, 1), "capture"),  # naive
        ("2009-01-01", utc(2009, 1, 1), "capture"),  # not a datetime
        (utc(2009, 1, 1), utc(2009, 1, 1), "unknown"),  # unknown with a date
        (None, None, "capture"),  # a dated basis with no date
    ],
)
def test_interval_refuses_bad_values(lo: object, hi: object, basis: str) -> None:
    with pytest.raises(ValueError):
        Interval(lo, hi, basis)  # type: ignore[arg-type]


# -------------------------------------------------------------- interval_for


def test_a_dateline_gives_its_day() -> None:
    interval = interval_for({"dateline": "2009-05-01", "capture_ts": "20140302100000"})
    assert interval == Interval(utc(2009, 5, 1), utc(2009, 5, 1, 23, 59, 59), "dateline")


def test_a_dateline_with_a_time_still_gives_its_utc_day() -> None:
    interval = interval_for({"dateline": "2009-05-01T22:30:00-05:00"})
    assert interval == Interval(utc(2009, 5, 2), utc(2009, 5, 2, 23, 59, 59), "dateline")


def test_a_partial_dateline_gives_its_period() -> None:
    assert interval_for({"dateline": "2009-02"}) == Interval(
        utc(2009, 2, 1), utc(2009, 2, 28, 23, 59, 59), "dateline"
    )
    assert interval_for({"dateline": 2009}) == Interval(
        utc(2009, 1, 1), utc(2009, 12, 31, 23, 59, 59), "dateline"
    )


def test_a_capture_gives_the_exact_instant() -> None:
    interval = interval_for({"capture_ts": "20090615123456"})
    assert interval == Interval(
        utc(2009, 6, 15, 12, 34, 56), utc(2009, 6, 15, 12, 34, 56), "capture"
    )
    fraction = interval_for({"capture_ts": "2009-06-15T12:34:56.789Z"})
    assert fraction.lo == fraction.hi == utc(2009, 6, 15, 12, 34, 56)


def test_a_bookmark_gives_its_day() -> None:
    interval = interval_for({"first_bookmarked": "2006-04-01T17:00:00Z"})
    assert interval == Interval(utc(2006, 4, 1), utc(2006, 4, 1, 23, 59, 59), "bookmark")


@pytest.mark.parametrize("basis", ["bookmark", "listing", "citation", "post"])
def test_an_evidence_date_gives_its_day_under_its_basis(basis: str) -> None:
    interval = interval_for({"evidence_date": "2007-02-03T15:00:00Z", "evidence_basis": basis})
    assert interval == Interval(utc(2007, 2, 3), utc(2007, 2, 3, 23, 59, 59), basis)


def test_the_strongest_evidence_basis_wins() -> None:
    record = {
        "first_bookmarked": "2008-01-01",
        "evidence_date": "2004-01-01",
        "evidence_basis": "listing",
    }
    assert interval_for(record).basis == "bookmark"
    record["first_bookmarked"] = None
    assert interval_for(record).basis == "listing"
    record = {"url_date": "2001-01", "evidence_date": "2004-01-01", "evidence_basis": "post"}
    assert interval_for(record).basis == "post"


def test_a_url_date_gives_the_period_the_address_names() -> None:
    interval = interval_for({"url_date": "2009-05"})
    assert interval == Interval(utc(2009, 5, 1), utc(2009, 5, 31, 23, 59, 59), "url_date")


def test_no_dated_signal_gives_unknown() -> None:
    assert interval_for({}) == Interval(None, None, "unknown")
    assert interval_for({"dateline": "", "capture_ts": None}) == Interval(None, None, "unknown")
    assert interval_for({"dateline": "soon", "capture_ts": "never"}) == Interval(
        None, None, "unknown"
    )
    # An evidence date whose meaning is not given is not a dated signal.
    assert interval_for({"evidence_date": "2007-02-03"}) == Interval(None, None, "unknown")


def test_the_strongest_signal_wins_and_is_never_merged() -> None:
    full = {
        "dateline": "2005-01-10",
        "capture_ts": "20140302100000",
        "first_bookmarked": "2006-04-01",
        "evidence_date": "2004-01-01",
        "evidence_basis": "citation",
        "url_date": "2005-01",
    }
    expected = [
        ("dateline", Interval(utc(2005, 1, 10), utc(2005, 1, 10, 23, 59, 59), "dateline")),
        ("capture_ts", Interval(utc(2014, 3, 2, 10), utc(2014, 3, 2, 10), "capture")),
        ("first_bookmarked", Interval(utc(2006, 4, 1), utc(2006, 4, 1, 23, 59, 59), "bookmark")),
        ("evidence_date", Interval(utc(2004, 1, 1), utc(2004, 1, 1, 23, 59, 59), "citation")),
        ("url_date", Interval(utc(2005, 1, 1), utc(2005, 1, 31, 23, 59, 59), "url_date")),
    ]
    record = dict(full)
    for key, interval in expected:
        assert interval_for(record) == interval
        del record[key]
    assert interval_for(record) == Interval(None, None, "unknown")


def test_one_signal_never_upgrades_another() -> None:
    # A 2006 bookmark and a 2014 capture: the interval is the 2014 capture alone.
    interval = interval_for({"first_bookmarked": "2006-04-01", "capture_ts": "20140302100000"})
    assert interval.basis == "capture"
    assert interval.lo is not None and interval.lo.year == 2014
    assert interval.hi is not None and interval.hi.year == 2014


def test_an_unreadable_dateline_falls_back_to_the_capture() -> None:
    interval = interval_for({"dateline": "soon", "capture_ts": "20090615120000"})
    assert interval.basis == "capture"


def test_a_dateline_later_than_the_capture_day_is_ignored() -> None:
    interval = interval_for({"dateline": "2009-06-16", "capture_ts": "20090615235959"})
    assert interval == Interval(
        utc(2009, 6, 15, 23, 59, 59), utc(2009, 6, 15, 23, 59, 59), "capture"
    )
    same_day = interval_for({"dateline": "2009-06-15", "capture_ts": "20090615000001"})
    assert same_day.basis == "dateline"


def test_interval_for_reads_a_page() -> None:
    page = Page(url="http://example.org/a", host="", capture_ts="2009-06-15T12:00:00Z")
    assert interval_for(page) == Interval(utc(2009, 6, 15, 12), utc(2009, 6, 15, 12), "capture")
    dated = Page(url="http://example.org/a", host="", dateline="2009-06-01")
    assert interval_for(dated).basis == "dateline"
    assert interval_for(Page(url="http://example.org/a", host="")).basis == "unknown"


def test_interval_for_reads_any_object_with_the_page_fields() -> None:
    @dataclasses.dataclass
    class Hit:
        url: str
        capture_ts: str | None = None
        dateline: str | None = None
        first_bookmarked: str | None = None

    hit = Hit(url="http://example.net/x", first_bookmarked="2006-04-01")
    assert interval_for(hit).basis == "bookmark"


@dataclasses.dataclass
class NestedHit:
    """Shaped like models.Hit: the page's fields on ``page``, the human signal on the hit."""

    page: Page
    lane: str = "delicious"
    evidence_date: str | None = None
    evidence_basis: str | None = None


def test_interval_for_reads_a_hit_through_its_page() -> None:
    page = Page(url="http://example.com/p", host="", capture_ts="2014-03-02T10:00:00Z")
    hit = NestedHit(page=page, evidence_date="2006-04-01", evidence_basis="bookmark")
    assert interval_for(hit) == Interval(utc(2014, 3, 2, 10), utc(2014, 3, 2, 10), "capture")
    bare = NestedHit(page=Page(url="http://example.com/p", host=""), evidence_date="2006-04-01")
    assert interval_for(bare).basis == "unknown"  # no basis given: the date's meaning is unknown
    bare.evidence_basis = "bookmark"
    assert interval_for(bare).basis == "bookmark"
    text = label_text("L", hit)
    assert "2014-03-02" in text and "2006-04-01" in text and "not what it said" in text


def test_interval_for_reads_the_real_hit_when_models_has_one() -> None:
    from pastsearch import models

    hit_class = getattr(models, "Hit", None)
    if hit_class is None:
        pytest.skip("models.Hit is not built yet")
    page = Page(url="http://example.com/p", host="", dateline="2009-05-01")
    hit = hit_class(page=page, lane="local", evidence_date="2006-04-01", evidence_basis="bookmark")
    assert interval_for(hit) == Interval(utc(2009, 5, 1), utc(2009, 5, 1, 23, 59, 59), "dateline")
    assert interval_for(hit.to_dict()).basis == "dateline"


@pytest.mark.parametrize("bad", [None, "2009-01-01", 2009, ["2009"], object()])
def test_interval_for_refuses_what_is_not_a_record(bad: object) -> None:
    with pytest.raises(ValueError):
        interval_for(bad)


@pytest.mark.parametrize("bad", ["capture", "dateline", "unknown", "url_date", "guess", 3])
def test_interval_for_refuses_an_unknown_evidence_basis(bad: object) -> None:
    with pytest.raises(ValueError, match="evidence_basis"):
        interval_for({"evidence_date": "2007-02-03", "evidence_basis": bad})


# ------------------------------------------------------- property-style loop

_SAMPLE_START = int(utc(1990, 1, 1).timestamp())
_SAMPLE_END = int(utc(2021, 1, 1).timestamp())
_GARBAGE: list[object] = ["soon", "2009-13-01", "2009-02-30", "20091301", "123", 3.5, True, b"2009"]


def _instant(rng: random.Random) -> datetime:
    return datetime.fromtimestamp(rng.randrange(_SAMPLE_START, _SAMPLE_END), UTC)


def _value(rng: random.Random) -> object:
    """A date in one of the forms the project meets, or a blank, or rubbish."""
    when = _instant(rng)
    form = rng.randrange(12)
    if form == 0:
        return None
    if form == 1:
        return rng.choice(["", "  "])
    if form == 2:
        return rng.choice(_GARBAGE)
    if form == 3:
        return when.strftime("%Y%m%d%H%M%S")
    if form == 4:
        return when.strftime("%Y-%m-%dT%H:%M:%SZ")
    if form == 5:
        return when.strftime("%Y-%m-%d")
    if form == 6:
        return rng.choice([when.year, str(when.year)])
    if form == 7:
        return when.strftime("%Y-%m")
    if form == 8:
        return when
    if form == 9:
        return when.date()
    if form == 10:
        return when.astimezone(timezone(timedelta(hours=-5))).isoformat()
    return when.strftime("%Y%m%d")


def _window(rng: random.Random) -> tuple[object, object]:
    kind = rng.randrange(6)
    if kind == 0:
        return None, None
    a, b = sorted([_instant(rng), _instant(rng)])
    if kind == 1:
        return str(a.year), str(b.year)
    if kind == 2:
        return a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d")
    if kind == 3:
        return a.strftime("%Y-%m-%dT%H:%M:%SZ"), b.strftime("%Y-%m-%dT%H:%M:%SZ")
    if kind == 4:
        return None, b.strftime("%Y-%m")
    return a, None


def _readable(value: object) -> bool:
    return parse_date(value) is not None  # type: ignore[arg-type]


def _blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def test_period_label_is_total_and_keeps_its_promises() -> None:
    rng = random.Random(1996)
    seen: set[str] = set()
    for _ in range(20000):
        dateline, capture = _value(rng), _value(rng)
        window = _window(rng)
        label = period_label(dateline, capture, *window)
        assert label in PERIOD_ORDER
        seen.add(label)
        case = (dateline, capture, window, label)

        if _blank(capture) or not _readable(capture):
            assert label == "U", case
            continue
        if not _blank(dateline) and not _readable(dateline):
            assert label == "U", case
            continue
        c_first = parse_date(capture)  # type: ignore[arg-type]
        c_last = parse_date(capture, end=True)  # type: ignore[arg-type]
        assert c_first is not None and c_last is not None
        if not _blank(dateline):
            written = parse_date(dateline)  # type: ignore[arg-type]
            assert written is not None
            if written.date() > c_last.date():
                assert label == "U", case
                continue
            # A page is copied no earlier than the first day it can have been written.
            written_day = written.replace(hour=0, minute=0, second=0, microsecond=0)
            c_first = max(c_first, written_day)

        if is_period_evidence(label):
            # Every time the copy can have been made lies in the window, as util.in_window reads it.
            assert in_window(c_first, *window) and in_window(c_last, *window), case
        if label in ("P1", "E", "P3"):
            assert not _blank(dateline), case
        if label == "P2":
            assert _blank(dateline), case
        if _blank(dateline) and c_first == c_last:
            # An exact capture with no dateline: P2, B or L, as util.in_window places it.
            if in_window(c_first, *window):
                assert label == "P2", case
            else:
                assert label in ("B", "L"), case
    assert seen == set(PERIOD_ORDER)


def test_interval_for_is_total_over_generated_records() -> None:
    rng = random.Random(2003)
    keys = ["dateline", "capture_ts", "first_bookmarked", "url_date", "evidence_date"]
    for _ in range(5000):
        record = {key: _value(rng) for key in keys if rng.random() < 0.6}
        if "evidence_date" in record:
            record["evidence_basis"] = rng.choice(["bookmark", "listing", "citation", "post", None])
        interval = interval_for(record)
        assert interval.basis in INTERVAL_BASES
        if interval.basis == "unknown":
            assert interval.lo is None and interval.hi is None
        else:
            assert interval.lo is not None and interval.hi is not None
            assert interval.lo <= interval.hi
            assert interval.lo.microsecond == 0 and interval.hi.microsecond == 0
