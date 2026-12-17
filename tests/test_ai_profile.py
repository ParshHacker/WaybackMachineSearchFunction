"""Tests for pastsearch.ai.profile: reading, checking and linking model profiles (contract 11.1 to 11.3)."""

from __future__ import annotations

import dataclasses
import datetime
import re
import shutil
import socket
from pathlib import Path
from typing import Any

import pytest
import yaml

from pastsearch.ai import profile as P
from pastsearch.ai.profile import (
    PACKAGED_PROFILES,
    PREFIX_RESERVE_TOKENS,
    PROBLEM_CODES,
    Problem,
    Profile,
    check_fit,
    dump_profile,
    is_local_host,
    load_all,
    load_profile,
    parse_profile,
    resolve_fallback,
)
from tests.ai_profile_helpers import DELETE, edited, librarian_data, make, remote_data

EXAMPLE_COMMENT = "# Example profile. Numbers are not measured on any machine."
EXAMPLE_FILES = (
    "local-16gb-qwen3.5-9b.yaml",
    "local-24gb-qwen3.8-27b.yaml",
    "remote-example.yaml",
    "verifier-minicheck.yaml",
)


def _codes(problems: list[Problem]) -> list[str]:
    return [problem.code for problem in problems]


def _write(folder: Path, data: dict[str, Any], name: str | None = None) -> Path:
    path = folder / (name or f"{data['profile_id']}.yaml")
    path.write_text(yaml.safe_dump(data, sort_keys=True), encoding="utf-8", newline="\n")
    return path


def _rich_data() -> dict[str, Any]:
    """A librarian that sets a value in every kind of key, including dates and nested mappings."""
    return edited(
        librarian_data(),
        {
            "modalities": ["text", "image"],
            "known_quirks": ["forced thinking", "ümlaut in a note"],
            "fallback_profile_id": "test-fallback",
            "weights.repo": "example/model-small",
            "weights.size_bytes": 17_000_000_000,
            "weights.publisher_verified": True,
            "licence.id": "Apache-2.0",
            "licence.obligations": ["keep the notice"],
            "endpoint.api_key_env": "PASTSEARCH_TEST_KEY",
            "endpoint.retirement_date": datetime.date(2027, 6, 30),
            "endpoint.connect_timeout_s": 3,
            "engine.name": "vllm",
            "engine.launch_args": ["--max-model-len", "32768"],
            "context.measured_on": "2026-12-01",
            "context.effective_measured": 30000,
            "context.token_count_method": "server",
            "template.system_role_support": False,
            "template.stop_sequences": ["\n\nQUESTION"],
            "tools.mode": "native",
            "tools.arguments_as": "object",
            "reasoning.must_echo": True,
            "reasoning.control_values": {
                "chat_template_kwargs": {"enable_thinking": False},
                "levels": [1, 2.5, "x", None],
            },
            "reasoning.output_field_name": "reasoning",
            "structured_output": "json_schema",
            "cache.enable_flags": ["--enable-prefix-caching"],
            "sampling": {"temperature": 0.7, "top_p": 0.95, "seed": 42},
            "citation.max_unsupported_rate": 0.1,
            "measured_speed.decode_tok_s": 41.5,
            "measured_speed.hardware": "one 16 GB card",
            "measured_speed.date": datetime.date(2026, 12, 2),
            "price_per_million.input": 0,
            "eval_scores.date_fidelity": 1,
            "eval_scores.run_date": "2026-12-03",
        },
    )


# ------------------------------------------------------------------ packaged examples


def test_the_packaged_examples_load_and_fit_local_mode() -> None:
    profiles = load_all()
    assert list(profiles) == [
        "local-16gb-qwen3.5-9b",
        "local-24gb-qwen3.8-27b",
        "remote-example",
        "verifier-minicheck",
    ]
    for pid, profile in profiles.items():
        expected = (
            ["remote_not_opted_in", "remote_terms_unchecked", "remote_retention"]
            if pid == "remote-example"
            else []
        )
        assert _codes(check_fit(profile, "local")) == expected, pid


def test_load_all_of_none_reads_the_packaged_folder() -> None:
    assert PACKAGED_PROFILES == Path(P.__file__).parent / "profiles"
    assert load_all(None) == load_all(PACKAGED_PROFILES)


