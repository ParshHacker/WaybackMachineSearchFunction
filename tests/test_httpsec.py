"""The gate, the settings, the security headers and the body readers (pastsearch/httpsec.py).

Everything runs offline: scopes are built by hand, the key store lives under
tmp_path with a fake clock, and the only real waits are 0.05 s (a body that
never completes).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from dataclasses import fields, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.types import Message, Receive, Scope, Send

from pastsearch import envelope, httpsec, keys, tools
from pastsearch.config import Config
from pastsearch.httpsec import (
    API_CSP,
    CROSS_SITE_MESSAGE,
    MAX_JSON_DEPTH,
    RATE_MESSAGE,
    SCOPE_CALLER_KEY,
    SCOPE_TAGS_KEY,
    SECURITY_HEADERS,
    UNAUTH_FORM,
    UNAUTH_INVALID,
    UNAUTH_REQUIRED,
    WWW_AUTHENTICATE,
    Caller,
    Gate,
    GateRefusal,
    SecurityHeadersMiddleware,
    ServerSettings,
    bounded_receive,
    cors_middleware,
    envelope_response,
    json_response,
    quiet_library_loggers,
    read_json_body,
    scope_tags,
    security_headers,
)
from pastsearch.keys import KeyStore
from tests.helpers import FakeClock
from tests.trackc_standins import OPERATOR_TOKEN, issue_token, make_app, make_keystore

ROUTE = "/v1/search"
LOOPBACK = ("127.0.0.1", 50000)
ELSEWHERE = ("203.0.113.5", 40000)
LOCAL_HOST = ("Host", "127.0.0.1:8000")
ONE_A_MINUTE = {
    "anonymous": {"per_minute": 1, "per_day": 0},
    "free": {"per_minute": 1, "per_day": 0},
    "operator": {"per_minute": 1, "per_day": 0},
}


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def make_cfg(tmp_path: Path, mode: str = "shared", **overrides: Any) -> Config:
    return Config(
        archive_root=tmp_path / "archive", models_root=tmp_path / "models", mode=mode, **overrides
    )


def make_scope(
    *headers: tuple[str, str], client: tuple[str, int] | None = ELSEWHERE, **extra: Any
) -> dict[str, Any]:
    return {
        "type": "http",
        "method": "GET",
        "path": ROUTE,
        "query_string": b"",
        "headers": [
            (name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in headers
        ],
        "client": client,
        **extra,
    }


def bearer(token: str) -> tuple[str, str]:
    return ("Authorization", f"Bearer {token}")


@pytest.fixture
def keystore(tmp_path: Path) -> Iterator[KeyStore]:
    """A key store that knows the operator's token; every plan unlimited."""
    store = make_keystore(tmp_path)
    yield store
    store.close()


@pytest.fixture
def bare_keystore(tmp_path: Path) -> Iterator[KeyStore]:
    """A key store with no token of any kind: the only case in which loopback alone is local."""
    store = make_keystore(tmp_path, operator_token=None)
    yield store
    store.close()


def refusal_of(gate: Gate, scope: dict[str, Any], route: str = ROUTE) -> GateRefusal:
    with pytest.raises(GateRefusal) as caught:
        run(gate.admit(scope, route))
    return caught.value


# ------------------------------------------------------------ ServerSettings


def test_settings_defaults() -> None:
    settings = ServerSettings()
    assert settings.max_body_bytes == 262144
    assert settings.deadline_seconds == 90.0
    assert settings.queue_max == 32
    assert settings.caller_concurrency == 4
    assert settings.caller_upstream_per_day == 100
    assert settings.connection_max == 200
    assert settings.cors_origins == ()
    assert settings.openai_extractive_modes == ("shared", "local")
    assert settings.openai_librarian_modes == ("local",)
    assert settings.trusted_proxies == ("127.0.0.1",)
    assert settings.notice is None and settings.examples == ()


def test_settings_from_the_existing_config_are_the_defaults(tmp_path: Path) -> None:
    assert ServerSettings.from_config(make_cfg(tmp_path)) == ServerSettings()


def test_settings_from_a_config_with_every_new_field() -> None:
    cfg = SimpleNamespace(
        api_max_body_bytes=4096,
        api_deadline_seconds=12,
        api_queue_max=5,
        api_caller_concurrency=2,
        api_caller_upstream_per_day=0,
        api_connection_max=50,
        cors_origins=["https://site.example.com", "http://[2001:db8::1]:8080"],
        openai_extractive_modes=["local"],
        openai_librarian_modes=[],
        trusted_proxies=["10.0.0.0/8", "::1"],
    )
    settings = ServerSettings.from_config(cfg)
    assert settings.max_body_bytes == 4096
    assert settings.deadline_seconds == 12.0 and isinstance(settings.deadline_seconds, float)
    assert (settings.queue_max, settings.caller_concurrency) == (5, 2)
    assert settings.caller_upstream_per_day == 0 and settings.connection_max == 50
    assert settings.cors_origins == ("https://site.example.com", "http://[2001:db8::1]:8080")
    assert settings.openai_extractive_modes == ("local",)
    assert settings.openai_librarian_modes == ()
    assert settings.trusted_proxies == ("10.0.0.0/8", "::1")


def test_settings_overrides_win_and_unknown_ones_are_refused(tmp_path: Path) -> None:
    example = {"query": "zebra crossings", "date_from": "2005", "date_to": None}
    settings = ServerSettings.from_config(
        make_cfg(tmp_path), queue_max=3, notice="The data here is invented.", examples=[example]
    )
    assert settings.queue_max == 3 and settings.notice == "The data here is invented."
    assert [dict(item) for item in settings.examples] == [example]
    with pytest.raises(TypeError):
        settings.examples[0]["query"] = "changed"  # type: ignore[index]
    with pytest.raises(ValueError, match="not a field"):
        ServerSettings.from_config(make_cfg(tmp_path), quue_max=3)


