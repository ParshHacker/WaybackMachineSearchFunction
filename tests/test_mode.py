"""Tests for pastsearch.mode: the capability table, startup checks and the mode of one request."""

from __future__ import annotations

import dataclasses

import pytest

from pastsearch.config import Config
from pastsearch.mode import (
    FORWARDING_HEADERS,
    LOCAL,
    SHARED,
    Caps,
    capabilities,
    check_startup,
    has_forwarding_headers,
    is_loopback_client,
    request_mode,
)

PUBLIC_BIND = "a public bind requires a token"


@pytest.fixture
def local_cfg(cfg: Config) -> Config:
    """The test configuration with mode "local" on the default loopback bind."""
    return dataclasses.replace(cfg, mode="local")


# --------------------------------------------------------------- capabilities


def test_the_modes_are_the_ones_config_defines() -> None:
    from pastsearch import config, mode, voice

    assert mode.MODES is config.MODES is voice.MODES
    assert mode.MODES == (SHARED, LOCAL) == ("shared", "local")


def test_the_capability_table_snapshot() -> None:
    table = {mode: dataclasses.asdict(capabilities(mode)) for mode in (LOCAL, SHARED)}
    assert table == {
        "local": {
            "full_text": True,
            "host_as_of": True,
            "stored_playback": True,
            "queue_from_questions": True,
            "private_lanes": True,
            "remote_models": True,
            "verify_required": False,
        },
        "shared": {
            "full_text": False,
            "host_as_of": False,
            "stored_playback": False,
            "queue_from_questions": False,
            "private_lanes": False,
            "remote_models": False,
            "verify_required": True,
        },
    }


def test_caps_has_exactly_the_seven_flags_in_order() -> None:
    assert [f.name for f in dataclasses.fields(Caps)] == [
        "full_text",
        "host_as_of",
        "stored_playback",
        "queue_from_questions",
        "private_lanes",
        "remote_models",
        "verify_required",
    ]


def test_caps_is_frozen() -> None:
    caps = capabilities(SHARED)
    with pytest.raises(dataclasses.FrozenInstanceError):
        caps.full_text = True  # type: ignore[misc]


def test_the_vocabulary_strings() -> None:
    assert (SHARED, LOCAL) == ("shared", "local")


@pytest.mark.parametrize("mode", ["", "LOCAL", "Shared", "public", "local ", None, 1])
def test_capabilities_refuses_anything_but_the_two_modes(mode: object) -> None:
    with pytest.raises(ValueError):
        capabilities(mode)  # type: ignore[arg-type]


# ------------------------------------------------------------- request mode


def test_the_default_is_shared(cfg: Config) -> None:
    assert Config().mode == "shared"
    # Even a loopback request with the operator's token is shared by default.
    assert request_mode(cfg, {}, "127.0.0.1", True) == SHARED


@pytest.mark.parametrize("client", ["127.0.0.1", "127.8.9.10", "::1", "[::1]", "::ffff:127.0.0.1"])
def test_a_loopback_client_gets_local(local_cfg: Config, client: str) -> None:
    assert request_mode(local_cfg, {}, client, False) == LOCAL


@pytest.mark.parametrize(
    "client",
    ["192.168.1.20", "10.0.0.5", "203.0.113.7", "fe80::1", "2001:db8::1", "::ffff:10.0.0.1"],
)
def test_a_lan_client_without_the_operator_token_is_shared(local_cfg: Config, client: str) -> None:
    assert request_mode(local_cfg, {}, client, False) == SHARED


@pytest.mark.parametrize("client", ["192.168.1.20", "2001:db8::1", None, "testclient"])
def test_the_operator_token_from_another_address_gets_local(
    local_cfg: Config, client: str | None
) -> None:
    assert request_mode(local_cfg, {}, client, True) == LOCAL


@pytest.mark.parametrize("client", [None, "", "localhost", "testclient", "0.0.0.0", "::", "127.0"])
def test_a_missing_or_doubtful_client_host_is_not_loopback(
    local_cfg: Config, client: str | None
) -> None:
    assert is_loopback_client(client) is False
    assert request_mode(local_cfg, {}, client, False) == SHARED