def test_the_packaged_examples_hold_the_values_the_contract_pins() -> None:
    profiles = load_all()
    small = profiles["local-16gb-qwen3.5-9b"]
    assert (small.role, small.family, small.served_model_name, small.location) == (
        "librarian",
        "qwen3.5",
        "Qwen/Qwen3.5-9B",
        "local",
    )
    assert small.endpoint.base_url == "http://localhost:8000/v1"
    assert small.engine.name == "vllm"
    assert (
        small.context.window_configured,
        small.context.evidence_budget_tokens,
        small.context.reasoning_reserve_tokens,
        small.context.max_output_tokens,
    ) == (32768, 20000, 4096, 2048)
    assert (small.tools.mode, small.tools.arguments_as, small.structured_output) == (
        "native",
        "object",
        "json_schema",
    )
    assert small.citation.verifier_profile_id == "verifier-minicheck"
    assert small.fallback_profile_id is None

    large = profiles["local-24gb-qwen3.8-27b"]
    assert large.served_model_name == "Qwen/Qwen3.8-27B"
    assert (
        large.context.window_configured,
        large.context.evidence_budget_tokens,
        large.context.reasoning_reserve_tokens,
        large.context.max_output_tokens,
    ) == (65536, 40000, 8192, 4096)
    assert large.fallback_profile_id == "local-16gb-qwen3.5-9b"

    verifier = profiles["verifier-minicheck"]
    assert (verifier.role, verifier.family, verifier.location) == ("verifier", "flan-t5", "local")
    assert verifier.served_model_name == verifier.weights.repo == "lytang/MiniCheck-Flan-T5-Large"
    assert (verifier.engine.name, verifier.licence.id) == ("minicheck", "MIT")

    remote = profiles["remote-example"]
    assert (remote.role, remote.location) == ("librarian", "remote")
    assert remote.endpoint.base_url == "https://api.example.com/v1"
    assert remote.endpoint.api_key_env == "PASTSEARCH_REMOTE_API_KEY"
    assert remote.remote.allow_remote_evidence is False
    assert remote.fallback_profile_id == "local-24gb-qwen3.8-27b"
    assert dataclasses.replace(remote.context, window_advertised=None) == dataclasses.replace(
        large.context, window_advertised=None
    )


@pytest.mark.parametrize("name", EXAMPLE_FILES)
def test_each_example_carries_the_comment_and_null_measured_fields(name: str) -> None:
    text = (PACKAGED_PROFILES / name).read_text(encoding="utf-8")
    assert text.splitlines()[0] == EXAMPLE_COMMENT
    profile = load_profile(PACKAGED_PROFILES / name)
    assert profile.profile_id == name.removesuffix(".yaml")
    assert profile.context.effective_measured is None
    assert profile.context.measured_on is None
    assert set(dataclasses.asdict(profile.measured_speed).values()) == {None}
    assert set(dataclasses.asdict(profile.eval_scores).values()) == {None}
    assert set(dataclasses.asdict(profile.price_per_million).values()) == {None}


def test_the_packaged_folder_holds_exactly_the_four_examples() -> None:
    assert sorted(p.name for p in PACKAGED_PROFILES.iterdir() if p.is_file()) == sorted(
        EXAMPLE_FILES
    )


# ------------------------------------------------------------------ round trip


def test_yaml_round_trip_gives_an_equal_profile(tmp_path: Path) -> None:
    profile = parse_profile(_rich_data())
    text = dump_profile(profile)
    assert text == yaml.safe_dump(profile.to_dict(), sort_keys=True, allow_unicode=True)
    path = tmp_path / "test-librarian.yaml"
    path.write_text(text, encoding="utf-8", newline="\n")
    again = load_profile(path)
    assert again == profile
    assert dump_profile(again) == text
    assert "ümlaut" in text  # allow_unicode keeps the text readable


@pytest.mark.parametrize("name", EXAMPLE_FILES)
def test_every_example_round_trips(name: str, tmp_path: Path) -> None:
    profile = load_profile(PACKAGED_PROFILES / name)
    path = tmp_path / name
    path.write_text(dump_profile(profile), encoding="utf-8", newline="\n")
    assert load_profile(path) == profile


def test_to_dict_has_every_key_with_plain_values() -> None:
    profile = parse_profile(_rich_data())
    shape = profile.to_dict()
    assert set(shape) == {f.name for f in dataclasses.fields(Profile)}
    assert set(shape["endpoint"]) == {f.name for f in dataclasses.fields(P.Endpoint)}
    assert shape["price_per_million"] == dataclasses.asdict(profile.price_per_million)
    assert shape["modalities"] == ["text", "image"]
    assert shape["reasoning"]["control_values"] == {
        "chat_template_kwargs": {"enable_thinking": False},
        "levels": [1, 2.5, "x", None],
    }
    assert type(shape["reasoning"]["control_values"]["chat_template_kwargs"]) is dict
    assert shape["sampling"] == {"temperature": 0.7, "top_p": 0.95, "seed": 42}
    assert type(shape["sampling"]) is dict
    assert parse_profile(shape) == profile


def test_defaults_follow_the_table() -> None:
    profile = make()
    assert profile.role == "librarian"
    assert profile.modalities == ("text",)
    assert profile.known_quirks == ()
    assert profile.endpoint.api_dialect == "chat_completions"
    assert profile.endpoint.connect_timeout_s == 5.0
    assert profile.endpoint.read_timeout_s == 120.0
    assert profile.context.max_passages == 40
    assert profile.context.passage_token_limit == 800
    assert profile.context.token_count_method == "ratio"
    assert profile.context.chars_per_token == 3.5
    assert profile.template.system_role_support is True
    assert profile.tools.mode == "none"
    assert profile.tools.empty_tool_call_policy == "retry_once"
    assert (profile.tools.max_tool_rounds, profile.tools.max_searches) == (4, 3)
    assert profile.tools.arguments_as == "string"
    assert profile.structured_output == "none"
    assert profile.cache.static_prefix_layout is True
    assert dict(profile.sampling) == {}
    assert dict(profile.reasoning.control_values) == {}
    assert (profile.citation.mode, profile.citation.exact_quote_check) == ("ids", True)
    assert profile.policy.answer_from_evidence_only is True
    assert profile.policy.prior_knowledge_policy == "forbid"
    assert profile.remote.allow_remote_evidence is False


