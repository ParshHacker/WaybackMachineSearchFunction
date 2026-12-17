"""The citation check: a deterministic validator of an extractive answer (contract 12.2).

``validate(answer, app, mode)`` checks every quote of an ``Answer`` (or of its
``to_dict()`` form) against the store, the exclusion ledger, the licence
manifest and the dating rules, and the answer as a whole against the opening
and numbering rules. Every rule is checked and every failure reported, not
just the first. A quote that fails any quote-level rule is listed in
``dropped``: it is dropped, never repaired, and a near miss (another case,
other white space, one letter changed, a span off by one) is never snapped to
the nearest exact match.

The rules (``RULES``):

``unknown_page``
    the cited page is not in the store, or the store row is another address;
``not_exact``
    the quote is not exactly ``store.get_text(page_id)[start:end]``;
``excluded``
    the exclusion ledger covers the quote's address at its capture time (an
    address the ledger cannot read counts as excluded: fail closed);
``licence``
    the licence gate of the mode refuses the stored page row;
``label_mismatch``
    the label is not ``dating.period_label`` of the quote's dateline and
    capture against the answer's window;
``wrong_section``
    a quote in ``period`` not labelled P1, P2 or E, or one in
    ``later_copies`` not labelled P3;
``over_ceiling``
    (shared mode) a quote over its word ceiling, or past the quotes allowed
    per page or per voice, counted in answer order, pointers included; the
    voice is that of the quote's address (``answer_extractive.voice_group``),
    never the voice a quote claims;
``opening``
    the opening is not what ``answer_extractive.opening_for`` gives for the
    period quotes that were not dropped;
``numbering``
    the citation numbers are not 1..k in order across both sections.

This module must never touch the network, change the answer or the store, or
put page text, a URL or the question into an issue.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pastsearch import licences
from pastsearch.answer_extractive import (
    LATER_LABELS,
    PERIOD_LABELS,
    Answer,
    Quote,
    count_words,
    opening_for,
    voice_group,
    word_ceiling,
)
from pastsearch.dating import period_label
from pastsearch.lanes import gate_context
from pastsearch.util import url_key

if TYPE_CHECKING:
    from pastsearch.app import App

__all__ = [
    "ANSWER_RULES",
    "MESSAGES",
    "QUOTE_RULES",
    "RULES",
    "Issue",
    "ValidationReport",
    "validate",
]

RULES: tuple[str, ...] = (
    "unknown_page",
    "not_exact",
    "excluded",
    "licence",
    "label_mismatch",
    "wrong_section",
    "over_ceiling",
    "opening",
    "numbering",
)
# Rules about one quote (a failure drops it) and rules about the whole answer.
QUOTE_RULES: tuple[str, ...] = RULES[:7]
ANSWER_RULES: tuple[str, ...] = RULES[7:]

# The fixed message of each rule: no page text, no URL, no question.
MESSAGES: Mapping[str, str] = {
    "unknown_page": "the cited page is not in the store, or the stored page has another address",
    "not_exact": "the quote is not the exact stored text at its position",
    "excluded": "the cited capture is excluded from this service",
    "licence": "the cited page's source is not served in this mode",
    "label_mismatch": "the period label does not follow from the page's dates and the window",
    "wrong_section": "the quote is in the wrong section for its period label",
    "over_ceiling": "the quote is over a quote limit of this mode",
    "opening": "the opening sentence does not match the period evidence quoted",
    "numbering": "the citation numbers are not 1 to k in order",
}


@dataclass(frozen=True)
class Issue:
    """One failed rule: ``rule`` (one of ``RULES``), the quote number ``n`` (None for an answer rule)
    and the rule's fixed ``message``. ``ValueError`` for an unknown rule or a value of the wrong type."""

    rule: str
    n: int | None
    message: str

    def __post_init__(self) -> None:
        if self.rule not in RULES:
            raise ValueError(f"Issue.rule must be one of {RULES}, got {self.rule!r}")
        if self.n is not None and (isinstance(self.n, bool) or not isinstance(self.n, int)):
            raise ValueError(f"Issue.n must be a whole number or None, got {self.n!r}")
        if not isinstance(self.message, str):
            raise ValueError("Issue.message must be text")

    def to_dict(self) -> dict[str, Any]:
        """``{"rule", "n", "message"}``."""
        return {"rule": self.rule, "n": self.n, "message": self.message}


