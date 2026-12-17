"""trailfile: trails written as JSON, CSV, Markdown and citations, read back, and filtered."""

from __future__ import annotations

import csv
import io
import json
import socket
from pathlib import Path
from typing import Any

import pytest

from pastsearch import trailfile
from pastsearch.ledger import ExclusionLedger
from pastsearch.trailfile import (
    CSV_COLUMNS,
    MAX_IMPORT_CHARS,
    MAX_POINTERS,
    TRAIL_FORMAT,
    Trail,
    TrailPointer,
    export_trail,
    import_trail,
    visible_pointers,
)
from tests.helpers import FakeClock

FIXTURES = Path(__file__).parent / "fixtures"
DIGEST = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"


def _never(url: str, ts: object) -> bool:
    return False


def _golden_trail() -> Trail:
    return Trail(
        name="Old web *notes*",
        created_at="2026-03-01T12:00:00Z",
        pointers=[
            TrailPointer(
                url="https://www.example.com/a_b.html",
                capture_ts="2009-05-01T12:30:00Z",
                digest=DIGEST,
                labels=("geocities", "fan site"),
                source_id="wayback",
                title="Home [page] of #1 fan!",
                note="seen in a forum post",
                found_by="search: fan pages",
            ),
            TrailPointer(url="https://example.org/x(1)", source_id="dmoz"),
            TrailPointer(
                url="https://example.net/c",
                capture_ts="20100102030405",
                labels=("x",),
                source_id="commoncrawl",
                title="Plain",
            ),
        ],
    )


def _fixture(name: str) -> str:
    # git may check text out with CRLF on Windows; the format itself uses "\n".
    return (FIXTURES / name).read_bytes().decode("utf-8").replace("\r\n", "\n")


def _kept(p: TrailPointer) -> tuple[Any, ...]:
    return (p.url, p.capture_ts, p.digest, p.labels, p.source_id)


# ------------------------------------------------------------------ golden


def test_golden_markdown() -> None:
    assert export_trail(_golden_trail(), "markdown") == _fixture("smalltools_trail.md")


def test_golden_cite() -> None:
    # cite.cite adds no trailing newline; the fixture file ends with one.
    out = export_trail(_golden_trail(), "cite")
    assert out + "\n" == _fixture("smalltools_trail_cite.txt")


def test_exports_are_byte_identical_across_runs() -> None:
    for fmt in trailfile.FORMATS:
        assert export_trail(_golden_trail(), fmt) == export_trail(_golden_trail(), fmt)


# ------------------------------------------------------------------ round trips


def test_json_round_trip() -> None:
    trail = _golden_trail()
    text = export_trail(trail, "json")
    doc = json.loads(text)
    assert doc["format"] == TRAIL_FORMAT
    assert doc["schema_version"] == 1
    assert doc["name"] == "Old web *notes*"
    assert doc["created_at"] == "2026-03-01T12:00:00Z"
    assert doc["pointers"][0] == {
        "url": "https://www.example.com/a_b.html",
        "capture_ts": "20090501123000",
        "digest": DIGEST,
        "labels": ["geocities", "fan site"],
        "source_id": "wayback",
        "title": "Home [page] of #1 fan!",
    }
    back = import_trail(text)
    assert back.name == trail.name
    assert back.created_at == trail.created_at
    assert back.skipped == []
    first = ("https://www.example.com/a_b.html", "20090501123000", DIGEST)
    assert [_kept(p) for p in back.pointers] == [
        (*first, ("geocities", "fan site"), "wayback"),
        ("https://example.org/x(1)", None, None, (), "dmoz"),
        ("https://example.net/c", "20100102030405", None, ("x",), "commoncrawl"),
    ]
    assert all(p.title is None and p.note is None for p in back.pointers)
    again = export_trail(back, "json")
    assert export_trail(import_trail(again), "json") == again