@pytest.mark.parametrize("name", ["Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Real-IP"])
@pytest.mark.parametrize("spelling", [str, str.lower, str.upper])
def test_each_forwarding_header_alone_forces_shared(
    local_cfg: Config, name: str, spelling: object
) -> None:
    header = spelling(name)  # type: ignore[operator]
    for client, operator in (("127.0.0.1", False), ("::1", True), ("192.168.1.20", True)):
        assert request_mode(local_cfg, {header: "203.0.113.7"}, client, operator) == SHARED
    # The same request without the header is local, so the header alone made the change.
    assert request_mode(local_cfg, {}, "127.0.0.1", False) == LOCAL


def test_a_forwarding_header_with_an_empty_value_still_forces_shared(local_cfg: Config) -> None:
    assert request_mode(local_cfg, {"X-Forwarded-For": ""}, "127.0.0.1", True) == SHARED


@pytest.mark.parametrize(
    "name", ["Via", "X-Forwarded-Proto", "X-Forwarded-Port", "CF-Connecting-IP", "True-Client-IP"]
)
def test_other_proxy_markers_force_shared_too(local_cfg: Config, name: str) -> None:
    assert request_mode(local_cfg, {name: "x"}, "127.0.0.1", True) == SHARED


def test_ordinary_headers_leave_local_alone(local_cfg: Config) -> None:
    headers = {
        "Host": "127.0.0.1:8000",
        "User-Agent": "example-client/1.0",
        "Accept": "application/json",
        "Authorization": "Bearer example",
        "X-Requested-With": "fetch",
        "Origin": "http://127.0.0.1:8000",
    }
    assert request_mode(local_cfg, headers, "127.0.0.1", False) == LOCAL


def test_headers_may_be_pairs_of_text_or_bytes(local_cfg: Config) -> None:
    # A list of pairs, as an ASGI scope carries them (raw bytes, any case).
    assert request_mode(local_cfg, [(b"x-real-ip", b"203.0.113.7")], "::1", True) == SHARED
    assert request_mode(local_cfg, [("Forwarded", "for=203.0.113.7")], "::1", True) == SHARED
    assert request_mode(local_cfg, [(b"host", b"127.0.0.1")], "::1", False) == LOCAL
    assert request_mode(local_cfg, [], "::1", False) == LOCAL


def test_has_forwarding_headers() -> None:
    assert {"forwarded", "x-forwarded-for", "x-forwarded-host", "x-real-ip"} <= set(
        FORWARDING_HEADERS
    )
    assert has_forwarding_headers({"X-FORWARDED-FOR": "1"}) is True
    assert has_forwarding_headers({"X-Forwarded-Ssl": "on"}) is True  # any x-forwarded-*
    assert has_forwarding_headers({"Host": "example.com"}) is False


@pytest.mark.parametrize(
    ("headers", "client", "operator"),
    [
        (None, "127.0.0.1", False),
        ("x-real-ip", "127.0.0.1", False),
        ([("only-a-name",)], "127.0.0.1", False),
        ([(1, "x")], "127.0.0.1", False),
        ({}, 2130706433, False),
        ({}, "127.0.0.1", "yes"),
        ({}, "127.0.0.1", 1),
    ],
)
def test_request_mode_refuses_bad_input(
    local_cfg: Config, headers: object, client: object, operator: object
) -> None:
    with pytest.raises(ValueError):
        request_mode(local_cfg, headers, client, operator)  # type: ignore[arg-type]


def test_request_mode_refuses_a_config_with_an_unknown_mode(local_cfg: Config) -> None:
    broken = dataclasses.replace(local_cfg)
    broken.mode = "public"
    with pytest.raises(ValueError):
        request_mode(broken, {}, "127.0.0.1", True)


# ------------------------------------------------------------------ startup


@pytest.mark.parametrize("mode", [SHARED, LOCAL])
@pytest.mark.parametrize("bind", ["127.0.0.1", "::1", "localhost"])
def test_a_loopback_bind_starts_without_a_token(cfg: Config, mode: str, bind: str) -> None:
    config = dataclasses.replace(cfg, mode=mode, bind_host=bind)
    assert check_startup(config, False) == []
    assert check_startup(config, True) == []