SECRETISH = "zebra-crossings-1999"

BAD_SETTINGS: list[tuple[str, Any]] = [
    ("max_body_bytes", 1023),
    ("max_body_bytes", 16777217),
    ("max_body_bytes", True),
    ("max_body_bytes", "4096"),
    ("deadline_seconds", 0),
    ("deadline_seconds", 600.5),
    ("deadline_seconds", float("nan")),
    ("deadline_seconds", float("inf")),
    ("deadline_seconds", True),
    ("deadline_seconds", "90"),
    ("queue_max", 0),
    ("queue_max", 1001),
    ("queue_max", False),
    ("caller_concurrency", 0),
    ("caller_concurrency", 1001),
    ("caller_upstream_per_day", -1),
    ("caller_upstream_per_day", 1000001),
    ("caller_upstream_per_day", True),
    ("connection_max", 7),
    ("connection_max", 100001),
    ("cors_origins", ("*",)),
    ("cors_origins", (f"https://{SECRETISH}.example.com/path",)),
    ("cors_origins", ("ftp://site.example.com",)),
    ("cors_origins", "https://site.example.com"),
    ("cors_origins", (7,)),
    ("openai_extractive_modes", ("shared", SECRETISH)),
    ("openai_librarian_modes", ("everywhere",)),
    ("openai_librarian_modes", "local"),
    ("trusted_proxies", (f"{SECRETISH}.example.com",)),
    ("trusted_proxies", ("*",)),
    ("trusted_proxies", (None,)),
    ("notice", ""),
    ("notice", "   "),
    ("notice", f"{SECRETISH}\nsecond line"),
    ("notice", "x" * 301),
    ("notice", 7),
    ("notice", f"{SECRETISH}\tafter a tab"),
    ("notice", f"{SECRETISH}\x1b[2J"),
    ("notice", "ends with a delete\x7f"),
    ("examples", [{"query": SECRETISH}]),
    ("examples", [{"query": "", "date_from": None, "date_to": None}]),
    ("examples", [{"query": "x" * 201, "date_from": None, "date_to": None}]),
    ("examples", [{"query": SECRETISH, "date_from": "not a date", "date_to": None}]),
    ("examples", [{"query": SECRETISH, "date_from": None, "date_to": 2005}]),
    ("examples", [{"query": "q", "date_from": None, "date_to": None}] * 7),
    ("examples", "zebra"),
    ("examples", [SECRETISH]),
]


@pytest.mark.parametrize(("name", "value"), BAD_SETTINGS)
def test_settings_refuse_a_bad_value_naming_the_field_only(name: str, value: Any) -> None:
    with pytest.raises(ValueError) as caught:
        ServerSettings(**{name: value})
    message = str(caught.value)
    assert name in message
    assert SECRETISH not in message and "not a date" not in message and "everywhere" not in message


def test_a_notice_the_settings_accept_is_one_the_runner_accepts(tmp_path: Path) -> None:
    # The settings' rule may be the stricter of the two, never the looser: a notice that passed
    # here and was refused by the runner would stop the server at start with the wrong message.
    accepted = ["The data here is invented.", "x" * 300, "caf\u00e9 archive", " padded "]
    refused = ["a\tb", "a\x00b", "a\x1fb", "a\x7fb", "a\nb", "a\rb", "a\u2028b", "a\x85b"]
    app, _server = make_app(tmp_path)
    try:
        for notice in accepted:
            assert ServerSettings(notice=notice).notice == notice
            runner = tools.ToolRunner(app, tools.ToolRegistry(), notice=notice)
            runner.close()
        for notice in refused:
            with pytest.raises(ValueError, match="notice"):
                ServerSettings(notice=notice)
    finally:
        app.close()


def test_settings_accept_the_edges() -> None:
    settings = ServerSettings(
        max_body_bytes=1024,
        deadline_seconds=600,
        queue_max=1000,
        caller_concurrency=1,
        caller_upstream_per_day=1000000,
        connection_max=8,
        cors_origins=["http://localhost:3000"],
        openai_extractive_modes=[],
        trusted_proxies=["192.0.2.0/24"],
        notice="x" * 300,
        examples=[{"query": "q", "date_from": "2005-06", "date_to": "20051231235959"}] * 6,
    )
    assert settings.cors_origins == ("http://localhost:3000",) and len(settings.examples) == 6
    assert {field.name for field in fields(ServerSettings)} >= {"notice", "examples"}


# ---------------------------------------------------------------- Gate.admit


def test_no_token_on_a_shared_server_is_anonymous(tmp_path: Path, keystore: KeyStore) -> None:
    caller = run(Gate(make_cfg(tmp_path), keystore).admit(make_scope(), ROUTE))
    assert caller.mode == "shared" and caller.identity is None
    assert caller.token_presented is False and caller.is_operator is False
    assert caller.client_ip == ELSEWHERE[0]


def test_loopback_on_a_local_server_without_any_token_is_the_operator(
    tmp_path: Path, bare_keystore: KeyStore
) -> None:
    gate = Gate(make_cfg(tmp_path, "local"), bare_keystore)
    caller = run(gate.admit(make_scope(LOCAL_HOST, client=LOOPBACK), ROUTE))
    assert caller.mode == "local"
    assert caller.identity == keys.TokenInfo(0, "operator", "operator", None, False)
    assert caller.token_presented is False and caller.is_operator is False
    assert caller.key is None


