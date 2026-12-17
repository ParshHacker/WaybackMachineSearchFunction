"""compare: two captures of one address, diffed in local mode and metadata only in shared mode."""

from __future__ import annotations

import json
import random
import socket
import string
from collections.abc import Callable, Mapping
from typing import Any

import pytest

from pastsearch import compare as compare_module
from pastsearch import dating
from pastsearch.compare import compare

URL = "https://www.example.com/news/front.html"
TS_A = "20090501123000"
TS_B = "20100601080000"
DIGEST_A = "A" * 32
DIGEST_B = "B" * 32

PAGE_HTML = (
    "<html><head><title>Front page</title></head><body><article>"
    "<p>The town council met on Tuesday to discuss the new bridge over the river.</p>"
    "<p>Residents asked for a footpath and better lighting along the old road.</p>"
    "</article></body></html>"
)


class _Recorder:
    """A get_capture stand-in that answers from a table and records every call."""

    def __init__(self, table: Mapping[str, Mapping[str, Any] | None]) -> None:
        self.table = table
        self.calls: list[tuple[str, str]] = []

    def __call__(self, url: str, ts: str) -> Mapping[str, Any] | None:
        self.calls.append((url, ts))
        return self.table[ts]


def _capture(ts: str, digest: str | None, text: str | None, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "capture_ts": ts,
        "digest": digest,
        "text": text,
        "title": f"Title at {ts}",
        "dateline": "2009-04-30",
        "source": "wayback",
        "replay_url": f"https://web.archive.org/web/{ts}/{URL}",
    }
    out.update(extra)
    return out


def _run(
    table: Mapping[str, Mapping[str, Any] | None], mode: str = "local", **kwargs: Any
) -> tuple[dict[str, Any], _Recorder]:
    rec = _Recorder(table)
    return compare(URL, TS_A, TS_B, mode, get_capture=rec, **kwargs), rec


# ------------------------------------------------------------------ local mode


def test_identical_bytes_give_an_empty_diff() -> None:
    text = "line one\nline two\nline three"
    env, _ = _run(
        {TS_A: _capture(TS_A, DIGEST_A, text), TS_B: _capture(TS_B, DIGEST_A, text + "\nextra")}
    )
    assert env["ok"] is True
    data = env["data"]
    assert data["same_digest"] is True
    assert data["diff"] == []  # same digest: no diffing at all, even though the texts differ
    assert data["truncated"] is False


def test_identical_texts_with_unknown_digests_also_give_an_empty_diff() -> None:
    text = "line one\nline two"
    env, _ = _run({TS_A: _capture(TS_A, None, text), TS_B: _capture(TS_B, None, text)})
    assert env["data"]["same_digest"] is False
    assert env["data"]["diff"] == []


def test_different_texts_give_a_unified_diff_named_by_the_timestamps() -> None:
    env, _ = _run(
        {
            TS_A: _capture(TS_A, DIGEST_A, "alpha\nbeta\ngamma"),
            TS_B: _capture(TS_B, DIGEST_B, "alpha\nBETA\ngamma"),
        }
    )
    data = env["data"]
    assert data["same_digest"] is False
    assert data["diff"] == [
        f"--- {TS_A}",
        f"+++ {TS_B}",
        "@@ -1,3 +1,3 @@",
        " alpha",
        "-beta",
        "+BETA",
        " gamma",
    ]
    assert data["truncated"] is False
    assert data["a"]["title"] == f"Title at {TS_A}"
    assert data["b"]["title"] == f"Title at {TS_B}"
    assert data["a"]["reextracted"] is False
    assert "linkouts" not in data


def test_a_long_diff_is_cut_and_marked_truncated() -> None:
    a = "\n".join(f"old line {i}" for i in range(50))
    b = "\n".join(f"new line {i}" for i in range(50))
    env, _ = _run(
        {TS_A: _capture(TS_A, DIGEST_A, a), TS_B: _capture(TS_B, DIGEST_B, b)}, max_diff_lines=10
    )
    assert len(env["data"]["diff"]) == 10
    assert env["data"]["truncated"] is True