def test_csv_round_trip() -> None:
    trail = _golden_trail()
    text = export_trail(trail, "csv")
    assert "\r" not in text
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == list(CSV_COLUMNS)
    assert rows[1] == [
        "https://www.example.com/a_b.html",
        "20090501123000",
        DIGEST,
        "geocities;fan site",
        "wayback",
        "Home [page] of #1 fan!",
    ]
    back = import_trail(text)
    assert back.skipped == []
    assert [_kept(p) for p in back.pointers] == [
        _kept(p) for p in import_trail(export_trail(trail, "json")).pointers
    ]


def test_iso_capture_from_a_hit_is_stored_and_written_as_14_digits() -> None:
    trail = Trail(
        name="t",
        pointers=[TrailPointer(url="https://example.com/", capture_ts="2009-05-01T12:30:00Z")],
    )
    assert json.loads(export_trail(trail, "json"))["pointers"][0]["capture_ts"] == "20090501123000"
    assert "20090501123000" in export_trail(trail, "csv")


# ------------------------------------------------------------------ notes


def test_notes_are_absent_by_default() -> None:
    trail = _golden_trail()
    doc = json.loads(export_trail(trail, "json"))
    assert all("note" not in p and "found_by" not in p for p in doc["pointers"])
    header = export_trail(trail, "csv").splitlines()[0]
    assert header == ",".join(CSV_COLUMNS)
    for fmt in trailfile.FORMATS:
        assert "seen in a forum post" not in export_trail(trail, fmt)


def test_notes_appear_with_include_notes() -> None:
    trail = _golden_trail()
    doc = json.loads(export_trail(trail, "json", include_notes=True))
    assert doc["pointers"][0]["note"] == "seen in a forum post"
    assert doc["pointers"][0]["found_by"] == "search: fan pages"
    rows = list(csv.reader(io.StringIO(export_trail(trail, "csv", include_notes=True))))
    assert rows[0] == [*CSV_COLUMNS, "note", "found_by"]
    assert rows[1][-2:] == ["seen in a forum post", "search: fan pages"]
    # Imported back, a note is still never read.
    back = import_trail(export_trail(trail, "json", include_notes=True))
    assert all(p.note is None and p.found_by is None for p in back.pointers)


def test_csv_cells_that_would_run_as_formulas_get_an_apostrophe() -> None:
    pointers = [
        TrailPointer(url=f"https://example.com/{i}", title=title, note=title, found_by=title)
        for i, title in enumerate(["=SUM(A1)", "+1", "-1", "@cmd", "\tx", "\rx", "safe"])
    ]
    text = export_trail(Trail(name="t", pointers=pointers), "csv", include_notes=True)
    rows = list(csv.reader(io.StringIO(text)))[1:]
    titles = [row[5] for row in rows]
    assert titles == ["'=SUM(A1)", "'+1", "'-1", "'@cmd", "'\tx", "'\rx", "safe"]
    assert [row[6] for row in rows] == titles
    assert [row[7] for row in rows] == titles


# ------------------------------------------------------------------ import rules


def test_unknown_fields_and_markup_in_labels_and_titles_are_dropped() -> None:
    doc = {
        "format": TRAIL_FORMAT,
        "schema_version": 1,
        "name": "imported",
        "created_at": "not a date",
        "evil": "<script>alert(1)</script>",
        "pointers": [
            {
                "url": "https://example.com/p",
                "capture_ts": "20090501123000",
                "digest": "sha1:" + DIGEST,
                "labels": ["ok tag", "<b>bold</b>", "[x](javascript:alert(1))", "fine.2"],
                "source_id": "wayback",
                "title": "<img src=x onerror=alert(1)>",
                "note": "a note",
                "found_by": "someone",
                "extra": {"html": "<p>page text</p>"},
            }
        ],
    }
    trail = import_trail(json.dumps(doc))
    assert trail.created_at is None
    assert trail.skipped == []
    (p,) = trail.pointers
    assert p == TrailPointer(
        url="https://example.com/p",
        capture_ts="20090501123000",
        digest=DIGEST,
        labels=("ok tag", "fine.2"),
        source_id="wayback",
    )
    out = export_trail(trail, "json", include_notes=True)
    for word in ("script", "onerror", "page text", "a note", "someone", "<b>"):
        assert word not in out


