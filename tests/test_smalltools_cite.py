"""cite: CSL-JSON, BibTeX and text citations for pointers; confirmed captures only."""

from __future__ import annotations

import json
import socket
from typing import Any

import pytest

from pastsearch import cite
from pastsearch.cite import UNCONFIRMED, bibtex_escape, bibtex_url, cite_keys, csl_items
from pastsearch.models import Hit, Page

WAYBACK = {
    "url": "https://www.example.com/blog/post_1",
    "capture_ts": "20090501123000",
    "source": "wayback",
    "title": "A post about 50% & more",
    "dateline": "2009-04-28",
}


def _with(**changes: Any) -> dict[str, Any]:
    out = dict(WAYBACK)
    out.update(changes)
    return out


# ------------------------------------------------------------------ keys


def test_keys_get_suffixes_in_input_order_when_a_base_repeats() -> None:
    pointers = [
        _with(url="https://example.com/a"),
        _with(url="https://example.com/b"),
        _with(url="https://example.org/c"),
        _with(url="https://www.example.com/d"),
        _with(url="https://example.com/e", dateline=None, capture_ts=None),
    ]
    assert cite_keys(pointers) == [
        "examplecom2009a",
        "examplecom2009b",
        "exampleorg2009",
        "examplecom2009c",
        "examplecomnd",
    ]


def test_suffixes_run_past_z_in_bijective_base_26() -> None:
    pointers = [_with(url=f"https://example.com/{i}") for i in range(28)]
    keys = cite_keys(pointers)
    assert keys[0] == "examplecom2009a"
    assert keys[25] == "examplecom2009z"
    assert keys[26] == "examplecom2009aa"
    assert keys[27] == "examplecom2009ab"
    assert len(set(keys)) == len(keys)


def test_key_year_is_the_dateline_then_the_exact_capture_then_nd() -> None:
    assert cite_keys([_with(dateline="2007")]) == ["examplecom2007"]
    assert cite_keys([_with(dateline=None)]) == ["examplecom2009"]
    assert cite_keys([_with(dateline=None, capture_ts="2010-01-02T03:04:05Z")]) == [
        "examplecom2010"
    ]
    # A bare year is not an exact capture, so it gives no year either.
    assert cite_keys([_with(dateline=None, capture_ts="2010")]) == ["examplecomnd"]


def test_key_drops_non_alphanumeric_host_characters() -> None:
    assert cite_keys([_with(url="https://my-site.example.net:8080/x")]) == ["mysiteexamplenet2009"]


# ------------------------------------------------------------------ escaping


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [
        ("a\\b{c}", "a\\textbackslash{}b\\{c\\}"),
        ("&", "\\&"),
        ("%", "\\%"),
        ("$", "\\$"),
        ("#", "\\#"),
        ("_", "\\_"),
        ("~", "\\textasciitilde{}"),
        ("^", "\\textasciicircum{}"),
        ("{}", "\\{\\}"),
        ("plain text", "plain text"),
        ("\\{", "\\textbackslash{}\\{"),
    ],
)
def test_bibtex_escape(raw: str, escaped: str) -> None:
    assert bibtex_escape(raw) == escaped


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [
        ("\\", "\\%5C"),
        ("{", "\\%7B"),
        ("}", "\\%7D"),
        ("%", "\\%"),
        ("#", "\\#"),
        ("https://example.com/a%20b#top", "https://example.com/a\\%20b\\#top"),
        ("https://example.com/_~&", "https://example.com/_~&"),
    ],
)
def test_bibtex_url(raw: str, escaped: str) -> None:
    assert bibtex_url(raw) == escaped