def test_values_are_normalised_and_frozen() -> None:
    profile = parse_profile(_rich_data())
    assert profile.endpoint.retirement_date == "2027-06-30"
    assert profile.measured_speed.date == "2026-12-02"
    assert profile.endpoint.connect_timeout_s == 3.0
    assert isinstance(profile.endpoint.connect_timeout_s, float)
    assert isinstance(profile.eval_scores.date_fidelity, float)
    assert profile.sampling["seed"] == 42
    assert isinstance(profile.engine.launch_args, tuple)
    with pytest.raises(dataclasses.FrozenInstanceError):
        profile.endpoint.base_url = "http://localhost:9/v1"  # type: ignore[misc]
    with pytest.raises(TypeError):
        profile.reasoning.control_values["x"] = 1  # type: ignore[index]
    with pytest.raises(TypeError):
        profile.sampling["temperature"] = 1.0  # type: ignore[index]
    assert hash(profile) == hash(parse_profile(_rich_data()))


# ------------------------------------------------------------------ refusals


@pytest.mark.parametrize(
    "path",
    ["colour", "endpoint.colour", "context.window", "remote.host_box", "sampling.colour"],
)
def test_unknown_keys_are_refused_naming_the_path(path: str) -> None:
    with pytest.raises(ValueError, match=path.replace(".", r"\.")):
        make({path: 1})


def test_a_group_must_be_a_mapping() -> None:
    with pytest.raises(ValueError, match="endpoint must be a mapping"):
        parse_profile(edited(librarian_data(), {"endpoint": None}))
    with pytest.raises(ValueError, match="a profile must be a mapping"):
        parse_profile(["profile_version", 1])  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "path",
    [
        "api_key",
        "key",
        "endpoint.api_key",
        "endpoint.token",
        "remote.secret",
        "weights.password",
        "engine.Authorization",
        "engine.hf_token",
        "cache.access_key",
        "remote.client_secret",
        "remote.db_password",
        "reasoning.control_values.authorization",
        "reasoning.control_values.nested.session_token",
    ],
)
def test_secret_keys_are_refused_at_any_depth(path: str) -> None:
    with pytest.raises(ValueError) as caught:
        make({path: "hunter2-value"})
    message = str(caught.value)
    assert path in message
    assert "secret" in message
    assert "hunter2" not in message


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("family", "sk-live-abcdef"),
        ("known_quirks", ["fine", "  Bearer abcdef"]),
        ("weights.revision", "bearer abcdef"),
        ("reasoning.control_values", {"headers": {"x": "sk-abcdef"}}),
        ("reasoning.control_values", {"list": [["sk-abcdef"]]}),
    ],
)
def test_key_like_values_are_refused_without_echoing_them(path: str, value: Any) -> None:
    with pytest.raises(ValueError) as caught:
        make({path: value})
    message = str(caught.value)
    assert path.split(".")[0] in message
    assert "abcdef" not in message


def test_api_key_env_and_chars_per_token_are_not_secret_names() -> None:
    profile = make({"endpoint.api_key_env": "PASTSEARCH_KEY", "context.chars_per_token": 4})
    assert profile.endpoint.api_key_env == "PASTSEARCH_KEY"
    assert profile.context.chars_per_token == 4.0