def test_headers_can_only_take_local_mode_away(tmp_path: Path, bare_keystore: KeyStore) -> None:
    gate = Gate(make_cfg(tmp_path, "local"), bare_keystore)
    proxied = make_scope(LOCAL_HOST, ("X-Forwarded-For", "203.0.113.9"), client=LOOPBACK)
    assert run(gate.admit(proxied, ROUTE)).mode == "shared"
    rebound = make_scope(("Host", "attacker.example.com"), client=LOOPBACK)
    caller = run(gate.admit(rebound, ROUTE))
    assert caller.mode == "shared" and caller.identity is None
    not_loopback = make_scope(LOCAL_HOST, client=ELSEWHERE)
    assert run(gate.admit(not_loopback, ROUTE)).mode == "shared"
    no_client = make_scope(LOCAL_HOST, client=None)
    caller = run(gate.admit(no_client, ROUTE))
    assert caller.mode == "shared" and caller.client_ip is None


def test_once_a_token_exists_loopback_alone_is_shared(tmp_path: Path, keystore: KeyStore) -> None:
    # mode.request_mode with tokens_configured (review finding gates-07): a reverse proxy that
    # adds no header looks exactly like this request, so it must not be local.
    gate = Gate(make_cfg(tmp_path, "local"), keystore)
    caller = run(gate.admit(make_scope(LOCAL_HOST, client=LOOPBACK), ROUTE))
    assert caller.mode == "shared" and caller.identity is None and caller.key is not None
    # The control: the same request with the operator's token is local.
    with_token = make_scope(LOCAL_HOST, bearer(OPERATOR_TOKEN), client=LOOPBACK)
    assert run(gate.admit(with_token, ROUTE)).mode == "local"


def test_an_issued_token_alone_also_ends_loopback_local_mode(
    tmp_path: Path, bare_keystore: KeyStore
) -> None:
    gate = Gate(make_cfg(tmp_path, "local"), bare_keystore)
    scope = make_scope(LOCAL_HOST, client=LOOPBACK)
    assert run(gate.admit(scope, ROUTE)).mode == "local"
    issue_token(bare_keystore)
    assert run(gate.admit(scope, ROUTE)).mode == "shared"


def test_the_operator_token_gives_local_mode_from_elsewhere(
    tmp_path: Path, keystore: KeyStore
) -> None:
    gate = Gate(make_cfg(tmp_path, "local"), keystore)
    caller = run(gate.admit(make_scope(bearer(OPERATOR_TOKEN), client=ELSEWHERE), ROUTE))
    assert caller.mode == "local" and caller.is_operator is True and caller.token_presented is True
    assert caller.identity == keys.TokenInfo(0, "operator", "operator", None, False)
    assert caller.key is None
    # Through a proxy the token is still accepted, and the request is shared.
    proxied = make_scope(bearer(OPERATOR_TOKEN), ("Via", "1.1 proxy"), client=ELSEWHERE)
    caller = run(gate.admit(proxied, ROUTE))
    assert caller.mode == "shared" and caller.is_operator is True
    # On a shared configuration the operator's token never gives local mode.
    shared = Gate(make_cfg(tmp_path), keystore)
    assert run(shared.admit(make_scope(bearer(OPERATOR_TOKEN)), ROUTE)).mode == "shared"


def test_an_issued_token_gives_its_plan(tmp_path: Path, keystore: KeyStore) -> None:
    token = issue_token(keystore)
    gate = Gate(make_cfg(tmp_path, "local"), keystore)
    for header in (bearer(token), ("authorization", f"bearer   {token}  ")):
        caller = run(gate.admit(make_scope(LOCAL_HOST, header, client=LOOPBACK), ROUTE))
        assert caller.identity is not None and caller.identity.plan == "free"
        assert caller.identity.id >= 1 and caller.key == f"t{caller.identity.id}"
        assert caller.token_presented is True and caller.is_operator is False
        assert caller.mode == "shared"  # only the operator's own token gives local mode


@pytest.mark.parametrize(
    ("headers", "message"),
    [
        ([("Authorization", "Bearer not-a-token-anyone-issued")], UNAUTH_INVALID),
        ([bearer(OPERATOR_TOKEN), bearer(OPERATOR_TOKEN)], UNAUTH_FORM),
        ([("Authorization", "Basic dXNlcjpwYXNz")], UNAUTH_FORM),
        ([("Authorization", "Bearer ")], UNAUTH_FORM),
        ([("Authorization", "Bearer")], UNAUTH_FORM),
        ([("Authorization", "Bearer two words")], UNAUTH_FORM),
        ([("Authorization", "Bearer " + "x" * 513)], UNAUTH_FORM),
        ([("Authorization", "Bearer café-token")], UNAUTH_FORM),
    ],
)
def test_a_bad_authorization_header_is_401_never_anonymous(
    tmp_path: Path, keystore: KeyStore, headers: list[tuple[str, str]], message: str
) -> None:
    refusal = refusal_of(Gate(make_cfg(tmp_path), keystore), make_scope(*headers))
    assert refusal.envelope["error"]["kind"] == "unauthorized"
    assert refusal.envelope["error"]["message"] == message
    assert refusal.headers == {"WWW-Authenticate": WWW_AUTHENTICATE}
    response = refusal.response()
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Bearer realm="pastsearch"'
    body = response.body.decode()
    assert OPERATOR_TOKEN not in body and "not-a-token" not in body and "dXNlcjpwYXNz" not in body
    assert str(refusal) == "unauthorized"


def test_a_revoked_token_is_refused(tmp_path: Path, keystore: KeyStore) -> None:
    token = issue_token(keystore)
    gate = Gate(make_cfg(tmp_path), keystore)
    caller = run(gate.admit(make_scope(bearer(token)), ROUTE))
    assert caller.identity is not None and keystore.revoke(caller.identity.id)
    refusal = refusal_of(gate, make_scope(bearer(token)))
    assert refusal.envelope["error"]["message"] == UNAUTH_INVALID