def test_escapers_refuse_non_strings() -> None:
    with pytest.raises(ValueError):
        bibtex_escape(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        bibtex_url(5)  # type: ignore[arg-type]


# ------------------------------------------------------------------ dates


def test_issued_comes_from_the_dateline_never_from_the_capture() -> None:
    (item,) = csl_items([_with(dateline=None)])
    assert "issued" not in item
    assert item["note"] == "Captured 2009-05-01T12:30:00Z"
    (dated,) = csl_items([_with(dateline="2008-03-02")])
    assert dated["issued"] == {"date-parts": [[2008, 3, 2]]}
    bib = cite.cite([_with(dateline=None)], fmt="bibtex")
    assert "year =" not in bib and "month =" not in bib


@pytest.mark.parametrize(
    ("dateline", "parts"),
    [("2008", [2008]), ("2008-03", [2008, 3]), ("2008-03-02", [2008, 3, 2]), (2008, [2008])],
)
def test_issued_has_as_many_parts_as_the_dateline(dateline: object, parts: list[int]) -> None:
    (item,) = csl_items([_with(dateline=dateline)])
    assert item["issued"] == {"date-parts": [parts]}


def test_accessed_appears_only_when_given() -> None:
    (plain,) = csl_items([WAYBACK])
    assert "accessed" not in plain
    (item,) = csl_items([WAYBACK], accessed="2026-12-15")
    assert item["accessed"] == {"date-parts": [[2026, 12, 15]]}
    assert "urldate = {2026-12-15}," in cite.cite([WAYBACK], "bibtex", accessed="2026-12-15")
    assert "urldate" not in cite.cite([WAYBACK], "bibtex")
    with pytest.raises(ValueError):
        cite.cite([WAYBACK], "text", accessed="yesterday-ish")


# ------------------------------------------------------------------ confirmation


@pytest.mark.parametrize(
    "pointer",
    [
        _with(resolved=False),
        _with(capture_ts="2009"),
        _with(capture_ts="2009-05-01"),
        _with(capture_ts="200905011230"),
        _with(capture_ts=None),
        _with(capture_ts=20090501123000),
        _with(source="arquivo"),
        _with(source="commoncrawl", replay_url="ftp://example.net/x"),
    ],
    ids=[
        "resolved-false",
        "year",
        "day",
        "short-ts",
        "no-ts",
        "number",
        "no-replay-non-wayback",
        "non-http-replay",
    ],
)
def test_unconfirmed_captures(pointer: dict[str, Any]) -> None:
    (item,) = csl_items([pointer])
    assert item["note"] == UNCONFIRMED
    assert "archive" not in item and "archive_location" not in item
    bib = cite.cite([pointer], "bibtex")
    assert f"note = {{{UNCONFIRMED}}}," in bib
    assert "web.archive.org" not in bib
    text = cite.cite([pointer], "text")
    assert f". {UNCONFIRMED}. " in text and "Archived" not in text


def test_a_given_replay_url_confirms_a_non_wayback_capture() -> None:
    replay = "https://arquivo.pt/wayback/20090501123000/https://www.example.com/blog/post_1"
    (item,) = csl_items([_with(source="arquivo", replay_url=replay)])
    assert item["archive"] == "Arquivo.pt"
    assert item["archive_location"] == replay


def test_an_unlisted_source_is_named_by_its_id() -> None:
    replay = "https://archive.example.net/20090501123000/x"
    (item,) = csl_items([_with(source="bulk", replay_url=replay)])
    assert item["archive"] == "bulk"


def test_source_id_is_read_when_source_is_missing() -> None:
    pointer = _with(source=None, source_id="wayback")
    (item,) = csl_items([pointer])
    assert item["archive"] == "Internet Archive Wayback Machine"


# ------------------------------------------------------------------ spellings


def test_iso_and_14_digit_capture_timestamps_cite_byte_identically() -> None:
    iso = _with(capture_ts="2009-05-01T12:30:00Z")
    digits = _with(capture_ts="20090501123000")
    for fmt in cite.FORMATS:
        assert cite.cite([iso], fmt, accessed="2026-12-15") == cite.cite(
            [digits], fmt, accessed="2026-12-15"
        )


def test_a_real_hit_dict_cites_like_a_cdx_pointer() -> None:
    page = Page(
        url="https://www.example.com/blog/post_1",
        host="",
        title="A post about 50% & more",
        source="wayback",
        capture_ts="2009-05-01T12:30:00Z",
        dateline="2009-04-28",
    )
    hit = Hit(page=page, lane="wayback").to_dict()
    for fmt in cite.FORMATS:
        assert cite.cite([hit], fmt) == cite.cite([WAYBACK], fmt)


# ------------------------------------------------------------------ CSL


def test_csl_fields() -> None:
    items = json.loads(cite.cite([WAYBACK, _with(url="https://example.org/x", title=None)]))
    first, second = items
    assert first == {
        "id": "examplecom2009",
        "type": "webpage",
        "title": "A post about 50% & more",
        "URL": "https://www.example.com/blog/post_1",
        "container-title": "example.com",
        "issued": {"date-parts": [[2009, 4, 28]]},
        "archive": "Internet Archive Wayback Machine",
        "archive_location": (
            "https://web.archive.org/web/20090501123000/https://www.example.com/blog/post_1"
        ),
        "note": "Captured 2009-05-01T12:30:00Z",
    }
    assert second["title"] == "https://example.org/x"
    assert second["container-title"] == "example.org"


def test_csl_text_is_sorted_indented_json() -> None:
    text = cite.cite([WAYBACK], "csl")
    assert text == json.dumps(csl_items([WAYBACK]), ensure_ascii=False, sort_keys=True, indent=2)


# ------------------------------------------------------------------ golden


GOLDEN_BIBTEX = r"""@misc{examplecom2009,
  title = {A post about 50\% \& more},
  howpublished = {\url{https://web.archive.org/web/20090501123000/https://www.example.com/blog/post_1}},
  note = {Archived by Internet Archive Wayback Machine on 2009-05-01 from \url{https://www.example.com/blog/post_1}},
  url = {https://www.example.com/blog/post_1},
  urldate = {2026-12-15},
  year = {2009},
  month = {apr},
}

@misc{exampleorgnd,
  title = {https://example.org/a\_b},
  howpublished = {\url{https://example.org/a_b}},
  note = {capture not confirmed},
  url = {https://example.org/a_b},
  urldate = {2026-12-15},
}"""  # noqa: E501


def test_golden_bibtex_block() -> None:
    pointers = [WAYBACK, {"url": "https://example.org/a_b", "source": "live"}]
    assert cite.cite(pointers, "bibtex", accessed="2026-12-15") == GOLDEN_BIBTEX


def test_golden_text_lines() -> None:
    pointers = [WAYBACK, {"url": "https://example.org/a_b", "dateline": "2010-06"}]
    assert cite.cite(pointers, "text", accessed="2026-12-15") == (
        "A post about 50% & more. https://www.example.com/blog/post_1. Archived 2009-05-01 by "
        "Internet Archive Wayback Machine: "
        "https://web.archive.org/web/20090501123000/https://www.example.com/blog/post_1. "
        "Dated 2009-04-28. Accessed 2026-12-15.\n"
        "https://example.org/a_b. https://example.org/a_b. capture not confirmed. "
        "Dated 2010-06. Accessed 2026-12-15."
    )


def test_text_titles_are_put_on_one_line() -> None:
    line = cite.cite([_with(title="Two\nlines\there")], "text")
    assert "\n" not in line
    assert line.startswith("Two lines here. ")


# ------------------------------------------------------------------ errors


@pytest.mark.parametrize(
    "pointers",
    [
        "https://example.com/",
        {"url": "https://example.com/"},
        [{"title": "no url"}],
        [{"url": "ftp://example.com/"}],
        [{"url": "example.com/page"}],
        [{"url": "https://example.com/a b"}],
        ["https://example.com/"],
        None,
    ],
)
def test_bad_pointers_are_refused(pointers: object) -> None:
    for fmt in cite.FORMATS:
        with pytest.raises(ValueError):
            cite.cite(pointers, fmt)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        cite_keys(pointers)  # type: ignore[arg-type]


def test_an_unknown_format_is_refused() -> None:
    with pytest.raises(ValueError):
        cite.cite([WAYBACK], "ris")


def test_empty_input_gives_empty_output() -> None:
    assert cite.cite([], "csl") == "[]"
    assert cite.cite([], "bibtex") == ""
    assert cite.cite([], "text") == ""


class _NoSocket:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("a socket was opened")


def test_no_socket_is_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", _NoSocket)
    for fmt in cite.FORMATS:
        assert cite.cite([WAYBACK], fmt)