@pytest.mark.parametrize(
    ("path", "flag"),
    [
        ("engine.launch_args", "--api-key"),
        ("engine.launch_args", "--api-key=abc123"),
        ("cache.enable_flags", "--api_key"),
    ],
)
def test_a_launch_flag_may_not_carry_a_key(path: str, flag: str) -> None:
    with pytest.raises(ValueError) as caught:
        make({path: ["--port", "8000", flag]})
    assert f"{path}[2]" in str(caught.value)
    assert "abc123" not in str(caught.value)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("profile_version", 2),
        ("profile_version", True),
        ("profile_version", "1"),
        ("profile_id", "Has Capitals"),
        ("profile_id", "-leading-dash"),
        ("profile_id", "a" * 65),
        ("profile_id", "ok\n"),
        ("role", "boss"),
        ("family", "   "),
        ("location", "elsewhere"),
        ("modalities", "text"),
        ("known_quirks", [""]),
        ("known_quirks", [3]),
        ("fallback_profile_id", "Not An Id"),
        ("weights.size_bytes", -1),
        ("weights.size_bytes", 1.5),
        ("weights.publisher_verified", "yes"),
        ("weights.publisher_verified", 1),
        ("endpoint.api_dialect", "soap"),
        ("endpoint.api_key_env", "lower_case"),
        ("endpoint.api_key_env", "1STARTS_WITH_DIGIT"),
        ("endpoint.connect_timeout_s", 0),
        ("endpoint.connect_timeout_s", True),
        ("endpoint.read_timeout_s", float("nan")),
        ("endpoint.read_timeout_s", float("inf")),
        ("endpoint.retirement_date", "2026-13-01"),
        ("endpoint.retirement_date", "15/12/2026"),
        ("endpoint.retirement_date", datetime.datetime(2026, 12, 15, 10, 0)),
        ("endpoint.retirement_date", 20261215),
        ("context.window_configured", True),
        ("context.window_configured", 0),
        ("context.window_configured", 1.5),
        ("context.max_passages", 0),
        ("context.max_passages", None),
        ("context.reasoning_reserve_tokens", -1),
        ("context.token_count_method", "guess"),
        ("context.chars_per_token", 0.0),
        ("tools.mode", "magic"),
        ("tools.empty_tool_call_policy", "ignore"),
        ("tools.max_tool_rounds", 0),
        ("tools.arguments_as", "list"),
        ("reasoning.control_values", ["not", "a", "mapping"]),
        ("reasoning.control_values", {"model": "other"}),
        ("reasoning.control_values", {"stream": True}),
        ("reasoning.control_values", {"x": float("nan")}),
        ("reasoning.control_values", {"when": datetime.date(2026, 1, 1)}),
        ("structured_output", "xml"),
        ("sampling", None),
        ("sampling", {"temperature": True}),
        ("sampling", {"temperature": "hot"}),
        ("sampling", {"top_p": float("nan")}),
        ("citation.mode", "footnotes"),
        ("citation.max_unsupported_rate", 1.5),
        ("citation.verifier_profile_id", "Bad Id"),
        ("policy.prior_knowledge_policy", "allow"),
        ("measured_speed.decode_tok_s", -1),
        ("price_per_million.output", -0.5),
        ("eval_scores.answer_accuracy", -0.1),
        ("eval_scores.citation_recall", 1.01),
    ],
)
def test_wrong_types_and_values_are_refused_naming_the_path(path: str, value: Any) -> None:
    with pytest.raises(ValueError) as caught:
        make({path: value})
    assert path.split(".")[0] in str(caught.value)


@pytest.mark.parametrize(
    "url",
    [
        "http://user:pw-12345@localhost:8000/v1",
        "http://user@localhost:8000/v1",
        "http://localhost:8000/v1?api=pw-12345",
        "http://localhost:8000/v1?",
        "http://localhost:8000/v1#pw-12345",
        "ftp://localhost/v1",
        "localhost:8000/v1",
        "/v1",
        "http:///v1",
        "http://localhost:99999/v1",
        "http://local host/v1",
        "",
    ],
)
def test_bad_base_urls_are_refused_without_echoing_them(url: str) -> None:
    with pytest.raises(ValueError) as caught:
        make({"endpoint.base_url": url})
    message = str(caught.value)
    assert "endpoint.base_url" in message
    assert "pw-12345" not in message


def test_an_https_base_url_with_a_port_and_path_is_kept() -> None:
    profile = make({"endpoint.base_url": "https://gpu.lan:8443/serving/v1"})
    assert profile.endpoint.base_url == "https://gpu.lan:8443/serving/v1"


@pytest.mark.parametrize(
    "path", ["profile_version", "profile_id", "family", "served_model_name", "location"]
)
def test_missing_required_keys_are_refused(path: str) -> None:
    with pytest.raises(ValueError, match=rf"{path}: required key is missing"):
        make({path: DELETE})


@pytest.mark.parametrize(
    "path",
    [
        "endpoint.base_url",
        "context.window_configured",
        "context.evidence_budget_tokens",
        "context.max_output_tokens",
    ],
)
def test_a_librarian_needs_its_endpoint_and_numbers(path: str) -> None:
    with pytest.raises(ValueError, match=re.escape(f"{path}: required when role is librarian")):
        make({path: None})


def test_a_minicheck_verifier_needs_only_its_weights() -> None:
    base = {
        "profile_version": 1,
        "profile_id": "v",
        "role": "verifier",
        "family": "flan-t5",
        "served_model_name": "example/checker",
        "location": "local",
        "engine": {"name": "minicheck"},
    }
    with pytest.raises(ValueError, match=r"weights\.repo: required when role is verifier"):
        parse_profile(base)
    assert parse_profile(edited(base, {"weights.repo": "example/checker"})).role == "verifier"


def test_another_verifier_needs_an_endpoint_and_numbers() -> None:
    base = {
        "profile_version": 1,
        "profile_id": "v",
        "role": "verifier",
        "family": "example",
        "served_model_name": "example/second-family",
        "location": "local",
        "weights": {"repo": "example/second-family"},
    }
    with pytest.raises(ValueError, match=r"endpoint\.base_url: required when role is verifier"):
        parse_profile(base)
    full = edited(
        base,
        {
            "endpoint.base_url": "http://localhost:8001/v1",
            "context.window_configured": 8192,
            "context.max_output_tokens": 256,
        },
    )
    assert parse_profile(full).endpoint.base_url == "http://localhost:8001/v1"
    with pytest.raises(
        ValueError, match=r"context\.max_output_tokens: required when role is verifier"
    ):
        parse_profile(edited(full, {"context.max_output_tokens": None}))