def test_csv_import_drops_title_and_unknown_columns() -> None:
    text = (
        "title,url,evil,labels,capture_ts\n"
        "=HYPERLINK(1),https://example.com/q,<script>,a;<b>;c,2009-05-01T12:30:00Z\n"
    )
    trail = import_trail(text)
    (p,) = trail.pointers
    assert p == TrailPointer(
        url="https://example.com/q", capture_ts="20090501123000", labels=("a", "c")
    )


def test_bad_pointers_are_skipped_and_recorded() -> None:
    doc = {
        "format": TRAIL_FORMAT,
        "schema_version": 1,
        "name": "mixed",
        "pointers": [
            {"url": "https://example.com/good"},
            {"url": "ftp://example.com/file"},
            {"url": "https://example.com/y", "capture_ts": "2009"},
            {"url": "https://example.com/d", "capture_ts": "2009-05-01"},
            {"url": "https://example.com/z", "digest": "abc"},
            {"url": "https://example.com/s", "source_id": "myspace"},
            "not an object",
            {"capture_ts": "20090501123000"},
        ],
    }
    trail = import_trail(json.dumps(doc))
    assert [p.url for p in trail.pointers] == ["https://example.com/good"]
    assert [s["index"] for s in trail.skipped] == [1, 2, 3, 4, 5, 6, 7]
    assert all(isinstance(s["reason"], str) and s["reason"] for s in trail.skipped)


def test_at_most_ten_labels_are_kept() -> None:
    labels = [f"tag{i}" for i in range(15)]
    doc = {
        "format": TRAIL_FORMAT,
        "schema_version": 1,
        "name": "n",
        "pointers": [{"url": "https://example.com/", "labels": labels}],
    }
    assert import_trail(json.dumps(doc)).pointers[0].labels == tuple(labels[:10])


@pytest.mark.parametrize(
    "text",
    [
        json.dumps({"format": "other-trail", "schema_version": 1, "name": "n", "pointers": []}),
        json.dumps({"format": TRAIL_FORMAT, "schema_version": 2, "name": "n", "pointers": []}),
        json.dumps({"format": TRAIL_FORMAT, "schema_version": True, "name": "n", "pointers": []}),
        json.dumps({"format": TRAIL_FORMAT, "schema_version": 1, "name": "", "pointers": []}),
        json.dumps({"format": TRAIL_FORMAT, "schema_version": 1, "name": "a\nb", "pointers": []}),
        "{not json",
        "capture_ts,digest\n20090501123000,\n",
        "",
    ],
)
def test_bad_files_raise(text: str) -> None:
    with pytest.raises(ValueError):
        import_trail(text)


def test_size_limits_are_enforced() -> None:
    with pytest.raises(ValueError, match="longer"):
        import_trail(" " * (MAX_IMPORT_CHARS + 1))
    many = {
        "format": TRAIL_FORMAT,
        "schema_version": 1,
        "name": "n",
        "pointers": [{"url": "https://example.com/"}] * (MAX_POINTERS + 1),
    }
    with pytest.raises(ValueError, match="at most"):
        import_trail(json.dumps(many))
    rows = "url\n" + "https://example.com/\n" * (MAX_POINTERS + 1)
    with pytest.raises(ValueError, match="at most"):
        import_trail(rows)


