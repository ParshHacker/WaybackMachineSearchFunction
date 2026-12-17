"""The extractive answer: the no-AI "ask the past" (DESIGN 3.4).

An answer is a list of keyword-in-context quotes cut from the text the store
holds, each one an exact slice ``store.get_text(page_id)[start:end]``, with the
page's voice, dateline, capture time, date basis, period label and a link.
Code renders every citation; the only sentences that are not quotes are fixed
ones (``NO_PERIOD_EVIDENCE``, the section headings, the notes and the coverage
statement of ``coverage.render_coverage``).

What it promises, and what it does not:

* a quote is exact text from the stored capture, never repaired, never snapped
  to a near match, and never longer than the mode's word ceiling;
* the period section holds P1, P2 and E only; a page dated in the window but
  held only as a later copy (P3) gets its own section; B, L and U are never
  quoted (DESIGN invariant 3);
* dates and voices are heuristics, and each quote names its date basis and its
  voice basis. A page may quote someone else, so a quote's words are not always
  the voice's own.

In shared mode the quote ceilings of DESIGN invariant 6 apply (``cfg``
``quote_max_words``, ``quote_max_fraction``, ``quotes_per_result`` and
``quotes_per_voice``), and a stored copy that is due for a re-check
(``ExclusionLedger.needs_recheck``) is shown as a pointer, without text: the
CDX re-check is not built.

This module must never touch the network, store anything, record the question
anywhere, or write a sentence that is not a quote or one of its fixed texts.
``citecheck.validate`` checks an ``Answer`` against the same rules.
"""

from __future__ import annotations

import bisect
import copy
import json
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from typing import TYPE_CHECKING, Any

from pastsearch import licences
from pastsearch.config import MODES
from pastsearch.coverage import Coverage, render_coverage
from pastsearch.dating import PERIOD_ORDER, period_label
from pastsearch.lanes import Window, finish_hits, gate_context
from pastsearch.lanes.local import LocalLane
from pastsearch.models import DATE_BASES, Hit
from pastsearch.util import parse_date, url_key
from pastsearch.voice import voice_key

if TYPE_CHECKING:
    from pastsearch.app import App
    from pastsearch.config import Config
    from pastsearch.util import DateLike

__all__ = [
    "LATER_HEADING",
    "LATER_LABELS",
    "LOCAL_QUOTES_PER_RESULT",
    "LOCAL_QUOTE_WORDS",
    "MAX_LIMIT",
    "MAX_QUESTION_CHARS",
    "MAX_TERMS",
    "NO_PERIOD_EVIDENCE",
    "PERIOD_HEADING",
    "PERIOD_LABELS",
    "POINTER_NOTE",
    "VOICE_BASES",
    "VOICE_BASIS",
    "Answer",
    "Quote",
    "count_words",
    "extractive_answer",
    "opening_for",
    "query_terms",
    "quote_spans",
    "quotes_per_result",
    "voice_group",
    "word_ceiling",
]

# The fixed opening when fewer than 2 pages give period evidence (DESIGN 3.4).
NO_PERIOD_EVIDENCE = "No period evidence found in what was searched."

# Labels quoted in the period section, and in the later-copies section.
PERIOD_LABELS: tuple[str, ...] = ("P1", "P2", "E")
LATER_LABELS: tuple[str, ...] = ("P3",)

# Local mode (the operator's own answers): words per quote and quotes per result.
LOCAL_QUOTE_WORDS = 60
LOCAL_QUOTES_PER_RESULT = 3

# Argument limits (the question as in search_past).
MAX_QUESTION_CHARS = 500
MAX_LIMIT = 100
MAX_TERMS = 10

# The note of a quote shown without its text (shared mode, copy due for a re-check).
POINTER_NOTE = "pointer only: stored copy not re-checked recently"

# How a quote's voice was worked out: the key rule of voice.py, the only basis in Build 2.
VOICE_BASIS = "voice_key"
VOICE_BASES: tuple[str, ...] = (VOICE_BASIS,)

# The section headings of render_text.
PERIOD_HEADING = "Period evidence"
LATER_HEADING = "Later copies of period pages (P3)"