def test_an_embedder_needs_only_an_endpoint() -> None:
    base = {
        "profile_version": 1,
        "profile_id": "e",
        "role": "embedder",
        "family": "example",
        "served_model_name": "example/embedder",
        "location": "local",
    }
    with pytest.raises(ValueError, match=r"endpoint\.base_url: required when role is embedder"):
        parse_profile(base)
    profile = parse_profile(edited(base, {"endpoint.base_url": "http://localhost:8002/v1"}))
    assert profile.context.window_configured is None


def test_another_profile_version_is_named_before_its_unknown_keys() -> None:
    with pytest.raises(ValueError, match=r": profile_version must be 1$"):
        make({"profile_version": 2, "new_group": {"x": 1}})


def test_messages_start_with_where() -> None:
    with pytest.raises(ValueError, match=r"^my-file\.yaml: colour: unknown key$"):
        parse_profile(edited(librarian_data(), {"colour": 1}), where="my-file.yaml")


# ------------------------------------------------------------------ check_fit

_ALONE: dict[str, tuple[str, dict[str, Any], str, str | None]] = {
    "remote_in_shared_mode": ("remote", {}, "shared", None),
    "remote_not_opted_in": ("remote", {"remote.allow_remote_evidence": False}, "local", None),
    "remote_terms_unchecked": (
        "remote",
        {"remote.provider_terms_checked_on": None},
        "local",
        None,
    ),
    "remote_retention": ("remote", {"remote.provider_no_retention": False}, "local", None),
    "remote_endpoint_insecure": (
        "remote",
        {"endpoint.base_url": "http://api.example.com/v1"},
        "local",
        None,
    ),
    "local_endpoint_not_local": (
        "local",
        {"endpoint.base_url": "http://example.com/v1"},
        "local",
        None,
    ),
    "window_too_small": ("local", {"context.window_configured": 28191}, "local", None),
    "compaction_above_window": (
        "local",
        {"context.compaction_trigger_tokens": 32769},
        "local",
        None,
    ),
    "measured_context_too_small": ("local", {"context.effective_measured": 22047}, "local", None),
    "evidence_only_required": (
        "local",
        {"policy.answer_from_evidence_only": False},
        "shared",
        None,
    ),
    "endpoint_retired": (
        "local",
        {"endpoint.retirement_date": "2026-12-15"},
        "local",
        "2026-12-15",
    ),
}

# The same settings one step on the safe side of each boundary: no problem at all.
_JUST_FITS: dict[str, tuple[str, dict[str, Any], str, str | None]] = {
    "window_too_small": ("local", {"context.window_configured": 28192}, "local", None),
    "compaction_above_window": (
        "local",
        {"context.compaction_trigger_tokens": 32768},
        "local",
        None,
    ),
    "measured_context_too_small": ("local", {"context.effective_measured": 22048}, "local", None),
    "endpoint_retired": (
        "local",
        {"endpoint.retirement_date": "2026-12-16"},
        "local",
        "2026-12-15",
    ),
    "evidence_only_required": (
        "local",
        {"policy.answer_from_evidence_only": False},
        "local",
        None,
    ),
    "remote_in_shared_mode": ("remote", {}, "local", None),
}


def _case(base: str, changes: dict[str, Any]) -> Profile:
    return make(changes, remote_data() if base == "remote" else librarian_data())


def test_the_alone_table_covers_every_code() -> None:
    assert set(_ALONE) == set(PROBLEM_CODES)
    assert PREFIX_RESERVE_TOKENS == 2048
    assert P.PROFILE_VERSION == 1


@pytest.mark.parametrize("code", PROBLEM_CODES)
def test_each_check_fit_code_fires_alone(code: str) -> None:
    base, changes, mode, today = _ALONE[code]
    assert _codes(check_fit(_case(base, {}), mode, today=today)) == (
        ["remote_in_shared_mode"] if base == "remote" and mode == "shared" else []
    )
    problems = check_fit(_case(base, changes), mode, today=today)
    assert _codes(problems) == [code]
    assert problems[0].message


@pytest.mark.parametrize("code", sorted(_JUST_FITS))
def test_one_step_on_the_safe_side_gives_no_problem(code: str) -> None:
    base, changes, mode, today = _JUST_FITS[code]
    assert check_fit(_case(base, changes), mode, today=today) == []


def test_problems_come_in_code_order() -> None:
    profile = make(
        {
            "endpoint.base_url": "http://api.example.com/v1",
            "endpoint.retirement_date": "2026-01-01",
            "remote.allow_remote_evidence": False,
            "remote.provider_no_retention": False,
            "context.window_configured": 1000,
            "context.compaction_trigger_tokens": 2000,
            "context.effective_measured": 100,
            "policy.answer_from_evidence_only": False,
        },
        remote_data(),
    )
    assert _codes(check_fit(profile, "shared", today="2026-12-15")) == [
        "remote_in_shared_mode",
        "remote_not_opted_in",
        "remote_retention",
        "remote_endpoint_insecure",
        "window_too_small",
        "compaction_above_window",
        "measured_context_too_small",
        "evidence_only_required",
        "endpoint_retired",
    ]