def test_side_metadata_is_copied_as_given_and_labelled_with_a_window() -> None:
    iso_b = "2010-06-01T08:00:00Z"
    env, _ = _run(
        {
            TS_A: _capture(TS_A, DIGEST_A, "x"),
            TS_B: _capture(iso_b, DIGEST_B, "y", replay_url=None),
        },
        window=("2009", "2009"),
    )
    a, b = env["data"]["a"], env["data"]["b"]
    assert a["capture_ts"] == TS_A
    assert b["capture_ts"] == iso_b  # ISO text is copied, not rewritten
    assert a["digest"] == DIGEST_A
    assert a["dateline"] == "2009-04-30"
    assert a["source"] == "wayback"
    assert b["replay_url"] is None
    assert a["label"] == dating.period_label("2009-04-30", TS_A, "2009", "2009")
    assert b["label"] == dating.period_label("2009-04-30", iso_b, "2009", "2009")
    assert a["label"] == "P1"  # dated and captured inside 2009
    assert b["label"] != a["label"]  # captured in 2010, after the window


def test_reextraction_on_an_extractor_version_mismatch() -> None:
    table = {
        TS_A: _capture(TS_A, DIGEST_A, "stale text", html=PAGE_HTML, extractor_version="old/1"),
        TS_B: _capture(TS_B, DIGEST_B, "stale text", html=PAGE_HTML, extractor_version="new/2"),
    }
    env, _ = _run(table, extractor_version="new/2")
    data = env["data"]
    assert data["a"]["reextracted"] is True
    assert data["b"]["reextracted"] is False
    joined = "\n".join(data["diff"])
    assert "+stale text" in joined
    assert "-The town council met on Tuesday" in joined


def test_missing_text_is_extracted_from_html() -> None:
    table = {
        TS_A: _capture(TS_A, DIGEST_A, None, html=PAGE_HTML),
        TS_B: _capture(TS_B, DIGEST_B, "something else"),
    }
    env, _ = _run(table)
    assert env["data"]["a"]["reextracted"] is True
    assert any("bridge over the river" in line for line in env["data"]["diff"])


def test_no_reextraction_without_an_extractor_version() -> None:
    table = {
        TS_A: _capture(TS_A, DIGEST_A, "kept text", html=PAGE_HTML, extractor_version="old/1"),
        TS_B: _capture(TS_B, DIGEST_B, "kept text"),
    }
    env, _ = _run(table)
    assert env["data"]["a"]["reextracted"] is False
    assert env["data"]["diff"] == []


# ------------------------------------------------------------------ shared mode


def _words(rng: random.Random) -> str:
    return " ".join(
        "".join(rng.choice(string.ascii_letters) for _ in range(rng.randint(6, 12)))
        for _ in range(rng.randint(3, 8))
    )


def test_shared_mode_never_carries_page_text_title_or_diff() -> None:
    for seed in range(50):
        rng = random.Random(seed)
        text_a = "\n".join(_words(rng) for _ in range(rng.randint(1, 12)))
        text_b = "\n".join(_words(rng) for _ in range(rng.randint(1, 12)))
        title_a, title_b = _words(rng), _words(rng)
        table = {
            TS_A: _capture(TS_A, DIGEST_A, text_a, title=title_a, html=f"<p>{text_a}</p>"),
            TS_B: _capture(TS_B, DIGEST_B, text_b, title=title_b, html=f"<p>{text_b}</p>"),
        }
        env, _ = _run(table, mode="shared", extractor_version="new/2")
        assert env["ok"] is True
        dumped = json.dumps(env, ensure_ascii=False)
        for line in (text_a + "\n" + text_b).splitlines():
            assert line not in dumped, seed
        assert title_a not in dumped and title_b not in dumped
        data = env["data"]
        assert "diff" not in data and "truncated" not in data
        assert "title" not in data["a"] and "title" not in data["b"]
        assert "reextracted" not in data["a"]