_WORD_RE = re.compile(r"\S+")
_TERM_RE = re.compile(r"\w{3,}")
_LABEL_RANK = {label: rank for rank, label in enumerate(PERIOD_ORDER)}
_QUOTED_LABELS = frozenset(PERIOD_LABELS + LATER_LABELS)
_ANSWER_KEYS = (
    "question",
    "window",
    "mode",
    "opening",
    "period",
    "later_copies",
    "notes",
    "coverage",
)


# ------------------------------------------------------------------ checking


def _whole(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{what} must be a whole number, got {value!r}")
    return int(value)


def _text(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{what} must be text, got {type(value).__name__}")
    return value


def _optional_text(value: object, what: str) -> str | None:
    return None if value is None else _text(value, what)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _check_question(question: object) -> str:
    """The question stripped; ValueError when it is not text, is empty or is too long."""
    if not isinstance(question, str):
        raise ValueError(f"the question must be text, got {type(question).__name__}")
    text = question.strip()
    if not text:
        raise ValueError("the question must not be empty")
    if len(text) > MAX_QUESTION_CHARS:
        raise ValueError(f"the question must be at most {MAX_QUESTION_CHARS} characters")
    return text


def _check_limit(limit: object) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be a whole number from 1 to {MAX_LIMIT}, got {limit!r}")
    return int(limit)


def _check_hits(hits: object) -> list[Hit]:
    if isinstance(hits, str | bytes | Mapping) or not isinstance(hits, Iterable):
        raise ValueError("hits must be a list of models.Hit")
    rows = list(hits)
    for row in rows:
        if not isinstance(row, Hit):
            raise ValueError(f"hits must hold models.Hit objects, got {type(row).__name__}")
    return rows


# ------------------------------------------------------------------- shared rules


def count_words(text: str) -> int:
    """The number of words in ``text``: runs of characters that are not white space.

    This is the word count every quote ceiling uses, for the quote and for the
    page. Raises ``ValueError`` when ``text`` is not text.
    """
    return sum(1 for _ in _WORD_RE.finditer(_text(text, "text")))


def word_ceiling(cfg: Config, mode: str, page_words: int) -> int:
    """The most words one quote of a page of ``page_words`` words may have in ``mode``.

    Shared mode: ``min(cfg.quote_max_words, max(1, floor(cfg.quote_max_fraction *
    page_words)))``, at least 1. Local mode: ``LOCAL_QUOTE_WORDS``. Raises
    ``ValueError`` for a bad mode or a negative or non-whole ``page_words``.
    """
    gate_context(mode)
    words = _whole(page_words, "page_words")
    if words < 0:
        raise ValueError(f"page_words must be at least 0, got {words}")
    if mode == "local":
        return LOCAL_QUOTE_WORDS
    by_share = max(1, math.floor(cfg.quote_max_fraction * words))
    return min(int(cfg.quote_max_words), by_share)


def quotes_per_result(cfg: Config, mode: str) -> int:
    """The most quotes one result (one page) may give: ``cfg.quotes_per_result`` in shared mode,
    ``LOCAL_QUOTES_PER_RESULT`` in local mode. Raises ``ValueError`` for a bad mode."""
    gate_context(mode)
    return LOCAL_QUOTES_PER_RESULT if mode == "local" else int(cfg.quotes_per_result)


def _address_voice(url: str) -> str:
    """``voice.voice_key(url)``, or "" when it cannot read the address (as ``finish_hits`` does)."""
    try:
        return voice_key(url)
    except ValueError:
        return ""


def _group(url: str) -> str:
    """The per-voice ceiling's key for an address: its voice key, else ``"url:" + url_key``."""
    return _address_voice(url) or "url:" + (url_key(url) or url)


def voice_group(quote: Quote) -> str:
    """The key the per-voice ceiling counts a quote under: the voice of its address.

    The key is ``voice.voice_key(quote.url)`` worked out again, not the
    ``voice`` the quote claims, so an answer cannot spread one voice's quotes
    over invented voices to pass the ceiling. An address whose voice cannot be
    read is counted alone under ``"url:" + url_key(url)``, never with other
    unreadable ones. For a quote made by ``extractive_answer`` this is its
    ``voice`` (or the address form when that is ""). Raises ``ValueError``
    when ``quote`` is not a ``Quote``.
    """
    if not isinstance(quote, Quote):
        raise ValueError(f"voice_group takes a Quote, got {type(quote).__name__}")
    return _group(quote.url)


def opening_for(period: Iterable[Quote]) -> str | None:
    """``NO_PERIOD_EVIDENCE`` when the period quotes with text come from fewer than 2 pages, else None.

    Pages are counted by ``page_id``, not quotes: three quotes from one page are
    one record (DESIGN 3.4: "fewer than 2 records"). Pointers (no text) do not
    count. Raises ``ValueError`` when an item is not a ``Quote``.
    """
    pages: set[int] = set()
    for quote in period:
        if not isinstance(quote, Quote):
            raise ValueError(f"opening_for takes Quote objects, got {type(quote).__name__}")
        if quote.text is not None:
            pages.add(quote.page_id)
    return NO_PERIOD_EVIDENCE if len(pages) < 2 else None


def query_terms(question: str) -> list[str]:
    """The words of ``question`` a quote is cut around: NFKC, lower case, 3+ word characters.

    ``re.findall(r"\\w{3,}", nfkc(question).lower())``, duplicates removed with
    the first kept, at most ``MAX_TERMS``. Raises ``ValueError`` when
    ``question`` is not text.
    """
    found = _TERM_RE.findall(unicodedata.normalize("NFKC", _text(question, "question")).lower())
    terms: list[str] = []
    for term in found:
        if term not in terms:
            terms.append(term)
            if len(terms) == MAX_TERMS:
                break
    return terms


def _matches(text: str, terms: Sequence[str]) -> list[tuple[int, int]]:
    """Every case-insensitive match of a term in ``text``, as sorted ``(start, end)`` pairs."""
    found: set[tuple[int, int]] = set()
    lowered = text.lower()
    # str.lower never shortens a character and lengthens only a few (U+0130), so
    # equal lengths mean every index of ``lowered`` is the index in ``text``.
    if len(lowered) == len(text):
        for term in terms:
            at = lowered.find(term)
            while at != -1:
                found.add((at, at + len(term)))
                at = lowered.find(term, at + len(term))
    else:
        for term in terms:
            for match in re.finditer(re.escape(term), text, re.IGNORECASE):
                found.add((match.start(), match.end()))
    return sorted(found)


def quote_spans(
    text: str, terms: Sequence[str], max_words: int, max_quotes: int
) -> list[tuple[int, int]]:
    """Where to cut the quotes of one page: ``(start, end)`` pairs, in text order.

    For each case-insensitive match of a term, in text order, the quote spans
    whole words (runs of non-white-space characters) around the match, at
    most ``max_words`` of them, so ``text[start:end]`` holds the match and
    begins and ends on a word. Quotes never overlap: a match inside an earlier
    quote is skipped, and a quote never reaches back into the one before it.
    At most ``max_quotes`` spans; no match (or no terms) gives ``[]``.
    Raises ``ValueError`` for text that is not text or limits below 1.
    """
    _text(text, "text")
    if _whole(max_words, "max_words") < 1 or _whole(max_quotes, "max_quotes") < 1:
        raise ValueError("max_words and max_quotes must be at least 1")
    if not text or not terms:
        return []
    words = [(match.start(), match.end()) for match in _WORD_RE.finditer(text)]
    starts = [start for start, _ in words]
    spans: list[tuple[int, int]] = []
    last = -1  # the index of the last word already quoted
    for match_start, match_end in _matches(text, terms):
        if len(spans) >= max_quotes:
            break
        index = bisect.bisect_right(starts, match_start) - 1
        if index < 0 or words[index][1] < match_end or index <= last:
            continue  # inside an earlier quote (a term never holds white space)
        first = max(last + 1, index - (max_words - 1) // 2)
        final = min(len(words) - 1, first + max_words - 1)
        first = max(last + 1, final - max_words + 1)
        spans.append((words[first][0], words[final][1]))
        last = final
    return spans


# -------------------------------------------------------------------- the objects


@dataclass(frozen=True)
class Quote:
    """One citation of an answer: an exact slice of a stored page, or a pointer to it.

    ``n`` is the citation number (1-based, in render order). ``text`` is
    exactly ``store.get_text(page_id)[start:end]``; a pointer has ``text``,
    ``start`` and ``end`` all None and says why in ``note``. ``label`` is the
    period label of (``dateline``, ``capture_ts``) against the answer's window;
    ``voice`` is the voice key of ``url`` ("" when it could not be read) and
    ``voice_basis`` how it was found (one of ``VOICE_BASES``); ``date_basis``
    is the page's ``Page.date_basis``.

    Raises ``ValueError`` for a value of the wrong type, ``n`` below 1, a
    ``label`` outside ``dating.PERIOD_ORDER``, an unknown basis, an empty
    ``url``, ``text``/``start``/``end`` not all set or all None, a span with
    ``start`` below 0 or ``end`` before ``start``, or a ``text`` that holds no
    word (empty or only white space: it quotes nothing, yet it would count as
    evidence for the opening). It does not check the text against the store
    (``citecheck.validate`` does).
    """

    n: int
    hit_id: str
    page_id: int
    url: str
    text: str | None
    start: int | None
    end: int | None
    label: str
    voice: str
    voice_basis: str
    dateline: str | None
    capture_ts: str | None
    date_basis: str
    replay_url: str | None
    note: str = ""

    def __post_init__(self) -> None:
        if _whole(self.n, "Quote.n") < 1:
            raise ValueError(f"Quote.n must be at least 1, got {self.n}")
        _text(self.hit_id, "Quote.hit_id")
        _whole(self.page_id, "Quote.page_id")
        if not _text(self.url, "Quote.url").strip():
            raise ValueError("Quote.url must not be empty")
        parts = (self.text, self.start, self.end)
        if any(part is None for part in parts):
            if not all(part is None for part in parts):
                raise ValueError("Quote.text, start and end are all set, or all None (a pointer)")
        else:
            if not _text(self.text, "Quote.text").strip():
                raise ValueError("Quote.text must hold at least one word (a pointer has None)")
            start = _whole(self.start, "Quote.start")
            end = _whole(self.end, "Quote.end")
            if start < 0 or end < start:
                raise ValueError(f"Quote span must have 0 <= start <= end, got {start}..{end}")
        if self.label not in _LABEL_RANK:
            raise ValueError(f"Quote.label must be one of {PERIOD_ORDER}, got {self.label!r}")
        _text(self.voice, "Quote.voice")
        if self.voice_basis not in VOICE_BASES:
            raise ValueError(
                f"Quote.voice_basis must be one of {VOICE_BASES}, got {self.voice_basis!r}"
            )
        _optional_text(self.dateline, "Quote.dateline")
        _optional_text(self.capture_ts, "Quote.capture_ts")
        if self.date_basis not in DATE_BASES:
            raise ValueError(
                f"Quote.date_basis must be one of {DATE_BASES}, got {self.date_basis!r}"
            )
        _optional_text(self.replay_url, "Quote.replay_url")
        _text(self.note, "Quote.note")

    @property
    def is_pointer(self) -> bool:
        """True when the quote carries no text (a pointer to the page only)."""
        return self.text is None

    def to_dict(self) -> dict[str, Any]:
        """Every field, in declaration order, as plain JSON values."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Quote:
        """The inverse of ``to_dict``; ``note`` may be left out (""). ``ValueError`` on a bad shape:
        not a mapping, a missing or unknown key, or a field the constructor refuses."""
        if not isinstance(data, Mapping):
            raise ValueError(f"a quote must be a mapping, got {type(data).__name__}")
        names = [item.name for item in fields(cls)]
        unknown = sorted(str(key) for key in data if key not in names)
        missing = [name for name in names if name not in data and name != "note"]
        if unknown or missing:
            raise ValueError(f"a quote has unknown keys {unknown} or lacks {missing}")
        return cls(**{name: data[name] for name in names if name in data})


def _quotes(value: object, what: str) -> list[Quote]:
    if isinstance(value, str | bytes | Mapping) or not isinstance(value, Iterable):
        raise ValueError(f"Answer.{what} must be a list of quotes")
    return [item if isinstance(item, Quote) else Quote.from_dict(item) for item in value]


def _window_dict(value: object) -> dict[str, str | None]:
    if not isinstance(value, Mapping) or set(value) != {"from", "to"}:
        raise ValueError("Answer.window must be a mapping with exactly 'from' and 'to'")
    low = _optional_text(value["from"], "Answer.window from")
    high = _optional_text(value["to"], "Answer.window to")
    Window.of(low, high)  # ValueError when a side is unreadable or the window is reversed
    return {"from": low, "to": high}


@dataclass
class Answer:
    """An extractive answer: the question, its window and mode, the quotes, notes and coverage.

    ``window`` is ``Window.to_dict()`` (``{"from", "to"}``, dates or None);
    ``opening`` is ``NO_PERIOD_EVIDENCE`` or None; ``period`` holds quotes
    labelled P1, P2 or E, ``later_copies`` quotes labelled P3; ``notes`` are
    fixed sentences; ``coverage`` is ``Coverage.to_dict()``. The constructor
    copies the lists and dicts (a mapping quote is read with
    ``Quote.from_dict``) and raises ``ValueError`` for a value of the wrong
    type or shape: an unreadable or reversed window, an unknown mode, an
    opening that is not the fixed sentence, a coverage that is not JSON-ready.
    It does not check the quotes against the store or the rules
    (``citecheck.validate`` does).
    """

    question: str
    window: dict[str, str | None]
    mode: str
    opening: str | None
    period: list[Quote]
    later_copies: list[Quote]
    notes: list[str]
    coverage: dict[str, Any]

    def __post_init__(self) -> None:
        _text(self.question, "Answer.question")
        self.window = _window_dict(self.window)
        if self.mode not in MODES:
            raise ValueError(f"Answer.mode must be one of {', '.join(MODES)}, got {self.mode!r}")
        if self.opening is not None and self.opening != NO_PERIOD_EVIDENCE:
            raise ValueError("Answer.opening must be None or the fixed NO_PERIOD_EVIDENCE sentence")
        self.period = _quotes(self.period, "period")
        self.later_copies = _quotes(self.later_copies, "later_copies")
        if isinstance(self.notes, str | bytes | Mapping) or not isinstance(self.notes, Iterable):
            raise ValueError("Answer.notes must be a list of sentences")
        self.notes = [_text(note, "an Answer note") for note in self.notes]
        if not isinstance(self.coverage, Mapping):
            raise ValueError("Answer.coverage must be a coverage record (a mapping)")
        try:
            self.coverage = json.loads(json.dumps(dict(self.coverage), allow_nan=False))
        except (TypeError, ValueError):
            raise ValueError("Answer.coverage must hold plain JSON values") from None

    def to_dict(self) -> dict[str, Any]:
        """The answer as plain JSON, keys in field order; a fresh copy every time."""
        return {
            "question": self.question,
            "window": dict(self.window),
            "mode": self.mode,
            "opening": self.opening,
            "period": [quote.to_dict() for quote in self.period],
            "later_copies": [quote.to_dict() for quote in self.later_copies],
            "notes": list(self.notes),
            "coverage": copy.deepcopy(self.coverage),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Answer:
        """The inverse of ``to_dict``: ``Answer.from_dict(a.to_dict()) == a``.

        Raises ``ValueError`` on a bad shape: not a mapping, a missing or
        unknown key, or any value the constructor or ``Quote.from_dict`` refuses.
        """
        if not isinstance(data, Mapping):
            raise ValueError(f"an answer must be a mapping, got {type(data).__name__}")
        unknown = sorted(str(key) for key in data if key not in _ANSWER_KEYS)
        missing = [key for key in _ANSWER_KEYS if key not in data]
        if unknown or missing:
            raise ValueError(f"an answer has unknown keys {unknown} or lacks {missing}")
        return cls(**{key: data[key] for key in _ANSWER_KEYS})

    def render_text(self) -> str:
        """The answer as plain text; every citation is written by code.

        In order, blocks separated by a blank line: the opening, if any; the
        heading ``PERIOD_HEADING`` and one line per period quote, if any; the
        heading ``LATER_HEADING`` and its lines, if any; the notes, one per
        line; and ``coverage.render_coverage(coverage)``, last. A quote line is
        ``[n] "<text>" (<voice>, dated <dateline> (<date basis>), captured
        <capture time>, <label>) <replay link, else the address>``, with
        ``undated (<date basis>)`` for a page without a dateline, ``unknown``
        for a missing capture time, and the note in brackets at the end when
        there is one. A pointer has no quoted text. White space inside a quote
        is shown as single spaces so each citation is one line; ``Quote.text``
        keeps the exact characters. Raises ``ValueError`` when the coverage
        record cannot be rendered.
        """
        blocks: list[str] = []
        if self.opening is not None:
            blocks.append(self.opening)
        for heading, quotes in ((PERIOD_HEADING, self.period), (LATER_HEADING, self.later_copies)):
            if quotes:
                blocks.append("\n".join([heading, *(_quote_line(quote) for quote in quotes)]))
        if self.notes:
            blocks.append("\n".join(_one_line(note) for note in self.notes))
        blocks.append(render_coverage(self.coverage))
        return "\n\n".join(blocks)


def _quote_line(quote: Quote) -> str:
    voice = quote.voice or "unknown voice"
    dated = (
        f"dated {quote.dateline} ({quote.date_basis})"
        if quote.dateline
        else f"undated ({quote.date_basis})"
    )
    captured = f"captured {quote.capture_ts or 'unknown'}"
    meta = f"({voice}, {dated}, {captured}, {quote.label})"
    link = quote.replay_url or quote.url
    body = f"[{quote.n}] {meta} {link}"
    if quote.text is not None:
        body = f'[{quote.n}] "{_one_line(quote.text)}" {meta} {link}'
    if quote.note:
        body += f" [{_one_line(quote.note)}]"
    return body


# -------------------------------------------------------------------- the answer


def _rank(lane_results: Mapping[str, Sequence[Hit]], window: Window) -> list[Hit]:
    """``pastsearch.rank.rank(lane_results, window)``; tests replace this function."""
    from pastsearch.rank import rank

    return rank(lane_results, window)


@dataclass
class _Draft:
    """A quote before it is numbered: where it sits in the answer, and its fields."""

    hit_order: int
    values: dict[str, Any]


def _year_key(dateline: str | None, capture_ts: str | None) -> tuple[int, int]:
    """(0, year) of the dateline, else of the capture; (1, 0) when neither is readable."""
    for value in (dateline, capture_ts):
        if value:
            when = parse_date(value)
            if when is not None:
                return 0, when.year
    return 1, 0


def _needs_recheck(app: App, page_id: int) -> bool:
    info = app.store.page_info(page_id)
    if info is None:
        return True
    return app.exclusions.needs_recheck(info, "shared", app.cfg.recheck_days)


def extractive_answer(
    app: App,
    question: str,
    date_from: DateLike,
    date_to: DateLike,
    mode: str = "shared",
    *,
    hits: Sequence[Hit] | None = None,
    limit: int = 30,
) -> Answer:
    """The extractive answer to ``question`` for the window ``date_from`` to ``date_to``.

    Candidates are ``hits`` when given; otherwise the local lane is searched
    (``LocalLane(app).search(question, window, 2 * limit)``) and its finished
    hits are ranked (``_rank``). Either way every hit then goes through
    ``lanes.finish_hits`` for this window and mode (the exclusion ledger, the
    licence gate, labels, voices and ids), so a hit passed in is never quoted
    unchecked, and the first ``limit`` are kept. A hit is quoted only when its
    ``extra["page_id"]`` names a stored page with the hit's own address (by
    ``url_key``) whose row the licence gate serves in ``mode``; one page is
    quoted once (the first hit naming it). The label of each quote is
    ``dating.period_label`` of the hit's dateline and capture against the
    answer's own window (``Window.to_dict()``), which is the hit's label for
    every window bounded by whole days.

    Quotes are cut by ``quote_spans`` around the words of ``query_terms``:
    ``word_ceiling`` words and ``quotes_per_result`` quotes per page for the
    mode. In shared mode a page due for a re-check
    (``ExclusionLedger.needs_recheck``) gives one pointer instead, and at most
    ``cfg.quotes_per_voice`` quotes per voice are kept, pointers included, in
    hit order. Pages labelled B, L or U are not quoted and are counted in a
    note. ``period`` holds P1, P2 and E, ``later_copies`` P3, each ordered by
    label, year (dateline, else capture), voice, then hit and text order, and
    numbered 1.. across both. ``opening`` is ``opening_for(period)``. The
    coverage names the window, the ``local`` lane and the exclusion ledger's
    version and freshness.

    Raises ``ValueError`` for a question that is not text, empty or over
    ``MAX_QUESTION_CHARS``; a window that is unreadable, reversed or open on
    both sides; a bad mode; a ``limit`` outside 1..``MAX_LIMIT``; or ``hits``
    that are not ``models.Hit`` objects. The ledger's ``RuntimeError`` (a lost
    ledger file) propagates. Never touches the network, never stores
    anything, and never records the question.
    """
    text = _check_question(question)
    window = Window.of(date_from, date_to, require=True)
    context = gate_context(mode)
    count = _check_limit(limit)
    given = None if hits is None else _check_hits(hits)
    bounds = window.to_dict()
    lane_window = (bounds["from"], bounds["to"])

    cov = Coverage(clock=app.clock)
    cov.window(window.raw_from, window.raw_to)
    cov.exclusions(app.exclusions.version(), app.exclusions.freshness())

    searched = True
    ms: float | None = None
    if given is None:
        started = app.clock()
        result = LocalLane(app).search(text, window.raw_from, window.raw_to, 2 * count)
        ms = max(0.0, (app.clock() - started) * 1000.0)
        for kind, note in result.notes:
            cov.note(kind, note)
        if result.status == "searched":
            candidates = _rank({"local": finish_hits(app, result.hits, window, mode)}, window)
        else:
            searched = False
            candidates = []
            cov.lane("local").skipped(
                result.status, result.reason, ms=ms, retry_after_s=result.retry_after_s
            )
    else:
        candidates = given
    finished = finish_hits(app, candidates, window, mode)[:count]
    if searched:
        cov.lane("local").searched(len(finished), ms=ms, window=lane_window)

    cfg = app.cfg
    terms = query_terms(text)
    per_result = quotes_per_result(cfg, mode)
    drafts: list[_Draft] = []
    seen: set[int] = set()
    outside = 0
    for order, hit in enumerate(finished):
        page_id = hit.extra.get("page_id")
        if isinstance(page_id, bool) or not isinstance(page_id, int) or page_id in seen:
            continue
        row = app.store.get_page(page_id)
        key = url_key(hit.page.url)
        if row is None or not key or url_key(row.url) != key:
            continue  # the text quoted must be the text of the page the hit names
        if not licences.gate([row], context, app.sources):
            continue
        seen.add(page_id)
        page = hit.page
        label = period_label(page.dateline, page.capture_ts, bounds["from"], bounds["to"])
        if label not in _QUOTED_LABELS:
            outside += 1
            continue
        stored = app.store.get_text(page_id)
        ceiling = word_ceiling(cfg, mode, count_words(stored))
        spans = quote_spans(stored, terms, ceiling, per_result)
        if not spans:
            continue
        common = {
            "hit_id": hit.hit_id,
            "page_id": page_id,
            "url": page.url,
            "label": label,
            "voice": hit.voice,
            "voice_basis": VOICE_BASIS,
            "dateline": page.dateline,
            "capture_ts": page.capture_ts,
            "date_basis": page.date_basis,
            "replay_url": page.replay_url,
        }
        if mode == "shared" and _needs_recheck(app, page_id):
            pointer = dict(common, text=None, start=None, end=None, note=POINTER_NOTE)
            drafts.append(_Draft(order, pointer))
            continue
        for start, end in spans:
            quoted = dict(common, text=stored[start:end], start=start, end=end, note="")
            drafts.append(_Draft(order, quoted))

    if mode == "shared":
        kept: list[_Draft] = []
        per_voice: Counter[str] = Counter()
        for draft in drafts:
            group = _group(draft.values["url"])
            if per_voice[group] >= cfg.quotes_per_voice:
                continue
            per_voice[group] += 1
            kept.append(draft)
        drafts = kept

    def order_key(draft: _Draft) -> tuple[Any, ...]:
        data = draft.values
        return (
            _LABEL_RANK[data["label"]],
            _year_key(data["dateline"], data["capture_ts"]),
            data["voice"],
            draft.hit_order,
            -1 if data["start"] is None else data["start"],
        )

    period_drafts = sorted((d for d in drafts if d.values["label"] in PERIOD_LABELS), key=order_key)
    later_drafts = sorted((d for d in drafts if d.values["label"] in LATER_LABELS), key=order_key)
    numbered = [
        Quote(n=n, **draft.values)
        for n, draft in enumerate([*period_drafts, *later_drafts], start=1)
    ]
    period = numbered[: len(period_drafts)]
    later_copies = numbered[len(period_drafts) :]

    notes: list[str] = []
    if outside == 1:
        notes.append("1 result outside the period was not quoted")
    elif outside > 1:
        notes.append(f"{outside} results outside the period were not quoted")

    return Answer(
        question=text,
        window=bounds,
        mode=mode,
        opening=opening_for(period),
        period=period,
        later_copies=later_copies,
        notes=notes,
        coverage=cov.to_dict(),
    )