def test_null_operands_never_fire_or_raise() -> None:
    embedder = parse_profile(
        {
            "profile_version": 1,
            "profile_id": "e",
            "role": "embedder",
            "family": "example",
            "served_model_name": "example/embedder",
            "location": "local",
            "endpoint": {"base_url": "http://localhost:8002/v1"},
            "context": {"compaction_trigger_tokens": 10, "effective_measured": 10},
        }
    )
    assert check_fit(embedder, "shared", today="2026-12-15") == []
    minicheck = load_all()["verifier-minicheck"]
    assert minicheck.endpoint.base_url is None
    assert check_fit(minicheck, "shared", today="2026-12-15") == []
    # A retirement date without a today never fires.
    assert check_fit(make({"endpoint.retirement_date": "2000-01-01"}), "local") == []


def test_window_too_small_is_for_librarians_only() -> None:
    verifier = parse_profile(
        {
            "profile_version": 1,
            "profile_id": "v",
            "role": "verifier",
            "family": "example",
            "served_model_name": "example/second-family",
            "location": "local",
            "endpoint": {"base_url": "http://localhost:8001/v1"},
            "context": {
                "window_configured": 100,
                "max_output_tokens": 50,
                "evidence_budget_tokens": 20000,
            },
        }
    )
    assert check_fit(verifier, "local") == []


@pytest.mark.parametrize("mode", ["Local", "public", "", None, 1])
def test_check_fit_refuses_an_unknown_mode(mode: Any) -> None:
    with pytest.raises(ValueError):
        check_fit(make(), mode)


@pytest.mark.parametrize("today", ["2026-12-32", "20261215", "2026-12-15T00:00:00Z", 2026])
def test_check_fit_refuses_a_bad_today(today: Any) -> None:
    with pytest.raises(ValueError, match="today"):
        check_fit(make(), "local", today=today)


def test_check_fit_refuses_what_is_not_a_profile() -> None:
    with pytest.raises(ValueError):
        check_fit(librarian_data(), "local")  # type: ignore[arg-type]


def test_problem_refuses_an_unknown_code() -> None:
    with pytest.raises(ValueError):
        Problem("made_up", "text")


def test_remote_example_fails_in_shared_mode_and_without_opt_in_terms_or_no_retention() -> None:
    remote = load_all()["remote-example"]
    assert _codes(check_fit(remote, "shared")) == [
        "remote_in_shared_mode",
        "remote_not_opted_in",
        "remote_terms_unchecked",
        "remote_retention",
    ]
    opted = parse_profile(
        edited(
            remote.to_dict(),
            {
                "remote.allow_remote_evidence": True,
                "remote.provider_terms_checked_on": "2026-12-10",
                "remote.provider_no_retention": True,
            },
        )
    )
    assert check_fit(opted, "local") == []
    assert _codes(check_fit(opted, "shared")) == ["remote_in_shared_mode"]


# ------------------------------------------------------------------ is_local_host


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "LOCALHOST",
        "localhost.",
        "app.localhost",
        "printer.local",
        "gpu-box.lan",
        "svc.cluster.internal",
        "nas.home.arpa",
        "gpu",
        "127.0.0.1",
        "127.8.9.10",
        "10.1.2.3",
        "172.16.0.1",
        "192.168.1.20",
        "169.254.10.1",
        "::1",
        "[::1]",
        "fe80::1",
        "fd12:3456::1",
        "::ffff:127.0.0.1",
        "::ffff:192.168.0.1",
    ],
)
def test_local_hosts(host: str) -> None:
    assert is_local_host(host) is True


@pytest.mark.parametrize(
    "host",
    [
        "example.com",
        "api.example.com",
        "example.local.com",
        "localhost.example.org",
        "8.8.8.8",
        "100.64.0.1",
        "2606:4700::1111",
        "::ffff:8.8.8.8",
        "",
        "bad host",
        "bad/host",
    ],
)
def test_hosts_that_are_not_local(host: str) -> None:
    assert is_local_host(host) is False


@pytest.mark.parametrize("host", [None, 127, b"localhost"])
def test_is_local_host_refuses_what_is_not_text(host: Any) -> None:
    with pytest.raises(ValueError):
        is_local_host(host)


# ------------------------------------------------------------------ load_profile and load_all


def test_load_profile_errors_name_the_file_but_not_its_folder_or_content(tmp_path: Path) -> None:
    bad = tmp_path / "broken.yaml"
    bad.write_text("profile_id: [unclosed\nsecret_line: pw-12345\n", encoding="utf-8")
    with pytest.raises(ValueError) as caught:
        load_profile(bad)
    message = str(caught.value)
    assert message.startswith("broken.yaml: not valid YAML")
    assert "pw-12345" not in message
    assert tmp_path.as_posix() not in message and str(tmp_path) not in message

    binary = tmp_path / "binary.yaml"
    binary.write_bytes(b"\xff\xfe\x00profile")
    with pytest.raises(ValueError, match="binary.yaml: a profile file must be UTF-8"):
        load_profile(binary)

    empty = tmp_path / "empty.yaml"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="empty.yaml: a profile must be a mapping"):
        load_profile(empty)

    with pytest.raises(ValueError, match="missing.yaml: the profile file could not be read"):
        load_profile(tmp_path / "missing.yaml")