def test_require_token_refuses_a_request_without_one(tmp_path: Path, keystore: KeyStore) -> None:
    gate = Gate(make_cfg(tmp_path, require_token=True), keystore)
    refusal = refusal_of(gate, make_scope())
    assert refusal.envelope["error"] == {
        "kind": "unauthorized",
        "message": UNAUTH_REQUIRED,
        "retry_after_s": None,
    }
    assert refusal.headers == {"WWW-Authenticate": WWW_AUTHENTICATE}
    assert run(gate.admit(make_scope(bearer(issue_token(keystore))), ROUTE)).mode == "shared"


def test_the_plan_limit_is_enforced_with_retry_after(tmp_path: Path) -> None:
    clock = FakeClock()
    store = make_keystore(tmp_path, plans=ONE_A_MINUTE, clock=clock)
    try:
        gate = Gate(make_cfg(tmp_path), store)
        assert run(gate.admit(make_scope(), ROUTE)).mode == "shared"
        refusal = refusal_of(gate, make_scope(), "/v1/fetch")  # the limit covers all routes
        assert refusal.envelope["error"] == {
            "kind": "rate_limited",
            "message": RATE_MESSAGE,
            "retry_after_s": 60,
        }
        assert refusal.headers == {"Retry-After": "60"}
        response = refusal.response()
        assert response.status_code == 429 and response.headers["retry-after"] == "60"
        clock.advance(60)
        assert run(gate.admit(make_scope(), ROUTE)).mode == "shared"
    finally:
        store.close()


def test_a_route_outside_the_route_names_is_a_programming_error(
    tmp_path: Path, keystore: KeyStore
) -> None:
    gate = Gate(make_cfg(tmp_path), keystore)
    for route in ("/v1/search?query=zebra", "/v1/nope", "", None):
        with pytest.raises(ValueError) as caught:
            run(gate.admit(make_scope(), route))  # type: ignore[arg-type]
        assert "zebra" not in str(caught.value)
    assert ROUTE in tools.route_names()


def test_a_gate_refuses_an_unknown_configured_mode(tmp_path: Path, keystore: KeyStore) -> None:
    with pytest.raises(ValueError):
        Gate(SimpleNamespace(mode="everywhere", require_token=False), keystore)  # type: ignore[arg-type]


# ----------------------------------------------------------------- cross-site


def local_scope(*headers: tuple[str, str]) -> dict[str, Any]:
    return make_scope(LOCAL_HOST, *headers, client=LOOPBACK)


@pytest.mark.parametrize("site", ["cross-site", "same-site", "Cross-Site ", "anything-else"])
def test_a_cross_site_browser_request_is_refused_in_local_mode(
    tmp_path: Path, bare_keystore: KeyStore, site: str
) -> None:
    gate = Gate(make_cfg(tmp_path, "local"), bare_keystore)
    refusal = refusal_of(gate, local_scope(("Sec-Fetch-Site", site)))
    assert refusal.envelope["error"] == {
        "kind": "forbidden_mode",
        "message": CROSS_SITE_MESSAGE,
        "retry_after_s": None,
    }
    assert refusal.response().status_code == 403 and refusal.headers == {}
    # The same holds when the browser also names the page that made the request.
    with_referer = local_scope(("Sec-Fetch-Site", site), ("Referer", "https://other.example.net/"))
    assert refusal_of(gate, with_referer).envelope["error"]["message"] == CROSS_SITE_MESSAGE


@pytest.mark.parametrize(
    "headers", [[("Sec-Fetch-Site", "same-origin")], [("Sec-Fetch-Site", "none")], []]
)
def test_the_operators_own_browser_requests_are_local(
    tmp_path: Path, bare_keystore: KeyStore, headers: list[tuple[str, str]]
) -> None:
    gate = Gate(make_cfg(tmp_path, "local"), bare_keystore)
    assert run(gate.admit(local_scope(*headers), ROUTE)).mode == "local"


def test_the_operator_token_is_admitted_even_when_marked_cross_site(
    tmp_path: Path, keystore: KeyStore
) -> None:
    gate = Gate(make_cfg(tmp_path, "local"), keystore)
    scope = local_scope(("Sec-Fetch-Site", "cross-site"), bearer(OPERATOR_TOKEN))
    assert run(gate.admit(scope, ROUTE)).mode == "local"


def test_the_cross_site_mark_changes_nothing_on_a_shared_request(
    tmp_path: Path, keystore: KeyStore, bare_keystore: KeyStore
) -> None:
    marked = ("Sec-Fetch-Site", "cross-site")
    # A shared configuration.
    shared = Gate(make_cfg(tmp_path), keystore)
    assert run(shared.admit(make_scope(marked), ROUTE)).mode == "shared"
    assert run(shared.admit(local_scope(marked), ROUTE)).mode == "shared"
    # A local configuration, but a request that is shared for another reason.
    local = Gate(make_cfg(tmp_path, "local"), bare_keystore)
    proxied = local_scope(marked, ("X-Forwarded-For", "203.0.113.9"))
    assert run(local.admit(proxied, ROUTE)).mode == "shared"
    assert (
        run(local.admit(make_scope(LOCAL_HOST, marked, client=ELSEWHERE), ROUTE)).mode == "shared"
    )
    # With an Origin the request was already judged by request_mode: shared, not refused.
    with_origin = local_scope(marked, ("Origin", "https://other.example.net"))
    assert run(local.admit(with_origin, ROUTE)).mode == "shared"
    # Once a token is configured the request would not have been local anyway.
    tokened = Gate(make_cfg(tmp_path, "local"), keystore)
    assert run(tokened.admit(local_scope(marked), ROUTE)).mode == "shared"


def test_a_refused_cross_site_request_uses_no_allowance(tmp_path: Path) -> None:
    store = make_keystore(tmp_path, operator_token=None, plans=ONE_A_MINUTE, clock=FakeClock())
    try:
        gate = Gate(make_cfg(tmp_path, "local"), store)
        for _ in range(3):
            refusal_of(gate, local_scope(("Sec-Fetch-Site", "cross-site")))
        assert run(gate.admit(local_scope(), ROUTE)).mode == "local"  # the one call a minute
        assert refusal_of(gate, local_scope()).envelope["error"]["kind"] == "rate_limited"
    finally:
        store.close()