@pytest.mark.parametrize("bind", ["0.0.0.0", "::", "192.168.1.5", "example.com"])
def test_a_public_bind_requires_a_token(cfg: Config, bind: str) -> None:
    config = dataclasses.replace(cfg, bind_host=bind)
    assert check_startup(config, False) == [PUBLIC_BIND]
    assert check_startup(config, True) == []


def test_local_mode_on_a_public_bind_without_a_token_is_refused(cfg: Config) -> None:
    config = dataclasses.replace(cfg, mode="local", bind_host="0.0.0.0")
    problems = check_startup(config, False)
    assert PUBLIC_BIND in problems
    assert any("local" in problem for problem in problems)
    assert len(problems) == 2


def test_local_mode_on_a_lan_bind_with_a_token_starts(cfg: Config) -> None:
    # The operator reaches local mode from another machine with their token.
    config = dataclasses.replace(cfg, mode="local", bind_host="192.168.1.5")
    assert check_startup(config, True) == []


def test_require_token_with_no_token_configured_is_a_problem(cfg: Config) -> None:
    config = dataclasses.replace(cfg, require_token=True)
    problems = check_startup(config, False)
    assert len(problems) == 1
    assert "require_token" in problems[0]
    assert check_startup(config, True) == []


def test_check_startup_reports_an_unknown_mode(cfg: Config) -> None:
    broken = dataclasses.replace(cfg)
    broken.mode = "public"
    problems = check_startup(broken, True)
    assert len(problems) == 1
    assert "mode" in problems[0]


@pytest.mark.parametrize("value", [None, 1, "yes"])
def test_check_startup_refuses_a_non_boolean_token_flag(cfg: Config, value: object) -> None:
    with pytest.raises(ValueError):
        check_startup(cfg, value)  # type: ignore[arg-type]


# ------------------------------------------------------- fixes from the M1a review


@pytest.mark.parametrize(
    "headers",
    [
        {"host": "attacker.example.com:8000"},  # DNS rebinding: the page's own name
        {"host": "attacker.example.com:8000", "origin": "http://attacker.example.com:8000"},
        [(b"host", b"127.0.0.1:8000"), (b"origin", b"https://attacker.example.net")],
        {"Host": "127.0.0.1:8000", "Origin": "null"},  # a sandboxed or file:// page
        {"Host": "localhost.example.org"},
        {"Host": "127.0.0.1:8000:9"},
        {"Host": "127.0.0.1@example.com"},
        [("Host", "127.0.0.1"), ("Host", "example.com")],  # every Host must be loopback
        {"Host": "127.0.0.1", "Origin": "http://127.0.0.1.example.com"},
        {"Host": "127.0.0.1", "Origin": "http://user@127.0.0.1"},
        {"Host": None},
    ],
)
def test_a_foreign_host_or_origin_is_shared_without_the_token(
    local_cfg: Config, headers: object
) -> None:
    assert request_mode(local_cfg, headers, "127.0.0.1", False) == SHARED  # type: ignore[arg-type]
    # The operator's token still grants local mode (no forwarding header).
    assert request_mode(local_cfg, headers, "127.0.0.1", True) == LOCAL  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Host": "localhost"},
        {"Host": "LOCALHOST:8000"},
        {"Host": "127.0.0.1"},
        {"Host": "127.1.2.3:80"},
        {"Host": "[::1]:8000", "Origin": "http://[::1]:8000"},
        {"Host": "localhost:8000", "Origin": "https://localhost"},
        [(b"host", b"127.0.0.1:8000"), (b"origin", b"http://127.0.0.1:8000")],
    ],
)
def test_a_request_addressed_to_this_machine_stays_local(
    local_cfg: Config, headers: object
) -> None:
    assert request_mode(local_cfg, headers, "127.0.0.1", False) == LOCAL  # type: ignore[arg-type]
    assert request_mode(local_cfg, headers, "203.0.113.7", False) == SHARED  # type: ignore[arg-type]