def test_remote_paths_are_refused() -> None:
    with pytest.raises(ValueError, match="remote inputs are refused"):
        load_profile("https://example.com/profile.yaml")
    with pytest.raises(ValueError, match="remote inputs are refused"):
        load_all("https://example.com/profiles")


def test_load_all_reads_yaml_and_yml_in_name_order(tmp_path: Path) -> None:
    _write(tmp_path, edited(librarian_data(), {"profile_id": "b-second"}), "b-second.yml")
    _write(tmp_path, edited(librarian_data(), {"profile_id": "a-first"}))
    (tmp_path / "notes.txt").write_text("not a profile", encoding="utf-8")
    assert list(load_all(tmp_path)) == ["a-first", "b-second"]
    assert list(load_all(str(tmp_path))) == ["a-first", "b-second"]


def test_load_all_of_a_missing_folder_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="does not exist"):
        load_all(tmp_path / "nothing-here")


def test_load_all_of_an_empty_folder_is_empty(tmp_path: Path) -> None:
    assert load_all(tmp_path) == {}


def test_load_all_refuses_an_id_that_differs_from_the_file_stem(tmp_path: Path) -> None:
    _write(tmp_path, edited(librarian_data(), {"profile_id": "inside"}), "outside.yaml")
    with pytest.raises(ValueError, match="outside.yaml: profile_id inside differs"):
        load_all(tmp_path)


def test_load_all_refuses_a_duplicate_id(tmp_path: Path) -> None:
    data = edited(librarian_data(), {"profile_id": "twin"})
    _write(tmp_path, data, "twin.yaml")
    _write(tmp_path, data, "twin.yml")
    with pytest.raises(ValueError, match="twin.yml: profile_id twin is a duplicate"):
        load_all(tmp_path)


def test_load_all_refuses_unknown_fallback_and_verifier_ids(tmp_path: Path) -> None:
    _write(
        tmp_path,
        edited(
            librarian_data(),
            {
                "profile_id": "lonely",
                "fallback_profile_id": "ghost",
                "citation.verifier_profile_id": "phantom",
            },
        ),
    )
    with pytest.raises(ValueError) as caught:
        load_all(tmp_path)
    message = str(caught.value)
    assert "lonely: fallback_profile_id ghost names no loaded profile" in message
    assert "lonely: citation.verifier_profile_id phantom names no loaded profile" in message


def test_load_all_finds_a_fallback_cycle(tmp_path: Path) -> None:
    for pid, fallback in (("a", "b"), ("b", "c"), ("c", "a")):
        _write(
            tmp_path, edited(librarian_data(), {"profile_id": pid, "fallback_profile_id": fallback})
        )
    with pytest.raises(ValueError, match="fallback cycle through a, b, c") as caught:
        load_all(tmp_path)
    assert str(caught.value).count("fallback cycle") == 1


def test_load_all_finds_a_self_cycle(tmp_path: Path) -> None:
    _write(tmp_path, edited(librarian_data(), {"profile_id": "me", "fallback_profile_id": "me"}))
    with pytest.raises(ValueError, match="fallback cycle through me"):
        load_all(tmp_path)


def test_load_all_refuses_a_local_chain_that_reaches_a_remote_profile(tmp_path: Path) -> None:
    _write(tmp_path, edited(librarian_data(), {"profile_id": "near", "fallback_profile_id": "mid"}))
    _write(tmp_path, edited(librarian_data(), {"profile_id": "mid", "fallback_profile_id": "far"}))
    _write(tmp_path, edited(remote_data(), {"profile_id": "far"}))
    with pytest.raises(ValueError) as caught:
        load_all(tmp_path)
    message = str(caught.value)
    assert "near: a local profile falls back to the remote profile far" in message
    assert "mid: a local profile falls back to the remote profile far" in message


def test_load_all_lets_a_remote_profile_fall_back_to_a_local_one(tmp_path: Path) -> None:
    _write(tmp_path, edited(librarian_data(), {"profile_id": "near"}))
    _write(tmp_path, edited(remote_data(), {"profile_id": "far", "fallback_profile_id": "near"}))
    assert set(load_all(tmp_path)) == {"near", "far"}


def test_load_all_names_a_bad_file(tmp_path: Path) -> None:
    shutil.copy(PACKAGED_PROFILES / "verifier-minicheck.yaml", tmp_path)
    _write(tmp_path, edited(librarian_data(), {"profile_id": "bad", "colour": "red"}))
    with pytest.raises(ValueError, match=r"^bad\.yaml: colour: unknown key$"):
        load_all(tmp_path)


# ------------------------------------------------------------------ resolve_fallback