# ----------------------------------------------------------------- Caller.key


def test_the_callers_key_never_holds_the_address(tmp_path: Path, keystore: KeyStore) -> None:
    gate = Gate(make_cfg(tmp_path), keystore)

    def key_of(address: str) -> str:
        key = run(gate.admit(make_scope(client=(address, 40000)), ROUTE)).key
        assert key is not None
        return key

    first, neighbour, other = key_of("203.0.113.5"), key_of("203.0.113.77"), key_of("198.51.100.7")
    assert first == neighbour and first != other
    assert first.startswith("a") and 1 <= len(first) <= 80
    for key in (first, other):
        assert "." not in key and ":" not in key
        assert "203.0.113" not in key and "198.51.100" not in key
    token = issue_token(keystore)
    tokened = run(gate.admit(make_scope(bearer(token)), ROUTE))
    assert tokened.identity is not None and tokened.key == f"t{tokened.identity.id}"
    assert run(gate.admit(make_scope(bearer(OPERATOR_TOKEN)), ROUTE)).key is None
    assert Caller(None, False, False, "shared", None).key is None


# ---------------------------------------------------------------------- meter


def read_bytes_of(path: Path) -> bytes:
    return b"".join(
        candidate.read_bytes()
        for candidate in sorted(path.parent.glob(path.name + "*"))
        if candidate.is_file()
    )


def test_meter_counts_by_route_name_and_stores_no_query_text(tmp_path: Path) -> None:
    store = make_keystore(tmp_path)
    try:
        gate = Gate(make_cfg(tmp_path), store)
        scope = make_scope(query_string=b"query=zebra+crossings+1999+quartz")
        caller = run(gate.admit(scope, ROUTE))
        run(gate.meter(caller, ROUTE, results=3, upstream_requests=2))
        run(gate.meter(caller, ROUTE, results=1))
        run(gate.meter(caller, "/v1/chat/completions", tokens_in=7, tokens_out=11))
        rows = {row["route"]: row for row in store.usage_report("2026-03")}
        assert set(rows) == {ROUTE, "/v1/chat/completions"}
        assert (rows[ROUTE]["calls"], rows[ROUTE]["results"]) == (2, 4)
        assert rows[ROUTE]["upstream_requests"] == 2 and rows[ROUTE]["plan"] == "anonymous"
        chat = rows["/v1/chat/completions"]
        assert (chat["tokens_in"], chat["tokens_out"]) == (7, 11)
        stored = read_bytes_of(store.path)
        assert stored and b"quartz" not in stored and b"zebra" not in stored
        assert b"203.0.113" not in stored
    finally:
        store.close()


def test_meter_never_raises(
    tmp_path: Path, keystore: KeyStore, caplog: pytest.LogCaptureFixture
) -> None:
    gate = Gate(make_cfg(tmp_path), keystore)
    caller = run(gate.admit(make_scope(), ROUTE))

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("secret text about zebra crossings")

    with caplog.at_level(logging.DEBUG):
        run(gate.meter(caller, "/v1/search?query=quartz"))  # a bad route name: logged, not raised
        gate.keystore.meter = broken  # type: ignore[method-assign]
        run(gate.meter(caller, ROUTE, results=1))
    warnings = [record for record in caplog.records if record.name == "pastsearch.httpsec"]
    assert [record.levelno for record in warnings] == [logging.WARNING, logging.WARNING]
    text = caplog.text
    assert "ValueError" in text and "RuntimeError" in text
    assert "secret text" not in text and "quartz" not in text and "zebra" not in text


# ----------------------------------------------------------- security headers


async def call_asgi(app: Any, scope: dict[str, Any]) -> list[Message]:
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    await app(scope, receive, send)
    return sent


def headers_of(sent: list[Message]) -> dict[str, str]:
    start = next(message for message in sent if message["type"] == "http.response.start")
    return {name.decode().lower(): value.decode() for name, value in start["headers"]}


def test_every_security_header_is_added() -> None:
    for status in (200, 503):
        inner = PlainTextResponse("x", status_code=status)
        sent = run(call_asgi(SecurityHeadersMiddleware(inner), make_scope()))
        headers = headers_of(sent)
        for name, value in SECURITY_HEADERS:
            assert headers[name] == value
        assert headers["content-security-policy"] == API_CSP
        assert headers["cache-control"] == "no-store"
        assert headers["content-type"].startswith("text/plain")
        assert sent[0]["status"] == status and sent[-1]["body"] == b"x"
    assert headers["x-content-type-options"] == "nosniff" and headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in API_CSP and "default-src 'none'" in API_CSP


def test_a_header_the_response_set_is_kept() -> None:
    own = {
        "Content-Security-Policy": "default-src 'self'",
        "Cache-Control": "max-age=60",
        "X-Frame-Options": "SAMEORIGIN",
    }
    inner = PlainTextResponse("x", headers=own)
    sent = run(call_asgi(SecurityHeadersMiddleware(inner), make_scope()))
    start = sent[0]
    names = [name.decode().lower() for name, _ in start["headers"]]
    for name in ("content-security-policy", "cache-control", "x-frame-options"):
        assert names.count(name) == 1
    headers = headers_of(sent)
    assert headers["content-security-policy"] == "default-src 'self'"
    assert headers["cache-control"] == "max-age=60" and headers["x-frame-options"] == "SAMEORIGIN"
    assert headers["referrer-policy"] == "no-referrer"


