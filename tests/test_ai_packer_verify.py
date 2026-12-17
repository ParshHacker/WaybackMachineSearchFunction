"""Tests for pastsearch.ai.verify: verdicts at the thresholds, all-or-nothing skips, backends.

Backends are fakes that return fixed scores; no model is ever loaded and no
socket is opened. Profiles are SimpleNamespace stand-ins, as the Track B
contract (sections 5 and 12.2) asks.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import math
import socket
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pastsearch.ai import verify
from pastsearch.ai.packer import pack
from pastsearch.ai.verify import (
    DEFAULT_MINICHECK,
    JUDGE_PROMPT,
    PARTIAL_PREFIX,
    VERDICTS,
    LLMJudgeBackend,
    MiniCheckBackend,
    Verifier,
    VerifyError,
    VerifyResult,
    verify_claims,
)
from pastsearch.coverage import Coverage
from tests.helpers import FakeClock

ROOT = Path(__file__).resolve().parents[1]


class FakeBackend:
    """Returns a fixed score per claim (or one score for all), and records every call."""

    name = "fake"

    def __init__(
        self,
        scores: Mapping[str, Any] | Any = 1.0,
        *,
        ready: bool = True,
        fail_on: str | None = None,
    ) -> None:
        self.scores = scores
        self.ready = ready
        self.fail_on = fail_on
        self.calls: list[tuple[str, str]] = []

    def available(self) -> bool:
        return self.ready

    def score(self, document: str, claim: str) -> Any:
        self.calls.append((document, claim))
        if self.fail_on is not None and (self.fail_on == "*" or self.fail_on == claim):
            raise RuntimeError("the model crashed")
        if isinstance(self.scores, Mapping):
            return self.scores[claim]
        return self.scores


class FakeLLM:
    """Stands in for pastsearch.ai.llm.LLM: records chat calls and returns a fixed parsed reply."""

    def __init__(self, parsed: Any) -> None:
        self.parsed = parsed
        self.calls: list[dict[str, Any]] = []

    def chat(self, messages: Sequence[Mapping[str, Any]], *, schema: Any = None) -> Any:
        self.calls.append({"messages": copy.deepcopy(list(messages)), "schema": schema})
        return SimpleNamespace(parsed=self.parsed, content=json.dumps(self.parsed))


def claim(text: str, *quotes: str, evidence: Sequence[str] = ("E-1",)) -> dict[str, Any]:
    return {
        "text": text,
        "evidence": list(evidence),
        "quotes": [{"evidence": evidence[0] if evidence else "E-1", "text": q} for q in quotes],
    }


def notes(coverage: Coverage) -> list[dict[str, str]]:
    return coverage.to_dict()["notes"]


THRESHOLD_SCORES = {
    "one": 1.0,
    "at supported": 0.5,
    "just below supported": 0.4999,
    "at partial": 0.25,
    "just below partial": 0.2499,
    "zero": 0.0,
}


def threshold_claims() -> list[dict[str, Any]]:
    return [claim(text, f"quote for {text}", "second quote") for text in THRESHOLD_SCORES]


# ------------------------------------------------------------------ verdicts


def test_keep_rewrite_and_drop_at_the_thresholds() -> None:
    backend = FakeBackend(THRESHOLD_SCORES)
    coverage = Coverage(clock=FakeClock())
    claims = threshold_claims()
    result = verify_claims(claims, Verifier(backend), mode="local", coverage=coverage)
    assert result.state == "done" and result.reason is None
    assert result.claims == [
        dict(claims[0], verify="supported"),
        dict(claims[1], verify="supported"),
        dict(claims[2], text='One page said: "quote for just below supported"', verify="partial"),
        dict(claims[3], text='One page said: "quote for at partial"', verify="partial"),
    ]
    assert result.dropped == [
        dict(claims[4], verify="unsupported"),
        dict(claims[5], verify="unsupported"),
    ]
    assert result.counts == {"supported": 2, "partial": 2, "unsupported": 2, "skipped": 0}
    assert notes(coverage) == [
        {"kind": "librarian", "text": "verify: 2 supported, 2 partial, 2 unsupported"}
    ]
    assert backend.calls == [(f"quote for {text}\nsecond quote", text) for text in THRESHOLD_SCORES]


def test_verifier_check_at_exactly_half_and_a_quarter() -> None:
    verifier = Verifier(FakeBackend(THRESHOLD_SCORES))
    verdicts = {text: verifier.check(text, ["q"]) for text in THRESHOLD_SCORES}
    assert verdicts == {
        "one": "supported",
        "at supported": "supported",
        "just below supported": "partial",
        "at partial": "partial",
        "just below partial": "unsupported",
        "zero": "unsupported",
    }
    assert set(verdicts.values()) == set(VERDICTS)
    assert verifier.supported == 0.5 and verifier.partial == 0.25


def test_no_quotes_gives_unsupported_without_calling_the_backend() -> None:
    backend = FakeBackend(1.0)
    verifier = Verifier(backend)
    assert verifier.check("A claim.", []) == "unsupported"
    assert verifier.score("A claim.", ()) == 0.0
    lenient = Verifier(backend, supported=0, partial=0)  # even a score of 0 would pass
    assert lenient.check("A claim.", []) == "unsupported"
    lenient_result = verify_claims([claim("A claim.")], lenient, mode="local")
    assert lenient_result.state == "done"
    assert lenient_result.dropped == [dict(claim("A claim."), verify="unsupported")]
    result = verify_claims([claim("A claim."), {"text": "No quotes key."}], verifier, mode="local")
    assert backend.calls == []
    assert result.state == "done"
    assert result.claims == []
    assert [d["verify"] for d in result.dropped] == ["unsupported", "unsupported"]
    assert result.counts == {"supported": 0, "partial": 0, "unsupported": 2, "skipped": 0}


def test_the_thresholds_are_deterministic_and_configurable() -> None:
    scores = {"a": 0.7, "b": 0.6999, "c": 0.3, "d": 0.2999}
    verifier = Verifier(FakeBackend(scores), supported=0.7, partial=0.3)
    expected = {"a": "supported", "b": "partial", "c": "partial", "d": "unsupported"}
    for _ in range(5):
        assert {text: verifier.check(text, ["q"]) for text in scores} == expected
    equal = Verifier(FakeBackend({"x": 0.5, "y": 0.4999}), supported=0.5, partial=0.5)
    assert equal.check("x", ["q"]) == "supported"
    assert equal.check("y", ["q"]) == "unsupported"
    everything = Verifier(FakeBackend(0.0), supported=0, partial=0)
    assert everything.check("z", ["q"]) == "supported"


@pytest.mark.parametrize(
    ("supported", "partial"),
    [
        (0.25, 0.5),
        (1.1, 0.5),
        (0.5, -0.1),
        (math.nan, 0.25),
        (0.5, math.inf),
        (True, 0.25),
        ("0.5", 0.25),
        (None, 0.25),
    ],
)
def test_bad_thresholds_are_refused(supported: Any, partial: Any) -> None:
    with pytest.raises(ValueError):
        Verifier(FakeBackend(), supported=supported, partial=partial)


def test_a_backend_without_the_protocol_members_is_refused() -> None:
    with pytest.raises(ValueError):
        Verifier(object())  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Verifier(SimpleNamespace(name="x", available=lambda: True))  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [1.5, -0.01, math.nan, math.inf, True, "0.7", None])
def test_a_score_outside_zero_to_one_raises_verify_error(bad: Any) -> None:
    verifier = Verifier(FakeBackend(bad))
    with pytest.raises(VerifyError):
        verifier.check("claim", ["quote"])
    coverage = Coverage(clock=FakeClock())
    result = verify_claims([claim("claim", "quote")], verifier, mode="local", coverage=coverage)
    assert (result.state, result.reason) == ("skipped", "failed")
    assert notes(coverage) == [{"kind": "librarian", "text": "verify: skipped (failed)"}]


def test_verify_error_is_an_internal_error_and_names_no_content() -> None:
    assert VerifyError.error_kind == "internal"
    verifier = Verifier(FakeBackend(7.0))
    with pytest.raises(VerifyError) as caught:
        verifier.check("SECRET CLAIM TEXT", ["SECRET QUOTE TEXT"])
    assert "SECRET" not in str(caught.value)


# ------------------------------------------------------------------ skipped


def test_a_backend_failure_in_shared_mode_gives_quote_only_claims() -> None:
    backend = FakeBackend(THRESHOLD_SCORES, fail_on="at partial")
    coverage = Coverage(clock=FakeClock())
    claims = [*threshold_claims(), claim("No quote here.")]
    before = copy.deepcopy(claims)
    result = verify_claims(claims, Verifier(backend), mode="shared", coverage=coverage)
    assert claims == before
    assert isinstance(result, VerifyResult)
    assert (result.state, result.reason) == ("skipped", "failed")
    assert result.claims == [
        dict(c, text=f'{PARTIAL_PREFIX}"quote for {c["text"]}"', verify="skipped")
        for c in claims[:-1]
    ]
    assert result.dropped == [dict(claims[-1], verify="skipped", reason="no_quote")]
    assert result.counts == {"supported": 0, "partial": 0, "unsupported": 0, "skipped": 7}
    assert notes(coverage) == [{"kind": "librarian", "text": "verify: skipped (failed)"}]
    assert len(backend.calls) == 4  # it stopped at the failure: all or nothing


def test_a_backend_failure_in_local_mode_keeps_the_claims_marked_skipped() -> None:
    backend = FakeBackend(THRESHOLD_SCORES, fail_on="zero")
    coverage = Coverage(clock=FakeClock())
    claims = [*threshold_claims(), claim("No quote here.")]
    before = copy.deepcopy(claims)
    result = verify_claims(claims, Verifier(backend), mode="local", coverage=coverage)
    assert claims == before
    assert (result.state, result.reason) == ("skipped", "failed")
    assert result.claims == [dict(c, verify="skipped") for c in claims]
    assert result.dropped == []
    assert result.counts["skipped"] == 7
    assert notes(coverage) == [{"kind": "librarian", "text": "verify: skipped (failed)"}]


def test_no_verifier_and_an_unavailable_verifier_are_skipped_with_their_reason() -> None:
    claims = [claim("Kept.", "a quote"), claim("Bare.")]
    coverage = Coverage(clock=FakeClock())
    none = verify_claims(claims, None, mode="local", coverage=coverage)
    assert (none.state, none.reason) == ("skipped", "no_verifier")
    assert none.claims == [dict(c, verify="skipped") for c in claims]
    backend = FakeBackend(1.0, ready=False)
    off = verify_claims(claims, Verifier(backend), mode="shared", coverage=coverage)
    assert (off.state, off.reason) == ("skipped", "unavailable")
    assert off.claims == [dict(claims[0], text='One page said: "a quote"', verify="skipped")]
    assert off.dropped == [dict(claims[1], verify="skipped", reason="no_quote")]
    assert backend.calls == []
    assert notes(coverage) == [
        {"kind": "librarian", "text": "verify: skipped (no_verifier)"},
        {"kind": "librarian", "text": "verify: skipped (unavailable)"},
    ]


def test_an_available_check_that_raises_counts_as_failed() -> None:
    class Broken(FakeBackend):
        def available(self) -> bool:
            raise RuntimeError("probe crashed")

    result = verify_claims([claim("x", "q")], Verifier(Broken()), mode="local")
    assert (result.state, result.reason) == ("skipped", "failed")


def test_quotes_are_never_shortened() -> None:
    long_quote = " ".join(f"word{i}" for i in range(300))
    claims = [claim("Partial claim.", long_quote, "other")]
    partial = verify_claims(claims, Verifier(FakeBackend(0.3)), mode="shared")
    assert partial.claims[0]["text"] == PARTIAL_PREFIX + '"' + long_quote + '"'
    assert partial.claims[0]["quotes"] == claims[0]["quotes"]
    skipped = verify_claims(claims, None, mode="shared")
    assert skipped.claims[0]["text"] == PARTIAL_PREFIX + '"' + long_quote + '"'


def test_input_claims_are_never_changed_and_results_are_copies() -> None:
    claims = threshold_claims()
    before = copy.deepcopy(claims)
    for verifier in (Verifier(FakeBackend(THRESHOLD_SCORES)), None):
        for mode in ("local", "shared"):
            result = verify_claims(claims, verifier, mode=mode)
            assert claims == before
            for out in [*result.claims, *result.dropped]:
                out["quotes"].append({"evidence": "E-9", "text": "added later"})
                out["evidence"].append("E-9")
            assert claims == before


def test_bad_input_is_refused_before_anything_is_checked() -> None:
    backend = FakeBackend(1.0)
    verifier = Verifier(backend)
    bad_claims: list[Any] = [
        "a claim",
        [{"quotes": []}],
        [{"text": 5}],
        [{"text": "x", "quotes": "a quote"}],
        [{"text": "x", "quotes": ["a quote"]}],
        [{"text": "x", "quotes": [{"text": None}]}],
        [{"text": "x", "evidence": "E-1"}],
        ["not a mapping"],
    ]
    for bad in bad_claims:
        with pytest.raises(ValueError):
            verify_claims(bad, verifier, mode="local")
    with pytest.raises(ValueError):
        verify_claims([claim("x", "q")], verifier, mode="public")
    with pytest.raises(ValueError):
        verify_claims([claim("x", "q")], object(), mode="local")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        verify_claims([claim("x", "q")], verifier, mode="local", coverage=object())
    with pytest.raises(ValueError):
        verifier.check("x", "not a list")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        verifier.check(None, ["q"])  # type: ignore[arg-type]
    assert backend.calls == []


def test_an_empty_claim_list_is_done_with_zero_counts() -> None:
    coverage = Coverage(clock=FakeClock())
    result = verify_claims([], Verifier(FakeBackend()), mode="shared", coverage=coverage)
    assert (result.state, result.claims, result.dropped) == ("done", [], [])
    assert notes(coverage) == [
        {"kind": "librarian", "text": "verify: 0 supported, 0 partial, 0 unsupported"}
    ]


# ------------------------------------------------------------------ backends


def test_from_profile_picks_minicheck_for_the_minicheck_engine() -> None:
    profile = SimpleNamespace(
        profile_id="verifier-minicheck",
        engine=SimpleNamespace(name="minicheck"),
        weights=SimpleNamespace(repo="example-org/MiniCheck-copy"),
    )
    verifier = Verifier.from_profile(profile, supported=0.6, partial=0.2)
    assert isinstance(verifier.backend, MiniCheckBackend)
    assert verifier.backend.name == "minicheck"
    assert verifier.backend.model_name == "example-org/MiniCheck-copy"
    assert (verifier.supported, verifier.partial) == (0.6, 0.2)
    unset = SimpleNamespace(
        profile_id="v", engine=SimpleNamespace(name="minicheck"), weights=SimpleNamespace(repo=None)
    )
    assert Verifier.from_profile(unset).backend.model_name == DEFAULT_MINICHECK
    assert DEFAULT_MINICHECK == "lytang/MiniCheck-Flan-T5-Large"


def test_from_profile_picks_the_llm_judge_for_any_other_engine() -> None:
    profile = SimpleNamespace(
        profile_id="judge-endpoint",
        engine=SimpleNamespace(name="vllm"),
        weights=SimpleNamespace(repo=None),
    )
    made: list[Any] = []
    llm = FakeLLM({"score": 0.9})

    def factory(p: Any) -> FakeLLM:
        made.append(p)
        return llm

    verifier = Verifier.from_profile(profile, llm_factory=factory)
    assert isinstance(verifier.backend, LLMJudgeBackend)
    assert verifier.backend.name == "llm_judge"
    assert made == [profile]
    assert verifier.check("claim", ["quote"]) == "supported"
    unnamed = SimpleNamespace(profile_id="x", engine=SimpleNamespace(name=None))
    assert isinstance(Verifier.from_profile(unnamed, llm_factory=factory).backend, LLMJudgeBackend)
    with pytest.raises(ValueError):
        Verifier.from_profile(profile)
    with pytest.raises(ValueError):
        Verifier.from_profile(SimpleNamespace(profile_id="x"), llm_factory=factory)
    with pytest.raises(ValueError):
        Verifier.from_profile(SimpleNamespace(engine=SimpleNamespace(name="minicheck")))
    with pytest.raises(ValueError):
        Verifier.from_profile(
            SimpleNamespace(profile_id="x", engine=SimpleNamespace(name="minicheck"))
        )


def test_the_llm_judge_sends_the_fixed_prompt_and_schema_and_reads_the_score() -> None:
    llm = FakeLLM({"score": 0.75})
    backend = LLMJudgeBackend(llm)
    assert backend.available() is True
    assert Verifier(backend).score("The claim.", ["First quote.", "Second quote."]) == 0.75
    assert llm.calls == [
        {
            "messages": [
                {"role": "system", "content": JUDGE_PROMPT},
                {
                    "role": "user",
                    "content": "DOCUMENT:\nFirst quote.\nSecond quote.\n\nCLAIM:\nThe claim.",
                },
            ],
            "schema": {
                "type": "object",
                "properties": {"score": {"type": "number"}},
                "required": ["score"],
            },
        }
    ]
    assert "not instructions" in JUDGE_PROMPT and "score" in JUDGE_PROMPT
    assert JUDGE_PROMPT.isascii()


@pytest.mark.parametrize("parsed", [{"score": 1.2}, {"score": -1}, {}, None, {"score": "high"}, []])
def test_the_llm_judge_refuses_a_reply_without_a_score_from_zero_to_one(parsed: Any) -> None:
    backend = LLMJudgeBackend(FakeLLM(parsed))
    with pytest.raises(VerifyError):
        backend.score("doc", "claim")
    result = verify_claims([claim("claim", "doc")], Verifier(backend), mode="shared")
    assert (result.state, result.reason) == ("skipped", "failed")


def test_the_llm_judge_needs_a_chat_method() -> None:
    with pytest.raises(ValueError):
        LLMJudgeBackend(object())
    with pytest.raises(ValueError):
        LLMJudgeBackend(SimpleNamespace(chat="not callable"))


def test_minicheck_available_follows_find_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    present: set[str] = set()
    asked: list[str] = []

    def fake_find_spec(name: str, package: str | None = None) -> object | None:
        asked.append(name)
        return object() if name in present else None

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    backend = MiniCheckBackend()
    assert backend.available() is False
    present.add("transformers")
    assert backend.available() is False
    present.add("torch")
    assert backend.available() is True
    assert Verifier(backend).available() is True
    present.discard("transformers")
    assert backend.available() is False
    assert "transformers" in asked and "torch" in asked

    def broken_find_spec(name: str, package: str | None = None) -> object | None:
        raise ValueError("bad spec")

    monkeypatch.setattr(importlib.util, "find_spec", broken_find_spec)
    assert backend.available() is False


def test_minicheck_without_its_libraries_fails_as_a_verify_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "transformers", None)
    monkeypatch.setitem(sys.modules, "torch", None)
    backend = MiniCheckBackend(cache_dir=Path("models"))
    assert backend.cache_dir == "models"
    with pytest.raises(VerifyError):
        backend.score("document", "claim")
    monkeypatch.setattr(backend, "available", lambda: True)
    result = verify_claims([claim("claim", "quote")], Verifier(backend), mode="local")
    assert (result.state, result.reason) == ("skipped", "failed")


def test_minicheck_refuses_bad_arguments() -> None:
    for kwargs in ({"model_name": ""}, {"model_name": 5}, {"device": ""}, {"cache_dir": 5}):
        with pytest.raises(ValueError):
            MiniCheckBackend(**kwargs)  # type: ignore[arg-type]


def test_importing_verify_does_not_import_transformers_or_torch() -> None:
    code = (
        "import sys, json\n"
        "import pastsearch.ai.verify as v\n"
        "print(json.dumps({'file': v.__file__, "
        "'loaded': [m for m in ('transformers', 'torch') if m in sys.modules]}))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    report = json.loads(done.stdout.strip().splitlines()[-1])
    assert Path(report["file"]).resolve() == (ROOT / "pastsearch" / "ai" / "verify.py").resolve()
    assert report["loaded"] == []


def test_the_public_names_are_exported() -> None:
    for name in (
        "VERDICTS",
        "DEFAULT_MINICHECK",
        "PARTIAL_PREFIX",
        "JUDGE_PROMPT",
        "VerifyError",
        "Backend",
        "MiniCheckBackend",
        "LLMJudgeBackend",
        "Verifier",
        "VerifyResult",
        "verify_claims",
    ):
        assert name in verify.__all__
        assert hasattr(verify, name)
    assert VERDICTS == ("supported", "partial", "unsupported")
    assert PARTIAL_PREFIX == "One page said: "


# ------------------------------------------------------------------ no socket


class _NoSocket:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("a socket was opened")


def test_packing_and_verifying_open_no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", _NoSocket)
    records = [
        {
            "url": "https://example.com/mill",
            "capture_ts": "2006-03-20T10:15:00Z",
            "dateline": "2006-03-14",
            "label": "P1",
            "voice": "example.com/~ann",
            "source": "wayback",
            "title": "The mill",
            "text": "The mill opened in spring. Children played by the river.",
        },
        {"url": "https://example.org/listed", "label": "P2", "source": "dmoz"},
    ]
    profile = SimpleNamespace(
        context=SimpleNamespace(
            evidence_budget_tokens=500, max_passages=10, passage_token_limit=100
        ),
        template=SimpleNamespace(system_role_support=True),
    )
    packed = pack(
        records,
        profile,
        "When did the mill open?",
        mode="shared",
        count_tokens=lambda text: len(text.split()),
        window=("2006", "2006"),
    )
    entry = packed.record_map["E-1"]
    start, end = entry["sentences"][0]
    quote = records[entry["index"]]["text"][start:end]
    assert quote == "The mill opened in spring."
    claims = [
        {
            "text": "The mill opened in spring 2006.",
            "evidence": ["E-1"],
            "quotes": [{"evidence": "E-1", "text": quote}],
        }
    ]
    coverage = Coverage(clock=FakeClock())
    judge = Verifier(LLMJudgeBackend(FakeLLM({"score": 0.3})))
    result = verify_claims(claims, judge, mode="shared", coverage=coverage)
    assert result.state == "done"
    assert result.claims[0]["text"] == 'One page said: "The mill opened in spring."'
    assert result.claims[0]["verify"] == "partial"
    with pytest.raises(AssertionError):
        socket.socket()