def test_shared_mode_carries_metadata_and_a_calendar_linkout() -> None:
    env, _ = _run(
        {TS_A: _capture(TS_A, DIGEST_A, "x"), TS_B: _capture(TS_B, DIGEST_A, "y")}, mode="shared"
    )
    data = env["data"]
    assert data["url"] == URL
    assert data["mode"] == "shared"
    assert data["same_digest"] is True
    assert set(data["a"]) == {"capture_ts", "digest", "dateline", "source", "replay_url"}
    assert data["linkouts"] == [
        {
            "kind": "calendar",
            "url": f"https://web.archive.org/web/*/{URL}",
            "note": data["linkouts"][0]["note"],
            "for_person": True,
            "copy_text": None,
        }
    ]


# ------------------------------------------------------------------ errors


def test_missing_captures_give_not_found() -> None:
    env, rec = _run({TS_A: None, TS_B: _capture(TS_B, DIGEST_B, "y")})
    assert env["ok"] is False
    assert env["error"]["kind"] == "not_found"
    assert TS_A in env["error"]["message"]
    assert rec.calls == [(URL, TS_A)]

    env, rec = _run({TS_A: _capture(TS_A, DIGEST_A, "x"), TS_B: None})
    assert env["error"]["kind"] == "not_found"
    assert TS_B in env["error"]["message"]


class _CapHit(Exception):
    error_kind = "cap_exceeded"


def test_an_error_kind_exception_gives_its_envelope() -> None:
    def get_capture(url: str, ts: str) -> Mapping[str, Any] | None:
        raise _CapHit("This answer used all its archive requests.")

    env = compare(URL, TS_A, TS_B, "local", get_capture=get_capture)
    assert env["ok"] is False
    assert env["error"]["kind"] == "cap_exceeded"


def test_any_other_exception_propagates() -> None:
    def get_capture(url: str, ts: str) -> Mapping[str, Any] | None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        compare(URL, TS_A, TS_B, "local", get_capture=get_capture)


def test_get_capture_is_called_exactly_twice_in_order() -> None:
    table = {TS_A: _capture(TS_A, DIGEST_A, "x"), TS_B: _capture(TS_B, DIGEST_B, "y")}
    for mode in ("local", "shared"):
        _, rec = _run(table, mode=mode)
        assert rec.calls == [(URL, TS_A), (URL, TS_B)]


@pytest.mark.parametrize(
    ("args", "kwargs"),
    [
        ((URL, TS_A, TS_B, "public"), {}),
        ((URL, TS_A, TS_B, "Local"), {}),
        (("ftp://example.com/x", TS_A, TS_B, "local"), {}),
        (("example.com/x", TS_A, TS_B, "local"), {}),
        ((URL, "200", TS_B, "local"), {}),
        ((URL, TS_A, "2009-05-01T12:30:00Z", "local"), {}),
        ((URL, TS_A, "200905011230001", "local"), {}),
        ((URL, TS_A, TS_A, "local"), {}),
        ((URL, TS_A, TS_B, "local"), {"max_diff_lines": 0}),
        ((URL, TS_A, TS_B, "local"), {"window": ("2010", "2009")}),
    ],
)
def test_bad_arguments_raise_before_any_capture_is_read(
    args: tuple[Any, ...], kwargs: dict[str, Any]
) -> None:
    rec = _Recorder({})
    with pytest.raises(ValueError):
        compare(*args, get_capture=rec, **kwargs)
    assert rec.calls == []


def test_module_exports_only_compare() -> None:
    assert compare_module.__all__ == ["compare"]


# ------------------------------------------------------------------ no socket


class _NoSocket:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("a socket was opened")


def test_no_socket_is_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", _NoSocket)
    table: dict[str, Mapping[str, Any] | None] = {
        TS_A: _capture(TS_A, DIGEST_A, None, html=PAGE_HTML),
        TS_B: _capture(TS_B, DIGEST_B, "different"),
    }
    getter: Callable[[str, str], Mapping[str, Any] | None] = _Recorder(table)
    for mode in ("local", "shared"):
        env = compare(URL, TS_A, TS_B, mode, get_capture=getter, window=("2009", "2010"))
        assert env["ok"] is True