def test_a_lifespan_scope_passes_through_untouched() -> None:
    seen: list[tuple[Scope, Receive, Send]] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append((scope, receive, send))

    async def receive() -> Message:
        return {"type": "lifespan.startup"}

    async def send(message: Message) -> None:
        raise AssertionError("nothing is sent")

    scope: dict[str, Any] = {"type": "lifespan"}
    run(SecurityHeadersMiddleware(inner)(scope, receive, send))
    assert seen == [(scope, receive, send)]  # the very same callables, not wrappers


def test_security_headers_gives_a_fresh_dict_each_time() -> None:
    headers = security_headers()
    assert headers == {
        **dict(SECURITY_HEADERS),
        "content-security-policy": API_CSP,
        "cache-control": "no-store",
    }
    headers["x-frame-options"] = "changed"
    assert security_headers()["x-frame-options"] == "DENY"


# ------------------------------------------------------------------ responses


def test_json_response_uses_the_one_encoding() -> None:
    response = json_response({"a": "café", "b": [1, None]}, 201, {"X-Extra": "1"})
    assert response.body == '{"a":"café","b":[1,null]}'.encode()
    assert response.status_code == 201 and response.headers["x-extra"] == "1"
    assert response.headers["content-type"] == "application/json"
    with pytest.raises(ValueError):
        json_response({"a": float("nan")})


def test_envelope_response_has_the_status_of_every_kind() -> None:
    assert envelope_response(envelope.ok({"x": 1})).status_code == 200
    for kind in envelope.ERROR_KINDS:
        response = envelope_response(envelope.error(kind, "a message"))
        assert response.status_code == envelope.HTTP_STATUS[kind]
        assert "retry-after" not in response.headers
        assert json.loads(response.body)["error"]["kind"] == kind
    assert {envelope.HTTP_STATUS[kind] for kind in envelope.ERROR_KINDS} == {
        400, 401, 403, 404, 429, 451, 500, 503, 504,
    }  # fmt: skip
    with pytest.raises(ValueError):
        envelope_response({"not": "an envelope"})


def test_envelope_response_sends_retry_after_only_when_set() -> None:
    limited = envelope.error("rate_limited", "wait", retry_after_s=41.2)
    response = envelope_response(limited)
    assert response.status_code == 429 and response.headers["retry-after"] == "42"
    # One given in the headers is replaced, whatever its case, never doubled.
    doubled = envelope_response(limited, headers={"retry-after": "7", "X-Extra": "1"})
    assert doubled.headers.getlist("retry-after") == ["42"] and doubled.headers["x-extra"] == "1"
    assert "retry-after" not in envelope_response(envelope.ok(None)).headers
    assert "retry-after" not in envelope_response(envelope.error("rate_limited", "wait")).headers


def test_gate_refusal_needs_an_error_envelope() -> None:
    with pytest.raises(ValueError):
        GateRefusal(envelope.ok({"x": 1}))
    refusal = GateRefusal(envelope.error("forbidden_mode", "no"))
    assert refusal.headers == {} and refusal.response().status_code == 403


# ------------------------------------------------------------- read_json_body


def make_request(
    chunks: list[bytes],
    headers: dict[str, str] | None = None,
    *,
    never_ends: asyncio.Event | None = None,
    disconnects: bool = False,
) -> Request:
    """A POST request whose body arrives as ``chunks``; ``never_ends`` leaves it incomplete."""
    given = {"content-type": "application/json"} if headers is None else headers
    messages: list[Message] = [
        {"type": "http.request", "body": chunk, "more_body": True} for chunk in chunks
    ]
    if never_ends is None and not disconnects:
        if messages:
            messages[-1]["more_body"] = False
        else:
            messages.append({"type": "http.request", "body": b"", "more_body": False})

    async def receive() -> Message:
        if messages:
            return messages.pop(0)
        if disconnects:
            return {"type": "http.disconnect"}
        assert never_ends is not None
        await never_ends.wait()
        raise AssertionError("the event is never set")

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/search",
        "query_string": b"",
        "headers": [(name.lower().encode(), value.encode()) for name, value in given.items()],
    }
    return Request(scope, receive)


def read(request: Request, limit: int = 1024, **kwargs: Any) -> Any:
    return run(read_json_body(request, limit, **kwargs))


def refused(request: Request, limit: int = 1024, **kwargs: Any) -> str:
    with pytest.raises(ValueError) as caught:
        read(request, limit, **kwargs)
    assert type(caught.value) is ValueError  # never JSONDecodeError, which would read as internal
    return str(caught.value)


def test_a_json_body_is_parsed_and_an_empty_one_is_an_empty_object() -> None:
    assert read(make_request([b'{"query": "zebra ', b'crossings", "limit": 5}'])) == {
        "query": "zebra crossings",
        "limit": 5,
    }
    assert read(make_request([])) == {}
    assert read(make_request([b""], headers={})) == {}  # no body needs no content type
    assert read(make_request([b"[1, 2.5, null]"])) == [1, 2.5, None]
    charset = {"Content-Type": "Application/JSON; charset=utf-8"}
    assert read(make_request(['{"q": "café"}'.encode()], charset)) == {"q": "café"}
    exact = b'{"q":"' + b"x" * 1016 + b'"}'
    assert len(exact) == 1024 and read(make_request([exact]))["q"] == "x" * 1016


def test_a_body_over_the_limit_is_refused_by_its_declared_length() -> None:
    declared = {"content-type": "application/json", "content-length": "1025"}

    async def never_read() -> Message:
        raise AssertionError("the body must not be read")

    request = Request(
        {"type": "http", "method": "POST", "path": "/", "query_string": b"",
         "headers": [(k.encode(), v.encode()) for k, v in declared.items()]},
        never_read,
    )  # fmt: skip
    assert refused(request) == "the request body is larger than 1024 bytes"
    huge = {"content-type": "application/json", "content-length": "9" * 5000}
    assert refused(make_request([b"{}"], huge)) == "the request body is larger than 1024 bytes"
    for bad in ("abc", "-5", "1e3", ""):
        headers = {"content-type": "application/json", "content-length": bad}
        assert refused(make_request([b"{}"], headers)) == "the request body is not valid JSON"