@pytest.mark.parametrize(
    "trail",
    [
        Trail(name="", pointers=[]),
        Trail(name="x" * 201, pointers=[]),
        Trail(name="n", pointers=[], created_at="yesterday"),
        Trail(name="n", pointers=[TrailPointer(url="javascript:alert(1)")]),
        Trail(name="n", pointers=[TrailPointer(url="https://example.com/", capture_ts="2009")]),
        Trail(name="n", pointers=[TrailPointer(url="https://example.com/", source_id="myspace")]),
    ],
)
def test_export_refuses_a_bad_trail(trail: Trail) -> None:
    with pytest.raises(ValueError):
        export_trail(trail, "json")


def test_export_refuses_an_unknown_format() -> None:
    with pytest.raises(ValueError):
        export_trail(_golden_trail(), "xml")


# ------------------------------------------------------------------ visibility


def test_an_excluded_pointer_is_hidden_after_import(tmp_path: Path) -> None:
    ledger = ExclusionLedger(tmp_path / "ledger.sqlite", clock=FakeClock())
    try:
        ledger.add("https://example.org/x(1)")
        ledger.add("https://example.net/c", to_ts="2009")  # capture is 2010: not covered
        trail = import_trail(export_trail(_golden_trail(), "csv"))
        shown = visible_pointers(trail, is_excluded=ledger.is_excluded, mode="local")
        assert [p.url for p in shown] == [
            "https://www.example.com/a_b.html",
            "https://example.net/c",
        ]
        ledger.add("https://www.example.com/a_b.html", from_ts="2009", to_ts="2009")
        shown = visible_pointers(trail, is_excluded=ledger.is_excluded, mode="local")
        assert [p.url for p in shown] == ["https://example.net/c"]
    finally:
        ledger.close()


def test_excluded_check_receives_url_and_14_digit_capture() -> None:
    seen: list[tuple[str, object]] = []

    def is_excluded(url: str, ts: object) -> bool:
        seen.append((url, ts))
        return False

    trail = import_trail(export_trail(_golden_trail(), "json"))
    visible_pointers(trail, is_excluded=is_excluded, mode="local")
    assert seen[0] == ("https://www.example.com/a_b.html", "20090501123000")
    assert seen[1] == ("https://example.org/x(1)", None)


def test_a_delicious_pointer_is_hidden_in_shared_mode() -> None:
    trail = Trail(
        name="n",
        pointers=[
            TrailPointer(url="https://example.com/a", source_id="delicious"),
            TrailPointer(url="https://example.com/b", source_id="wayback"),
            TrailPointer(url="https://example.com/c"),
        ],
    )
    shared = visible_pointers(trail, is_excluded=_never, mode="shared")
    assert [p.url for p in shared] == ["https://example.com/b"]
    local = visible_pointers(trail, is_excluded=_never, mode="local")
    assert [p.url for p in local] == [
        "https://example.com/a",
        "https://example.com/b",
        "https://example.com/c",
    ]


def test_shared_mode_reads_the_given_manifest() -> None:
    sources: dict[str, dict[str, Any]] = {
        "wayback": {"licence": "custom", "redistributable": "unknown", "serve_shared": False},
    }
    trail = Trail(
        name="n", pointers=[TrailPointer(url="https://example.com/b", source_id="wayback")]
    )
    assert visible_pointers(trail, is_excluded=_never, mode="shared", sources=sources) == []


@pytest.mark.parametrize("mode", ["public", "Shared", "", None])
def test_an_unknown_mode_raises(mode: Any) -> None:
    with pytest.raises(ValueError):
        visible_pointers(_golden_trail(), is_excluded=_never, mode=mode)


# ------------------------------------------------------------------ no socket


class _NoSocket:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("a socket was opened")


def test_no_socket_is_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", _NoSocket)
    trail = _golden_trail()
    for fmt in trailfile.FORMATS:
        assert export_trail(trail, fmt, include_notes=True)
    back = import_trail(export_trail(trail, "json"))
    assert len(visible_pointers(back, is_excluded=_never, mode="shared")) == 3