def _chain_profiles() -> dict[str, Profile]:
    """big -> remote -> mid -> small: a local start must skip the remote profile."""
    return {
        "big": make({"profile_id": "big", "fallback_profile_id": "remote"}),
        "remote": make({"profile_id": "remote", "fallback_profile_id": "mid"}, remote_data()),
        "mid": make({"profile_id": "mid", "fallback_profile_id": "small"}),
        "small": make({"profile_id": "small"}),
    }


def test_a_local_profile_never_falls_back_to_a_remote_one() -> None:
    profiles = _chain_profiles()
    found = resolve_fallback(profiles["big"], profiles, "local")
    assert found is not None and found.profile_id == "mid"


def test_a_remote_profile_falls_back_to_the_next_usable_profile() -> None:
    profiles = _chain_profiles()
    found = resolve_fallback(profiles["remote"], profiles, "local")
    assert found is not None and found.profile_id == "mid"


def test_is_up_and_check_fit_problems_move_the_walk_on() -> None:
    profiles = _chain_profiles()
    found = resolve_fallback(
        profiles["big"], profiles, "local", is_up=lambda p: p.profile_id != "mid"
    )
    assert found is not None and found.profile_id == "small"
    profiles["mid"] = make(
        {
            "profile_id": "mid",
            "fallback_profile_id": "small",
            "endpoint.retirement_date": "2026-12-01",
        }
    )
    found = resolve_fallback(profiles["big"], profiles, "local", today="2026-12-15")
    assert found is not None and found.profile_id == "small"
    found = resolve_fallback(profiles["big"], profiles, "local", today="2026-11-30")
    assert found is not None and found.profile_id == "mid"


def test_the_chain_ends_in_none_the_extractive_answer() -> None:
    profiles = _chain_profiles()
    assert resolve_fallback(profiles["small"], profiles, "local") is None
    assert resolve_fallback(profiles["big"], profiles, "local", is_up=lambda p: False) is None
    remote_start = profiles["remote"]
    assert resolve_fallback(remote_start, profiles, "shared", is_up=lambda p: False) is None


def test_the_shared_mode_walk_skips_profiles_that_do_not_fit() -> None:
    profiles = {
        "start": make({"profile_id": "start", "fallback_profile_id": "loose"}),
        "loose": make(
            {
                "profile_id": "loose",
                "fallback_profile_id": "strict",
                "policy.answer_from_evidence_only": False,
            }
        ),
        "strict": make({"profile_id": "strict"}),
    }
    found = resolve_fallback(profiles["start"], profiles, "shared")
    assert found is not None and found.profile_id == "strict"
    found = resolve_fallback(profiles["start"], profiles, "local")
    assert found is not None and found.profile_id == "loose"


def test_a_cycle_guard_stops_the_walk() -> None:
    profiles = {
        "a": make({"profile_id": "a", "fallback_profile_id": "b"}),
        "b": make({"profile_id": "b", "fallback_profile_id": "a"}),
    }
    assert resolve_fallback(profiles["a"], profiles, "local", is_up=lambda p: False) is None
    found = resolve_fallback(profiles["a"], profiles, "local")
    assert found is not None and found.profile_id == "b"


def test_resolve_fallback_never_returns_the_starting_profile() -> None:
    profiles = {"a": make({"profile_id": "a", "fallback_profile_id": "a"})}
    assert resolve_fallback(profiles["a"], profiles, "local") is None


def test_resolve_fallback_refuses_bad_input() -> None:
    profiles = _chain_profiles()
    with pytest.raises(ValueError, match="names no profile"):
        resolve_fallback(make({"fallback_profile_id": "ghost"}), profiles, "local")
    with pytest.raises(ValueError):
        resolve_fallback(profiles["big"], profiles, "everywhere")
    with pytest.raises(ValueError):
        resolve_fallback(profiles["big"], profiles, "local", today="tomorrow")


def test_the_packaged_chain_steps_down_a_tier_then_to_no_model() -> None:
    profiles = load_all()
    found = resolve_fallback(profiles["local-24gb-qwen3.8-27b"], profiles, "local")
    assert found is not None and found.profile_id == "local-16gb-qwen3.5-9b"
    assert resolve_fallback(profiles["local-16gb-qwen3.5-9b"], profiles, "local") is None
    found = resolve_fallback(profiles["remote-example"], profiles, "shared")
    assert found is not None and found.profile_id == "local-24gb-qwen3.8-27b"


# ------------------------------------------------------------------ no network


class _NoSocket:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("a socket was opened")


def test_no_socket_is_opened(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(socket, "socket", _NoSocket)
    profiles = load_all()
    for profile in profiles.values():
        check_fit(profile, "shared", today="2026-12-15")
    for pid in ("local-16gb-qwen3.5-9b", "verifier-minicheck"):
        (tmp_path / f"{pid}.yaml").write_text(dump_profile(profiles[pid]), encoding="utf-8")
    assert load_all(tmp_path)["local-16gb-qwen3.5-9b"] == profiles["local-16gb-qwen3.5-9b"]
    assert resolve_fallback(profiles["remote-example"], profiles, "local") is not None