def test_a_body_over_the_limit_is_refused_while_it_streams() -> None:
    reads = 0
    chunk = b'"' + b"x" * 510 + b'"'

    async def receive() -> Message:
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": chunk, "more_body": True}  # never ends

    request = Request(
        {"type": "http", "method": "POST", "path": "/", "query_string": b"",
         "headers": [(b"content-type", b"application/json")]},
        receive,
    )  # fmt: skip
    assert refused(request) == "the request body is larger than 1024 bytes"
    assert reads == 3  # reading stopped with the chunk that passed the limit


def test_a_body_that_is_not_json_is_refused() -> None:
    not_json_type = "send a JSON body with Content-Type: application/json"
    assert refused(make_request([b'{"q": 1}'], {"content-type": "text/plain"})) == not_json_type
    assert refused(make_request([b'{"q": 1}'], {})) == not_json_type
    form = {"content-type": "application/x-www-form-urlencoded"}
    assert refused(make_request([b"query=zebra"], form)) == not_json_type
    invalid = "the request body is not valid JSON"
    assert refused(make_request([b'{"q": "\xff\xfe"}'])) == invalid
    assert refused(make_request([b'{"query": "zebra crossings 1999"'])) == invalid
    assert refused(make_request([b"zebra crossings 1999"])) == invalid
    for constant in (b'{"x": NaN}', b'{"x": Infinity}', b'{"x": -Infinity}', b'{"x": 1e999}'):
        assert refused(make_request([constant])) == invalid
    assert refused(make_request([b'{"x": ' + b"9" * 5000 + b"}"]), limit=8192) == invalid


def test_a_key_given_twice_is_refused_at_any_depth() -> None:
    repeated = "the request body gives a key more than once"
    assert refused(make_request([b'{"query": "zebra 1999", "query": "quartz"}'])) == repeated
    nested = b'{"answer": {"period": [{"url": "a", "text": "zebra", "url": "b"}]}}'
    assert refused(make_request([nested])) == repeated
    assert refused(make_request([b'[{"a": 1, "a": 1}]'])) == repeated
    # Two spellings of one key are one key: the escape is read before the comparison.
    assert refused(make_request([b'{"query": 1, "qu\\u0065ry": 2}'])) == repeated
    # The control: the same key in two different objects, and keys that only look alike.
    assert read(make_request([b'[{"a": 1}, {"a": 2}]'])) == [{"a": 1}, {"a": 2}]
    assert read(make_request([b'{"a": {"a": 1}, "A": 2}'])) == {"a": {"a": 1}, "A": 2}
    # Broken JSON after a repeated key is still reported as the repeat or as not JSON, never
    # as an internal error, and never with the caller's text.
    assert refused(make_request([b'{"a": 1, "a": 2'])) in (
        repeated,
        "the request body is not valid JSON",
    )


