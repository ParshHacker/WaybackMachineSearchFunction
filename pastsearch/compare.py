"""Compare two captures of one address: what changed between them.

``compare`` takes the address, two timestamps and the mode, and reads the two
captures through an injected ``get_capture(url, ts)`` callable. In the merged
build that callable is the fetch path, which does its own cap accounting;
here it is any function that returns a mapping or None. This module makes no
network request of its own and reads no clock.

In local mode the answer carries each capture's title and a unified diff of
the two texts, re-extracting a text from the stored HTML when the stored text
is missing or was made by another extractor version. In shared mode it
carries metadata only (timestamps, digests, datelines, sources, replay links)
and a calendar link-out, never page text, a title or a diff.

The answer is an envelope (``envelope.ok`` or ``envelope.error``), the only
one Track B returns.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

from pastsearch import config, dating, envelope, extract, linkout
from pastsearch import mode as mode_module
from pastsearch.util import DateLike

__all__ = ["compare"]

_TS_RE = re.compile(r"[0-9]{4,14}")
_SIDE_KEYS: tuple[str, ...] = ("capture_ts", "digest", "dateline", "source", "replay_url")


def _check_url(url: object) -> str:
    if not isinstance(url, str) or not url:
        raise ValueError("url must be a non-empty string")
    if any(ch.isspace() or unicodedata.category(ch) == "Cc" for ch in url):
        raise ValueError("url must not contain spaces or control characters")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise ValueError("url is not a valid URL") from None
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise ValueError("url must be an http or https URL with a host")
    return url


def _check_ts(name: str, value: object) -> str:
    if not isinstance(value, str) or not _TS_RE.fullmatch(value):
        raise ValueError(f"{name} must be 4 to 14 digits")
    return value


def _check_window(window: object) -> tuple[DateLike, DateLike] | None:
    if window is None:
        return None
    if not isinstance(window, (tuple, list)) or len(window) != 2:
        raise ValueError("window must be None or a pair (from, to)")
    low, high = window
    # period_label is total over the page's dates and raises only for a bad window.
    dating.period_label(None, None, low, high)
    return (low, high)


def _side(capture: Mapping[str, Any], window: tuple[DateLike, DateLike] | None) -> dict[str, Any]:
    side = {key: capture.get(key) for key in _SIDE_KEYS}
    if window is not None:
        side["label"] = dating.period_label(side["dateline"], side["capture_ts"], *window)
    return side


def _text(
    capture: Mapping[str, Any],
    url: str,
    ts: str,
    extractor_version: str | None,
    side: dict[str, Any],
) -> str:
    text = capture.get("text")
    html = capture.get("html")
    stale = extractor_version is not None and capture.get("extractor_version") != extractor_version
    side["reextracted"] = False
    if html is not None and (text is None or stale):
        capture_ts = capture.get("capture_ts")
        when = capture_ts if isinstance(capture_ts, str) and capture_ts else ts
        text = extract.extract(html, url, when).text
        side["reextracted"] = True
    return text if isinstance(text, str) else ""


def compare(
    url: str,
    ts_a: str,
    ts_b: str,
    mode: str,
    *,
    get_capture: Callable[[str, str], Mapping[str, Any] | None],
    window: tuple[DateLike, DateLike] | None = None,
    extractor_version: str | None = None,
    max_diff_lines: int = 400,
) -> dict[str, Any]:
    """An envelope comparing the captures of ``url`` at ``ts_a`` and ``ts_b``.

    Arguments: ``url`` an http(s) URL; ``ts_a`` and ``ts_b`` two different
    timestamps of 4 to 14 digits; ``mode`` one of ``config.MODES``;
    ``get_capture(url, ts)`` returns a mapping with any of capture_ts, digest,
    text, html, title, dateline, source, replay_url and extractor_version, or
    None when no capture is held; ``window`` an optional (from, to) pair that
    adds each side's period label; ``extractor_version`` the current
    extractor's version, which triggers re-extraction from html when the
    capture's differs; ``max_diff_lines`` at least 1. Bad arguments raise
    ``ValueError`` before ``get_capture`` is called.

    ``get_capture`` is called once for ``ts_a``, then once for ``ts_b``. When
    the first returns None or fails, the second is not made. None gives a
    ``not_found`` error envelope; an exception with an ``error_kind``
    attribute gives ``envelope.from_exception``; any other exception
    propagates. A result that is neither a mapping nor None raises
    ``ValueError``.

    The data of the ``ok`` envelope: url, mode, "a" and "b" (each with
    capture_ts as given, digest, dateline, source, replay_url, and "label"
    with a window), same_digest (both digests set and equal). Local mode adds
    each side's title and "reextracted", a unified diff of the two texts
    ("diff", a list of lines, empty without diffing when the digests are the
    same) cut to ``max_diff_lines``, and "truncated". Shared mode adds
    "linkouts" (a calendar link-out) and never carries text, title or diff.
    """
    url = _check_url(url)
    ts_a = _check_ts("ts_a", ts_a)
    ts_b = _check_ts("ts_b", ts_b)
    if ts_a == ts_b:
        raise ValueError("ts_a and ts_b must differ")
    if not isinstance(mode, str) or mode not in config.MODES:
        raise ValueError(f"mode must be one of {', '.join(config.MODES)}, got {mode!r}")
    if isinstance(max_diff_lines, bool) or not isinstance(max_diff_lines, int):
        raise ValueError("max_diff_lines must be a whole number")
    if max_diff_lines < 1:
        raise ValueError("max_diff_lines must be at least 1")
    if extractor_version is not None and not isinstance(extractor_version, str):
        raise ValueError("extractor_version must be a string or None")
    if not callable(get_capture):
        raise ValueError("get_capture must be callable")
    span = _check_window(window)
    full_text = mode_module.capabilities(mode).full_text

    captures: list[Mapping[str, Any]] = []
    for ts in (ts_a, ts_b):
        try:
            capture = get_capture(url, ts)
        except Exception as exc:
            if hasattr(exc, "error_kind"):
                return envelope.from_exception(exc)
            raise
        if capture is None:
            return envelope.error("not_found", f"No capture of that address is held for {ts}.")
        if not isinstance(capture, Mapping):
            raise ValueError("get_capture must return a mapping or None")
        captures.append(capture)

    cap_a, cap_b = captures
    side_a = _side(cap_a, span)
    side_b = _side(cap_b, span)
    digest_a, digest_b = side_a["digest"], side_b["digest"]
    same_digest = bool(digest_a) and bool(digest_b) and digest_a == digest_b
    data: dict[str, Any] = {
        "url": url,
        "mode": mode,
        "a": side_a,
        "b": side_b,
        "same_digest": same_digest,
    }
    if not full_text:
        data["linkouts"] = [linkout.calendar(url).to_dict()]
        return envelope.ok(data)

    side_a["title"] = cap_a.get("title")
    side_b["title"] = cap_b.get("title")
    text_a = _text(cap_a, url, ts_a, extractor_version, side_a)
    text_b = _text(cap_b, url, ts_b, extractor_version, side_b)
    if same_digest:
        diff: list[str] = []
    else:
        diff = list(
            difflib.unified_diff(
                text_a.splitlines(),
                text_b.splitlines(),
                fromfile=ts_a,
                tofile=ts_b,
                n=2,
                lineterm="",
            )
        )
    truncated = len(diff) > max_diff_lines
    data["diff"] = diff[:max_diff_lines]
    data["truncated"] = truncated
    return envelope.ok(data)