@dataclass(frozen=True)
class ValidationReport:
    """The outcome of ``validate``: ``ok`` (no issues), every ``Issue`` and the dropped quote numbers.

    ``errors`` lists the quote issues in answer order (each quote's in
    ``RULES`` order), then the answer issues. ``dropped`` lists, in answer
    order and once each, the numbers of quotes that fail a quote-level rule.
    The lists are copied. ``ValueError`` when ``ok`` disagrees with ``errors``
    or an item has the wrong type.
    """

    ok: bool
    errors: list[Issue]
    dropped: list[int]

    def __post_init__(self) -> None:
        errors = list(self.errors)
        dropped = list(self.dropped)
        if not all(isinstance(issue, Issue) for issue in errors):
            raise ValueError("ValidationReport.errors must hold Issue objects")
        if not all(isinstance(n, int) and not isinstance(n, bool) for n in dropped):
            raise ValueError("ValidationReport.dropped must hold quote numbers")
        if self.ok is not (not errors):
            raise ValueError("ValidationReport.ok must be True exactly when there are no errors")
        object.__setattr__(self, "errors", errors)
        object.__setattr__(self, "dropped", dropped)

    def to_dict(self) -> dict[str, Any]:
        """``{"ok", "errors": [Issue.to_dict()], "dropped"}``, plain JSON."""
        return {
            "ok": self.ok,
            "errors": [issue.to_dict() for issue in self.errors],
            "dropped": list(self.dropped),
        }


def _issue(rule: str, n: int | None) -> Issue:
    return Issue(rule, n, MESSAGES[rule])


def _excluded(app: App, quote: Quote) -> bool:
    try:
        return bool(app.exclusions.is_excluded(quote.url, quote.capture_ts))
    except ValueError:
        return True  # an address the ledger cannot read cannot be shown to be outside it


def validate(answer: Answer | Mapping[str, Any], app: App, mode: str) -> ValidationReport:
    """Check ``answer`` for serving in ``mode``; every rule, every failure (see ``RULES``).

    ``answer`` is an ``Answer`` or its ``to_dict()`` form, read through
    ``Answer.from_dict``. ``mode`` is the mode the answer is to be served in,
    which decides the licence context and whether the shared-mode ceilings
    apply (``cfg.quote_max_words``, ``quote_max_fraction``,
    ``quotes_per_result``, ``quotes_per_voice``). Quotes are read from the
    store by ``page_id``; the word ceiling is ``answer_extractive.word_ceiling``
    of the stored page. The opening is checked against the period quotes with
    text that no quote-level rule dropped, so an answer whose second page is
    dropped must open with ``NO_PERIOD_EVIDENCE``.

    Returns a ``ValidationReport``. Raises ``ValueError`` for a bad mode or an
    answer whose shape cannot be read (a missing or unknown key, a value of
    the wrong type, an unreadable window, a quote whose text holds no word:
    whatever ``Answer.from_dict`` refuses). The ledger's ``RuntimeError`` (a
    lost ledger file) propagates. Never sends a request, never changes the
    answer or the store, never repairs a quote.
    """
    context = gate_context(mode)
    if isinstance(answer, Answer):
        parsed = Answer.from_dict(answer.to_dict())
    elif isinstance(answer, Mapping):
        parsed = Answer.from_dict(answer)
    else:
        raise ValueError(f"answer must be an Answer or its dict form, got {type(answer).__name__}")
    store = app.store
    cfg = app.cfg
    window_from, window_to = parsed.window["from"], parsed.window["to"]

    errors: list[Issue] = []
    dropped: list[int] = []
    kept_period: list[Quote] = []
    per_page: Counter[int] = Counter()
    per_voice: Counter[str] = Counter()
    sections = (
        ("period", parsed.period, PERIOD_LABELS),
        ("later", parsed.later_copies, LATER_LABELS),
    )
    for section, quotes, allowed in sections:
        for quote in quotes:
            broken: list[str] = []
            page = store.get_page(quote.page_id)
            key = url_key(quote.url)
            if page is None or not key or url_key(page.url) != key:
                broken.append("unknown_page")
            stored = store.get_text(quote.page_id) if page is not None else ""
            if quote.text is not None and stored[quote.start : quote.end] != quote.text:
                broken.append("not_exact")
            if _excluded(app, quote):
                broken.append("excluded")
            if page is not None and not licences.gate([page], context, app.sources):
                broken.append("licence")
            if (
                period_label(quote.dateline, quote.capture_ts, window_from, window_to)
                != quote.label
            ):
                broken.append("label_mismatch")
            if quote.label not in allowed:
                broken.append("wrong_section")
            if mode == "shared":
                group = voice_group(quote)
                per_page[quote.page_id] += 1
                per_voice[group] += 1
                too_long = quote.text is not None and count_words(quote.text) > word_ceiling(
                    cfg, mode, count_words(stored)
                )
                if (
                    too_long
                    or per_page[quote.page_id] > cfg.quotes_per_result
                    or per_voice[group] > cfg.quotes_per_voice
                ):
                    broken.append("over_ceiling")
            errors.extend(_issue(rule, quote.n) for rule in broken)
            if broken:
                if quote.n not in dropped:
                    dropped.append(quote.n)
            elif section == "period":
                kept_period.append(quote)

    if parsed.opening != opening_for(kept_period):
        errors.append(_issue("opening", None))
    numbers = [quote.n for quote in (*parsed.period, *parsed.later_copies)]
    if numbers != list(range(1, len(numbers) + 1)):
        errors.append(_issue("numbering", None))
    return ValidationReport(ok=not errors, errors=errors, dropped=dropped)