def test_deep_nesting_is_refused_before_the_parser_sees_it(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_parse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the parser must not be given this text")

    deep = b"[" * 100000
    with monkeypatch.context() as patched:
        patched.setattr(httpsec.json, "loads", no_parse)
        assert refused(make_request([deep]), limit=200000) == "the request body is not valid JSON"
        over = b"[" * (MAX_JSON_DEPTH + 1) + b"]" * (MAX_JSON_DEPTH + 1)
        assert refused(make_request([over])) == "the request body is not valid JSON"
        mixed = b'{"a":[' * 33 + b"]}" * 33  # 66 levels
        assert refused(make_request([mixed])) == "the request body is not valid JSON"
    try:
        refused(make_request([deep]), limit=200000)
    except RecursionError:  # pragma: no cover - the failure this test exists to catch
        pytest.fail("a RecursionError escaped read_json_body")
    edge = b"[" * MAX_JSON_DEPTH + b"]" * MAX_JSON_DEPTH
    assert read(make_request([edge])) is not None  # exactly the limit is allowed
    wide = b"[" + b",".join([b"[1]"] * 200) + b"]"  # many brackets, depth 2
    assert len(read(make_request([wide]), limit=4096)) == 200


def test_brackets_inside_strings_do_not_count() -> None:
    text = "[" * 500 + '\\"' + "{" * 500 + "\\\\"
    body = json.dumps({"q": text, "nested": [{"deep": ["]" * 300]}]}).encode()
    parsed = read(make_request([body]), limit=8192)
    assert parsed["q"] == text and parsed["nested"][0]["deep"] == ["]" * 300]
    # A string the text ends inside hides nothing: the parser refuses it, without a long scan.
    unterminated = b'["' + b'\\"' * 20000
    assert (
        refused(make_request([unterminated]), limit=100000) == "the request body is not valid JSON"
    )
    assert refused(make_request([b'["abc\\'])) == "the request body is not valid JSON"


def test_a_body_that_never_completes_is_cut_by_the_clock() -> None:
    async def scenario() -> str:
        request = make_request([b'{"q": '], never_ends=asyncio.Event())
        with pytest.raises(ValueError) as caught:
            await read_json_body(request, 1024, read_seconds=0.05)
        assert type(caught.value) is ValueError
        return str(caught.value)

    assert run(scenario()) == "the request body took too long to arrive"


def test_a_caller_that_goes_away_mid_body_is_a_value_error() -> None:
    request = make_request([b'{"q": '], disconnects=True)
    assert refused(request) == "the request body did not arrive in full"


def test_read_json_body_refuses_bad_limits() -> None:
    for limit in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            read(make_request([b"{}"]), limit)  # type: ignore[arg-type]
    for seconds in (0, -1, float("inf"), float("nan"), True):
        with pytest.raises(ValueError):
            read(make_request([b"{}"]), read_seconds=seconds)


# ------------------------------------------------------------ bounded_receive


def scripted(messages: list[Message], hang: asyncio.Event) -> Receive:
    async def receive() -> Message:
        if messages:
            return messages.pop(0)
        await hang.wait()
        return {"type": "http.disconnect"}

    return receive


def test_bounded_receive_passes_a_complete_body_through_unchanged() -> None:
    async def scenario() -> list[Message]:
        first = {"type": "http.request", "body": b"ab", "more_body": True}
        last = {"type": "http.request", "body": b"cd", "more_body": False}
        receive = bounded_receive(scripted([first, last], asyncio.Event()), seconds=0.05)
        got = [await receive(), await receive()]
        assert got[0] is first and got[1] is last
        return got

    assert [message["body"] for message in run(scenario())] == [b"ab", b"cd"]


def test_bounded_receive_cuts_a_body_that_never_finishes() -> None:
    async def scenario() -> None:
        hang = asyncio.Event()
        first = {"type": "http.request", "body": b"ab", "more_body": True}
        receive = bounded_receive(scripted([first], hang), seconds=0.05)
        assert await receive() is first
        assert await receive() == {"type": "http.disconnect"}
        assert await receive() == {"type": "http.disconnect"}  # and it keeps saying so

    run(scenario())


def test_bounded_receive_measures_from_the_moment_it_was_made() -> None:
    async def scenario() -> None:
        clock = FakeClock(100.0)
        calls = 0

        async def receive() -> Message:
            nonlocal calls
            calls += 1
            return {"type": "http.request", "body": b"x", "more_body": True}

        bounded = bounded_receive(receive, seconds=20.0, clock=clock)
        assert (await bounded())["body"] == b"x"
        clock.advance(19.0)
        assert (await bounded())["body"] == b"x"
        clock.advance(1.0)  # the moment has passed: receive is not even asked
        assert await bounded() == {"type": "http.disconnect"}
        assert calls == 2

    run(scenario())


def test_bounded_receive_does_not_cut_after_the_body_is_complete() -> None:
    async def scenario() -> None:
        hang = asyncio.Event()
        whole = {"type": "http.request", "body": b"{}", "more_body": False}
        clock = FakeClock(0.0)
        receive = bounded_receive(scripted([whole], hang), seconds=0.05, clock=clock)
        assert await receive() is whole
        clock.advance(3600.0)  # long after the limit, a streaming response waits for the disconnect
        waiting = asyncio.ensure_future(receive())
        await asyncio.sleep(0)
        assert not waiting.done()
        hang.set()
        assert await waiting == {"type": "http.disconnect"}

    run(scenario())


def test_bounded_receive_refuses_bad_seconds() -> None:
    async def receive() -> Message:
        return {"type": "http.disconnect"}

    for seconds in (0, -1.0, float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            bounded_receive(receive, seconds=seconds)


# -------------------------------------------------------------------- loggers


def test_quiet_library_loggers_only_ever_raises_a_level() -> None:
    names = ("httpx", "httpcore", "fastmcp", "FastMCP", "mcp")
    root = logging.getLogger()
    before = {name: logging.getLogger(name).level for name in names}
    root_before = root.level
    try:
        root.setLevel(logging.DEBUG)
        for name in names:
            logging.getLogger(name).setLevel(logging.NOTSET)
        logging.getLogger("mcp").setLevel(logging.ERROR)
        assert logging.getLogger("httpx").getEffectiveLevel() == logging.DEBUG  # the control
        quiet_library_loggers()
        quiet_library_loggers()  # idempotent
        for name in names:
            assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING
        assert logging.getLogger("httpx").level == logging.WARNING
        assert logging.getLogger("mcp").level == logging.ERROR  # never lowered
        assert root.level == logging.DEBUG  # the root logger is not touched
    finally:
        root.setLevel(root_before)
        for name, level in before.items():
            logging.getLogger(name).setLevel(level)


# ----------------------------------------------------------- CORS, scope tags


def test_cors_is_off_unless_origins_are_configured() -> None:
    assert cors_middleware(ServerSettings()) == []
    (middleware,) = cors_middleware(ServerSettings(cors_origins=("https://site.example.com",)))
    assert middleware.kwargs["allow_origins"] == ["https://site.example.com"]
    assert middleware.kwargs["allow_methods"] == ["GET", "POST"]
    assert middleware.kwargs["allow_credentials"] is False and middleware.kwargs["max_age"] == 600
    assert "authorization" in middleware.kwargs["allow_headers"]
    assert middleware.kwargs["expose_headers"] == ["retry-after", "mcp-session-id"]
    with pytest.raises(ValueError):
        cors_middleware(SimpleNamespace(cors_origins=()))  # type: ignore[arg-type]


def test_scope_tags_copies_only_a_text_mapping() -> None:
    tags = {"demo_fault": "timeout"}
    copied = scope_tags({SCOPE_TAGS_KEY: tags})
    assert copied == tags and copied is not tags
    assert scope_tags({}) == {}
    assert scope_tags({SCOPE_TAGS_KEY: "demo_fault"}) == {}
    assert scope_tags({SCOPE_TAGS_KEY: {"demo_fault": 7}}) == {}
    assert scope_tags({SCOPE_TAGS_KEY: {7: "x"}}) == {}
    assert SCOPE_CALLER_KEY == "pastsearch.caller" and SCOPE_TAGS_KEY == "pastsearch.tags"


def test_settings_are_immutable() -> None:
    settings = ServerSettings()
    with pytest.raises(AttributeError):
        settings.queue_max = 1  # type: ignore[misc]
    assert replace(settings, queue_max=2).queue_max == 2
    with pytest.raises(ValueError):
        replace(settings, queue_max=0)
