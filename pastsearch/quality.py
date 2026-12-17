"""Page quality: is a captured page a real page, or empty, parked, a soft 404 or thin?

``assess`` labels the text of one page with one of ``LABELS`` and gives it a
score from 0 to 1. The rules are fixed and run in order; the first that
matches wins:

1. "empty": no text, or no words. Score 0.0.
2. "parked": ``extract.looks_parked`` says the domain was parked or for sale.
   Score 0.05.
3. "soft404": an error page served with a success status. Score 0.1. It fires
   on a "page not found" style phrase in a short page, on a digest shared by
   many URLs, or on a title shared by many URLs of one host in a short page.
4. "thin": fewer than ``THIN_WORDS`` words. Score 0.3.
5. "ok": a score that grows with the number of words and falls with the
   share of link text.

An optional model may refine the score of an "ok" page. It never changes a
label and is never asked about any other label. ``classify`` reads a page
object (``models.Page``, ``extract.Extracted`` or a plain dict) and returns
the label.

The module reads no file, clock or network.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from pastsearch import extract

__all__ = [
    "DIGEST_FANOUT_SOFT404",
    "LABELS",
    "OK_WORDS_FULL",
    "SOFT404_MAX_WORDS",
    "SOFT404_PHRASES",
    "THIN_WORDS",
    "TITLE_FANOUT_SOFT404",
    "Quality",
    "assess",
    "classify",
    "score_text",
]

LABELS: tuple[str, ...] = ("ok", "empty", "parked", "soft404", "thin")
SOFT404_PHRASES: tuple[str, ...] = (
    "page not found",
    "404 not found",
    "error 404",
    "not found on this server",
    "the page you requested",
    "the page you are looking for",
    "this page does not exist",
    "no longer available",
    "could not be found",
    "cannot be found",
    "has been removed",
)
THIN_WORDS: int = 50
SOFT404_MAX_WORDS: int = 300
DIGEST_FANOUT_SOFT404: int = 20
TITLE_FANOUT_SOFT404: int = 50
OK_WORDS_FULL: int = 800

Model = Callable[[str, Mapping[str, Any]], float | None]

_WORD_RE = re.compile(r"\w+")
_PHRASE_WINDOW = 2000  # characters of text searched for a soft-404 phrase
_SCORES: dict[str, float] = {"empty": 0.0, "parked": 0.05, "soft404": 0.1, "thin": 0.3}
_META_KEYS: tuple[str, ...] = (
    "url",
    "title",
    "n_words",
    "link_density",
    "digest_fanout",
    "title_fanout",
)


@dataclass(frozen=True)
class Quality:
    """The verdict on one page.

    ``label`` is one of ``LABELS``. ``score`` is in [0, 1], higher is better.
    ``reasons`` names the rules that decided it: ("empty",), ("parked",), the
    soft-404 rules that fired in their fixed order, ("thin",), or ("ok",)
    followed by "model" or "model_failed" when a model was asked.
    """

    label: str
    score: float
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class _Meta:
    url: str
    title: str
    n_words: int
    link_density: float
    digest_fanout: int | None
    title_fanout: int | None


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _read_meta(text: str, meta: Mapping[str, Any] | None) -> _Meta:
    """Check the known meta keys and fill the defaults; unknown keys are ignored.

    A known key whose value is None counts as absent.
    """
    if meta is None:
        meta = {}
    if not isinstance(meta, Mapping):
        raise ValueError(f"meta must be a mapping or None, got {type(meta).__name__}")
    url = meta.get("url")
    if url is not None and not isinstance(url, str):
        raise ValueError(f"meta['url'] must be a str, got {type(url).__name__}")
    title = meta.get("title")
    if title is not None and not isinstance(title, str):
        raise ValueError(f"meta['title'] must be a str, got {type(title).__name__}")

    n_words = meta.get("n_words")
    if n_words is None:
        n_words = len(_WORD_RE.findall(text))
    elif not _is_int(n_words) or n_words < 0:
        raise ValueError(f"meta['n_words'] must be an int of at least 0, got {n_words!r}")

    link_density = meta.get("link_density")
    if link_density is None:
        link_density = 0.0
    elif (
        isinstance(link_density, bool)
        or not isinstance(link_density, int | float)
        or not math.isfinite(link_density)
        or not 0.0 <= link_density <= 1.0
    ):
        raise ValueError(f"meta['link_density'] must be a float in [0, 1], got {link_density!r}")

    fanouts: dict[str, int | None] = {}
    for key in ("digest_fanout", "title_fanout"):
        value = meta.get(key)
        if value is not None and (not _is_int(value) or value < 0):
            raise ValueError(f"meta[{key!r}] must be an int of at least 0, got {value!r}")
        fanouts[key] = value

    return _Meta(
        url=url or "",
        title=title or "",
        n_words=n_words,
        link_density=float(link_density),
        digest_fanout=fanouts["digest_fanout"],
        title_fanout=fanouts["title_fanout"],
    )


def _soft404_reasons(text: str, m: _Meta) -> tuple[str, ...]:
    """The soft-404 rules that fire, in their fixed order."""
    reasons: list[str] = []
    if m.n_words < SOFT404_MAX_WORDS:
        haystack = (m.title + " " + text[:_PHRASE_WINDOW]).casefold()
        if any(phrase in haystack for phrase in SOFT404_PHRASES):
            reasons.append("soft404_phrase")
    if m.digest_fanout is not None and m.digest_fanout >= DIGEST_FANOUT_SOFT404:
        reasons.append("digest_fanout")
    if (
        m.title_fanout is not None
        and m.title_fanout >= TITLE_FANOUT_SOFT404
        and m.n_words < SOFT404_MAX_WORDS
    ):
        reasons.append("title_fanout")
    return tuple(reasons)


def _ok_score(n_words: int, link_density: float) -> float:
    words = min(n_words, OK_WORDS_FULL) / OK_WORDS_FULL
    return round(0.4 + 0.6 * words * (1 - min(link_density, 1.0) / 2), 4)


def assess(
    text: str,
    meta: Mapping[str, Any] | None = None,
    *,
    model: Model | None = None,
) -> Quality:
    """Label one page's text and score it.

    ``meta`` may carry url (str), title (str), n_words (int, default the count
    of ``\\w+`` runs in ``text``), link_density (a number in [0, 1], default
    0.0), digest_fanout (int: distinct URLs sharing this page's digest) and
    title_fanout (int: distinct URLs on the same host with exactly this
    title). Every key is optional, a None value counts as absent, and unknown
    keys are ignored.

    The rules of the module docstring run in order and the first match wins.
    When ``model`` is given and the label is "ok", ``model(text, meta)`` is
    asked for a score: a finite float in [0, 1] replaces the rules score
    (rounded to 4 places) and adds "model" to the reasons; anything else,
    or an exception, keeps the rules score and adds "model_failed". The model
    sees a read-only copy of ``meta``.

    Raises ValueError when ``text`` is not a str, ``meta`` is not a mapping,
    a known meta key has the wrong type or range, or ``model`` is not
    callable.
    """
    if not isinstance(text, str):
        raise ValueError(f"text must be a str, got {type(text).__name__}")
    if model is not None and not callable(model):
        raise ValueError("model must be callable or None")
    m = _read_meta(text, meta)

    if not text.strip() or m.n_words == 0:
        return Quality("empty", _SCORES["empty"], ("empty",))
    if extract.looks_parked(text, m.url):
        return Quality("parked", _SCORES["parked"], ("parked",))
    soft = _soft404_reasons(text, m)
    if soft:
        return Quality("soft404", _SCORES["soft404"], soft)
    if m.n_words < THIN_WORDS:
        return Quality("thin", _SCORES["thin"], ("thin",))

    score = _ok_score(m.n_words, m.link_density)
    if model is None:
        return Quality("ok", score, ("ok",))
    view: Mapping[str, Any] = MappingProxyType(dict(meta or {}))
    try:
        answer = model(text, view)
    except Exception:  # a broken model must never break the rules
        return Quality("ok", score, ("ok", "model_failed"))
    if isinstance(answer, float) and math.isfinite(answer) and 0.0 <= answer <= 1.0:
        return Quality("ok", round(answer, 4), ("ok", "model"))
    return Quality("ok", score, ("ok", "model_failed"))


def score_text(
    text: str,
    meta: Mapping[str, Any] | None = None,
    *,
    model: Model | None = None,
) -> float:
    """The score of ``assess(text, meta, model=model)``, in [0, 1].

    Raises ValueError on the same inputs as ``assess``.
    """
    return assess(text, meta, model=model).score


def _read(page: Mapping[str, Any] | object, name: str) -> Any:
    if isinstance(page, Mapping):
        return page.get(name)
    return getattr(page, name, None)


def classify(page: Mapping[str, Any] | object) -> str:
    """The quality label of a page object: a mapping or anything with attributes.

    The text is the page's "text", else its "snippet", else "". The meta keys
    url, title, n_words, link_density, digest_fanout and title_fanout are read
    when present and not None. So ``models.Page`` (snippet, url, title),
    ``extract.Extracted`` (text, title, n_words, link_density) and plain dicts
    all work. Returns ``assess(text, meta).label``.

    Raises ValueError when ``page`` is None, a str or bytes (call ``assess``
    for bare text), or when the text or a known meta value has the wrong type.
    """
    if page is None or isinstance(page, str | bytes):
        raise ValueError("page must be a mapping or an object with attributes, not text or None")
    text = _read(page, "text")
    if text is None:
        text = _read(page, "snippet")
    if text is None:
        text = ""
    meta = {key: value for key in _META_KEYS if (value := _read(page, key)) is not None}
    return assess(text, meta).label
