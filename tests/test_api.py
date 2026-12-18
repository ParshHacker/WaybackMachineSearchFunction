"""The HTTP JSON API (pastsearch/api.py) over the stand-ins, and over the real retrieval code.

Every test is offline. The first part drives the assembled ASGI app with
Starlette's ``TestClient`` over ``tests.trackc_standins``; the last part does
the same over the real retrieval functions (``tools.BUILD2``) and a temporary
store, with a transport that fails the test on any request it was not told to
answer.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import BaseRoute, Route
from starlette.testclient import TestClient

from pastsearch import api, tools
from pastsearch.httpsec import (
    API_CSP,
    CROSS_SITE_MESSAGE,
    SCOPE_TAGS_KEY,
    SECURITY_HEADERS,
    UNAUTH_INVALID,
    UNAUTH_REQUIRED,
    WWW_AUTHENTICATE,
    Gate,
    ServerSettings,
    security_headers,
)
from pastsearch.keys import KeyStore
from pastsearch.models import Page
from pastsearch.net import ArchiveBusy, CapExceeded, NetError, Offline, RateLimited
from tests.helpers import FakeClock
from tests.trackc_standins import (
    OPERATOR_TOKEN,
    Call,
    Plan,
    Rig,
    StandinBudgetExhausted,
    StandinExcluded,
    StandinNotArchived,
    issue_token,
    make_app,
    make_keystore,
    make_rig,
)

ZEBRA = "https://www.example.com/zebra-2005.html"
QUESTION = "when did the zebra crossings go in"
LOOPBACK = ("127.0.0.1", 50000)
LOCAL_URL = "http://127.0.0.1:8000"
PROXIED = {"X-Forwarded-For": "203.0.113.9"}
OPERATOR = {"Authorization": f"Bearer {OPERATOR_TOKEN}"}

DATA_KEYS: dict[str, list[str]] = {
    "search_past": ["answer_id", "query", "window", "hits", "voices", "timeline", "dead_pages",
                    "archived_of_dead"],
    "search": ["answer_id", "query", "hits"],
    "fetch": ["page", "text", "fetched_via", "truncated", "label", "notes", "page_id"],
    "history": ["url", "window", "versions"],
    "host_as_of": ["host", "window", "captures", "complete"],
    "timeline": ["query", "window", "grain", "buckets"],
    "trails": ["answer_id", "hit_id", "trails"],
    "answer_past": ["answer", "text", "validation"],
    "verify_answer": ["report"],
    "coverage": ["mode", "capabilities", "lanes", "fetch_steps", "sources", "budgets",
                 "exclusions", "questions_kept_days", "tools", "notice", "examples"],
}  # fmt: skip
ENVELOPE_KEYS = ["ok", "data", "error", "coverage", "warnings", "request", "api", "version"]


@dataclass
class Served:
    """A rig, its gate and the app built over them."""

    rig: Rig
    gate: Gate
    asgi: Starlette

    def client(
        self, *, local: bool = False, address: str | None = None, **kwargs: Any
    ) -> TestClient:
        """A shared-mode client by default; ``local`` makes it a loopback caller."""
        if local:
            return TestClient(self.asgi, base_url=LOCAL_URL, client=LOOPBACK, **kwargs)
        if address is not None:
            return TestClient(self.asgi, client=(address, 50000), **kwargs)
        return TestClient(self.asgi, **kwargs)

    def calls(self, name: str) -> list[Call]:
        return [call for call in self.rig.standins.calls if call.name == name]

    def tool_calls(self) -> list[str]:
        """The stand-in calls that are a tool's work (not the budget or a lookup of a part)."""
        plumbing = {"ensure_budget", "wayback_of", "answers_of", "window_of"}
        return [name for name in self.rig.standins.names() if name not in plumbing]


@contextlib.contextmanager
def serve(
    tmp_path: Path,
    *,
    settings: ServerSettings | None = None,
    extra_routes: Sequence[BaseRoute] = (),
    lifespans: Sequence[Callable[[Any], Any]] = (),
    on_shutdown: Sequence[Callable[[], object]] = (),
    **rig_kwargs: Any,
) -> Iterator[Served]:
    rig = make_rig(tmp_path, **rig_kwargs)
    try:
        gate = Gate(rig.app.cfg, rig.keystore)
        asgi = api.build_app(
            rig.runner,
            gate,
            settings=settings or ServerSettings(),
            extra_routes=extra_routes,
            lifespans=lifespans,
            on_shutdown=on_shutdown,
        )
        yield Served(rig, gate, asgi)
    finally:
        if rig.standins.plan.block is not None:
            rig.standins.plan.block.set()
        rig.close()


def serve_local(tmp_path: Path, **kwargs: Any) -> contextlib.AbstractContextManager[Served]:
    """A local-mode install with no token at all: the one case where loopback alone is local."""
    return serve(tmp_path, mode="local", operator_token=None, **kwargs)


def wait_until(condition: Callable[[], bool], what: str) -> None:
    """Wait for another thread to reach a state (at most 10 s); fail the test otherwise."""
    deadline = time.monotonic() + 10.0
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.002)


def error_of(response: httpx.Response) -> dict[str, Any]:
    body = response.json()
    assert list(body) == ENVELOPE_KEYS and body["ok"] is False and body["data"] is None
    return body["error"]


def data_of(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    body = response.json()
    assert list(body) == ENVELOPE_KEYS and body["ok"] is True and body["error"] is None
    assert body["api"] == "v1"
    return body["data"]


# ------------------------------------------------------- every route, both ways


def test_every_tool_route_answers_get_and_post_with_the_same_data(tmp_path: Path) -> None:
    with serve(tmp_path) as served:
        client = served.client()
        app = served.rig.app

        def both(name: str, args: dict[str, Any]) -> dict[str, Any]:
            got = data_of(client.get(f"/v1/{name}", params=args))
            posted = data_of(client.post(f"/v1/{name}", json=args))
            assert list(got) == DATA_KEYS[name] and list(posted) == DATA_KEYS[name]
            return {"get": got, "post": posted}

        def same(pair: dict[str, Any], *, ignoring: tuple[str, ...] = ()) -> dict[str, Any]:
            got = {key: value for key, value in pair["get"].items() if key not in ignoring}
            posted = {key: value for key, value in pair["post"].items() if key not in ignoring}
            assert got == posted
            return pair["get"]

        # search_past
        window = {"date_from": "2005", "date_to": "2005"}
        found = same(both("search_past", {"query": "zebra crossings", **window}),
                     ignoring=("answer_id",))  # fmt: skip
        assert [hit["url"] for hit in found["hits"]][0] == ZEBRA
        assert found["window"] == {"from": "2005-01-01", "to": "2005-12-31"}
        for call in served.calls("search_past"):
            assert call.args == (app, "zebra crossings", "2005", "2005", 30, None, "shared")
            assert call.kwargs == {"rank_mode": "gated"}
        answer_id, hit_id = found["answer_id"], found["hits"][0]["hit_id"]

        # search
        same(both("search", {"query": "zebra crossings", "limit": 2}), ignoring=("answer_id",))
        for call in served.calls("search"):
            assert call.args == (app, "zebra crossings", 2, "shared") and call.kwargs == {}

        # fetch
        fetched = same(both("fetch", {"url": ZEBRA, "when": "2005-06-01"}))
        assert fetched["page"]["url"] == ZEBRA and fetched["text"] == ""
        for call in served.calls("fetch"):
            assert call.args == (app, ZEBRA, "2005-06-01", 20000)
            assert set(call.kwargs) == {"mode", "coverage"} and call.kwargs["mode"] == "shared"

        # history, by address and by the ids of an answer
        by_url = same(both("history", {"url": ZEBRA, "limit": 50}))
        by_id = same(both("history", {"answer_id": answer_id, "hit_id": hit_id}))
        assert by_url["url"] == ZEBRA == by_id["url"] and len(by_url["versions"]) == 2
        assert [call.args for call in served.calls("wayback.history")] == [
            (ZEBRA, None, None, 50),
            (ZEBRA, None, None, 50),
            (ZEBRA, None, None, 200),
            (ZEBRA, None, None, 200),
        ]

        # timeline
        counted = same(both("timeline", {"query": "zebra crossings", **window, "grain": "month"}))
        assert counted["grain"] == "month" and counted["buckets"][0]["total"] == 3
        for call in served.calls("timeline"):
            assert call.args == ("zebra crossings", "2005", "2005", "month")
            assert call.kwargs == {"app": app, "mode": "shared", "limit": 500}

        # trails
        trails = same(both("trails", {"answer_id": answer_id, "hit_id": hit_id, "limit": 5}))
        assert trails["trails"][0]["kind"] == "outlink"
        for call in served.calls("trails"):
            assert call.args == (app, answer_id, hit_id)
            assert call.kwargs == {"mode": "shared", "limit": 5}

        # answer_past
        answered = same(both("answer_past", {"question": QUESTION, **window}))
        assert answered["validation"]["ok"] is True and "zebra crossings" in answered["text"]
        for call in served.calls("extractive_answer"):
            assert call.args == (app, QUESTION, "2005", "2005", "shared")
            assert call.kwargs == {"limit": 30}

        # verify_answer: POST only
        verified = data_of(client.post("/v1/verify_answer", json={"answer": answered["answer"]}))
        assert list(verified) == DATA_KEYS["verify_answer"] and verified["report"]["ok"] is True
        last = served.calls("validate")[-1]
        assert last.args == (answered["answer"], app, "shared") and last.kwargs == {}

        # coverage
        covered = same(both("coverage", {}))
        assert covered["mode"] == "shared" and "host_as_of" not in covered["tools"]
        assert served.calls("lanes_of")[-1].args == (app, "shared")

        # every call ran on the runner's one worker thread
        assert {call.thread for call in served.rig.standins.calls} == {
            served.rig.standins.calls[0].thread
        }
        assert served.rig.standins.calls[0].thread.startswith("pastsearch-tool")


def test_host_as_of_is_refused_in_shared_mode_and_served_in_local_mode(tmp_path: Path) -> None:
    args = {"host": "www.example.com", "date_from": "2005"}
    with serve(tmp_path) as served:
        for response in (
            served.client().get("/v1/host_as_of", params=args),
            served.client().post("/v1/host_as_of", json=args),
        ):
            assert response.status_code == 403
            assert error_of(response) == {
                "kind": "forbidden_mode",
                "message": "host_as_of runs in local mode only",
                "retry_after_s": None,
            }
        assert served.rig.standins.calls == [] and served.rig.server.calls == 0
    with serve_local(tmp_path / "local") as served:
        client = served.client(local=True)
        got = data_of(client.get("/v1/host_as_of", params=args))
        posted = data_of(client.post("/v1/host_as_of", json=args))
        assert got == posted and list(got) == DATA_KEYS["host_as_of"]
        assert got["host"] == "www.example.com" and len(got["captures"]) == 3
        assert got["complete"] is True
        assert [call.args for call in served.calls("wayback.host_captures")] == [
            ("www.example.com", "2005", None, 500)
        ] * 2


def test_head_answers_where_get_does(tmp_path: Path) -> None:
    with serve(tmp_path) as served:
        response = served.client().head("/v1/coverage")
        assert response.status_code == 200
        assert served.client().head("/healthz").status_code == 200
        assert served.client().head("/v1/verify_answer").status_code == 405


# ------------------------------------------------------------------ bad_request

SENT = "zebra crossings 1999"


def test_bad_requests_are_refused_without_repeating_what_was_sent(tmp_path: Path) -> None:
    with serve(tmp_path, settings=ServerSettings(max_body_bytes=1024)) as served:
        client = served.client()
        window = "date_from=2005"

        def chunked() -> Iterator[bytes]:
            piece = json.dumps({"query": SENT, "pad": "x" * 600}).encode()
            yield piece[:700]
            yield piece[700:] + b" " * 800

        cases: list[tuple[httpx.Response, str]] = [
            (
                client.get(f"/v1/search_past?query=q&{window}&zebra_param={SENT}"),
                "unknown parameter zebra_param",
            ),
            (
                client.get(f"/v1/search_past?query={SENT}&query=q&{window}"),
                "parameter query is given more than once",
            ),
            (
                client.post(f"/v1/search?query={SENT}", json={"query": "q"}),
                "send POST parameters in the JSON body, not in the query string",
            ),
            (
                client.post(
                    "/v1/search",
                    content=f"query={SENT}",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                ),
                "send a JSON body with Content-Type: application/json",
            ),  # fmt: skip
            (
                client.post("/v1/search", json={"query": SENT + " " + "x" * 1100}),
                "the request body is larger than 1024 bytes",
            ),
            (
                client.post(
                    "/v1/search", content=chunked(), headers={"Content-Type": "application/json"}
                ),
                "the request body is larger than 1024 bytes",
            ),  # fmt: skip
            (
                client.post(
                    "/v1/search",
                    content=b'{"query": "' + SENT.encode(),
                    headers={"Content-Type": "application/json"},
                ),
                "the request body is not valid JSON",
            ),  # fmt: skip
            (
                client.post(
                    "/v1/search",
                    content=b'{"query": "q", "query": "' + SENT.encode() + b'"}',
                    headers={"Content-Type": "application/json"},
                ),
                "the request body gives a key more than once",
            ),  # fmt: skip
            (client.post("/v1/search", json={"limit": 5}), "query is required"),
            (client.get(f"/v1/search_past?{window}"), "query is required"),
            (client.post("/v1/search", json=[SENT]), "the arguments must be a JSON object"),
            (
                client.post("/v1/search", json={"query": "q", "zebra_param": SENT}),
                "unknown parameter zebra_param",
            ),
        ]
        for response, message in cases:
            assert response.status_code == 400, response.text
            assert error_of(response) == {
                "kind": "bad_request",
                "message": message,
                "retry_after_s": None,
            }
            assert SENT not in response.text and "1999" not in response.text
            assert response.json()["request"]["tool"] in ("search", "search_past")
        assert served.tool_calls() == [] and served.rig.server.calls == 0
        # The chunked request really had no Content-Length (the streaming limit refused it).
        probe = client.build_request("POST", "/v1/search", content=chunked())
        assert "content-length" not in probe.headers


def test_a_wrong_method_is_405_with_allow(tmp_path: Path) -> None:
    with serve(tmp_path) as served:
        client = served.client()
        response = client.get("/v1/verify_answer")
        assert response.status_code == 405 and response.headers["allow"] == "POST"
        assert error_of(response)["kind"] == "bad_request"
        assert error_of(response)["message"] == "this route does not accept that method"
        response = client.put("/v1/search", json={"query": "q"})
        assert response.status_code == 405 and response.headers["allow"] == "GET, HEAD, POST"
        assert error_of(response)["message"] == api.WRONG_METHOD_MESSAGE
        assert client.post("/healthz").status_code == 405
        assert client.delete("/v1/tombstones/version").headers["allow"] == "GET, HEAD"
        assert served.rig.standins.calls == []


def test_an_unknown_route_is_the_not_found_envelope(tmp_path: Path) -> None:
    with serve(tmp_path) as served:
        for path in ("/v1/nope", "/nope", "/v1/search/extra", "/v1", "/"):
            response = served.client().get(path)
            assert response.status_code == 404
            assert error_of(response) == {
                "kind": "not_found",
                "message": "there is no such route",
                "retry_after_s": None,
            }


def test_the_app_never_answers_with_a_redirect_of_its_own(tmp_path: Path) -> None:
    # A known path with a slash added is an unknown route. A redirect would be built from the
    # request's own Host header and would carry the query string, and it is not an envelope.
    with serve(tmp_path) as served:
        client = served.client(follow_redirects=False)
        named = {"Host": "attacker.example.com"}
        answers = [
            client.get("/v1/search/", params={"query": SENT}),
            client.get("/v1/coverage/", headers=named),
            client.post("/v1/search/", json={"query": SENT}),
            client.get("/healthz/"),
            client.get("/v1/tombstones/version/"),
            client.get("//attacker.example.com/v1/search/"),
        ]
        for response in answers:
            assert response.status_code == 404, response.status_code
            assert error_of(response)["message"] == api.NO_ROUTE_MESSAGE
            assert "location" not in response.headers
            assert "attacker" not in response.text and SENT not in response.text
            assert_security_headers(response)
        assert served.rig.standins.calls == []
        assert client.get("/v1/coverage").status_code == 200  # the control


# ------------------------------------------------------------------ error kinds


@pytest.mark.parametrize(
    ("failure", "status", "kind", "retry"),
    [
        (Offline("down"), 503, "offline", None),
        (RateLimited("slow down", retry_after=120), 429, "upstream_rate_limited", "120"),
        (StandinBudgetExhausted(), 429, "budget_exhausted", "43200"),
        (StandinExcluded(), 451, "excluded", None),
        (StandinNotArchived(), 404, "not_found", None),
        (CapExceeded("spent", cap=6, used=6), 429, "cap_exceeded", None),
        (ArchiveBusy("busy"), 503, "archive_busy", None),
        (NetError("slow", timed_out=True), 504, "timeout", None),
        (RuntimeError("secret text"), 500, "internal", None),
    ],
)
def test_each_error_kind_has_its_status(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
    status: int,
    kind: str,
    retry: str | None,
) -> None:
    with serve(tmp_path, plan=Plan(fail={"fetch": failure})) as served:
        with caplog.at_level(logging.DEBUG):
            response = served.client().get("/v1/fetch", params={"url": ZEBRA})
        assert response.status_code == status
        error = error_of(response)
        assert error["kind"] == kind
        assert response.headers.get("retry-after") == retry
        assert (error["retry_after_s"] is None) == (retry is None)
        assert "secret text" not in response.text and "secret text" not in caplog.text
        assert ZEBRA not in caplog.text
        assert len(served.calls("fetch")) == 1


# ------------------------------------------------------- deadline and the queue


def test_a_call_past_its_deadline_is_a_timeout(tmp_path: Path) -> None:
    plan = Plan(block=threading.Event())
    with serve(tmp_path, plan=plan, settings=ServerSettings(deadline_seconds=0.05)) as served:
        response = served.client().get("/v1/search", params={"query": "zebra"})
        assert response.status_code == 504 and error_of(response)["kind"] == "timeout"
        assert "0.05 s" in error_of(response)["message"]
        tombstones = served.client().get("/v1/tombstones/version")
        assert tombstones.status_code in (429, 504)  # queued behind the held call, or refused
        plan.block.set()


def test_a_full_queue_is_rate_limited(tmp_path: Path) -> None:
    plan = Plan(block=threading.Event())
    with serve(tmp_path, plan=plan, max_queue=1) as served:
        held: list[httpx.Response] = []
        first = threading.Thread(
            target=lambda: held.append(served.client().get("/v1/search", params={"query": "q"}))
        )
        first.start()
        try:
            wait_until(lambda: served.rig.runner.pending == 1, "the first call to be queued")
            second = served.client().get("/v1/search", params={"query": "q"})
            assert second.status_code == 429 and second.headers["retry-after"] == "1"
            assert error_of(second) == {
                "kind": "rate_limited",
                "message": tools.BUSY_MESSAGE,
                "retry_after_s": 1,
            }
            busy = served.client().get("/v1/tombstones/version")
            assert busy.status_code == 429 and error_of(busy)["message"] == tools.BUSY_MESSAGE
        finally:
            plan.block.set()
            first.join(10)
        assert held[0].status_code == 200


def test_the_per_caller_concurrency_limit_reaches_the_runner(tmp_path: Path) -> None:
    plan = Plan(block=threading.Event())
    with serve(tmp_path, plan=plan, caller_concurrency=1) as served:
        answers: dict[str, httpx.Response] = {}

        def call(label: str, address: str) -> None:
            client = served.client(address=address)
            answers[label] = client.get("/v1/search", params={"query": "q"})

        first = threading.Thread(target=call, args=("first", "203.0.113.5"))
        other = threading.Thread(target=call, args=("other", "198.51.100.7"))
        first.start()
        try:
            wait_until(lambda: served.rig.runner.pending == 1, "the first call to be queued")
            # The same caller (another address of the same /24) is refused at once.
            second = served.client(address="203.0.113.77").get("/v1/search", params={"query": "q"})
            assert second.status_code == 429 and second.headers["retry-after"] == "1"
            assert error_of(second)["message"] == tools.CALLER_BUSY_MESSAGE
            # A caller from another /24 is accepted into the queue.
            other.start()
            wait_until(lambda: served.rig.runner.pending == 2, "the other caller to be queued")
            # So is the operator, who has no per-caller limit.
            operator = threading.Thread(
                target=lambda: answers.__setitem__(
                    "operator",
                    served.client(address="203.0.113.5").get(
                        "/v1/search", params={"query": "q"}, headers=OPERATOR
                    ),
                )
            )
            operator.start()
            wait_until(lambda: served.rig.runner.pending == 3, "the operator to be queued")
        finally:
            plan.block.set()
            for thread in (first, other):
                if thread.is_alive() or thread.ident is not None:
                    thread.join(10)
        operator.join(10)
        assert {label: answer.status_code for label, answer in answers.items()} == {
            "first": 200,
            "other": 200,
            "operator": 200,
        }


def test_the_per_caller_daily_share_reaches_the_runner(tmp_path: Path) -> None:
    plan = Plan(archive_requests=3)  # each shared fetch sends 4 Archive requests
    with serve(tmp_path, plan=plan, caller_upstream_per_day=5) as served:
        client = served.client(address="203.0.113.5")
        fetch = {"url": ZEBRA}
        assert client.get("/v1/fetch", params=fetch).status_code == 200
        assert client.get("/v1/fetch", params=fetch).status_code == 200  # starts at 4, ends at 8
        sent = served.rig.server.calls
        assert sent == 8
        third = client.get("/v1/fetch", params=fetch)
        assert third.status_code == 429
        assert error_of(third)["message"] == tools.CALLER_UPSTREAM_MESSAGE
        # The wait is to the next 00:00 UTC by the install's own (fake) clock: about 12 hours.
        to_midnight = math.ceil(86400 - served.rig.clock() % 86400)
        assert third.headers["retry-after"] == str(to_midnight)
        assert 43000 < to_midnight <= 43200
        assert served.rig.server.calls == sent
        # The tools that reach no archive still answer for that caller.
        assert client.get("/v1/search", params={"query": "q"}).status_code == 200
        # The operator has no daily share.
        assert client.get("/v1/fetch", params=fetch, headers=OPERATOR).status_code == 200
        assert served.rig.server.calls == sent + 4
        # Another caller has its own share.
        other = served.client(address="198.51.100.7")
        assert other.get("/v1/fetch", params=fetch).status_code == 200


# -------------------------------------------------- cross-site, unsafe addresses


def test_a_cross_site_request_never_reaches_a_local_fetch(tmp_path: Path) -> None:
    private = {"url": "http://192.168.1.1/"}
    with serve_local(tmp_path, plan=Plan(network=False)) as served:
        client = served.client(local=True)
        for site in ("cross-site", "same-site"):
            response = client.get("/v1/fetch", params=private, headers={"Sec-Fetch-Site": site})
            assert response.status_code == 403
            assert error_of(response) == {
                "kind": "forbidden_mode",
                "message": CROSS_SITE_MESSAGE,
                "retry_after_s": None,
            }
        posted = client.post("/v1/coverage", json={}, headers={"Sec-Fetch-Site": "cross-site"})
        assert posted.status_code == 403  # a route whose table row lists no 403
        assert served.rig.standins.calls == []
        # The control: without the mark the same request is the operator's own, in local mode.
        response = client.get("/v1/fetch", params=private)
        assert response.status_code == 200
        (call,) = served.calls("fetch")
        assert call.args[1] == "http://192.168.1.1/" and call.kwargs["mode"] == "local"
        own = client.get("/v1/fetch", params=private, headers={"Sec-Fetch-Site": "same-origin"})
        assert own.status_code == 200 and len(served.calls("fetch")) == 2
        assert served.rig.server.calls == 0


def test_a_private_address_is_refused_on_a_shared_server(tmp_path: Path) -> None:
    with serve(tmp_path) as served:
        for url in ("http://192.168.1.1/", "http://localhost:8000/x", "http://router.local/"):
            response = served.client().get("/v1/fetch", params={"url": url})
            assert response.status_code == 403
            assert error_of(response)["message"] == tools.PRIVATE_MESSAGE
            assert served.client().post("/v1/history", json={"url": url}).status_code == 403
        assert served.tool_calls() == [] and served.rig.server.calls == 0


def test_an_address_that_could_steer_an_archive_request_is_refused_in_both_modes(
    tmp_path: Path,
) -> None:
    steering = {"url": "http://www.example.com/../../save/x"}
    with serve(tmp_path) as shared:
        response = shared.client().get("/v1/fetch", params=steering)
        assert response.status_code == 400
        assert error_of(response)["message"] == tools.UNSAFE_MESSAGE
        assert shared.client().post("/v1/history", json=steering).status_code == 400
        assert shared.tool_calls() == [] and shared.rig.server.calls == 0
    with serve_local(tmp_path / "local") as local:
        client = local.client(local=True)
        assert data_of(client.get("/v1/coverage"))["mode"] == "local"  # the control
        response = client.get("/v1/fetch", params=steering)
        assert response.status_code == 400
        assert error_of(response)["message"] == tools.UNSAFE_MESSAGE
        assert local.calls("fetch") == [] and local.rig.server.calls == 0


# ------------------------------------------------------------- headers and CORS


def boom(request: Request) -> Response:
    raise RuntimeError("secret text")


def assert_security_headers(response: httpx.Response) -> None:
    for name, value in SECURITY_HEADERS:
        assert response.headers[name] == value, name
    assert response.headers["content-security-policy"] == API_CSP
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"] == "application/json"


def test_every_response_carries_the_security_headers(tmp_path: Path) -> None:
    extra = [Route("/boom", boom, methods=["GET"])]
    with serve(tmp_path, extra_routes=extra) as served:
        client = served.client(raise_server_exceptions=False)
        responses = {
            200: client.get("/v1/coverage"),
            400: client.get("/v1/search"),
            404: client.get("/nope"),
            405: client.put("/v1/search"),
            500: client.get("/boom"),
        }
        for status, response in responses.items():
            assert response.status_code == status
            assert_security_headers(response)
        assert_security_headers(client.get("/healthz"))
        assert_security_headers(client.get("/v1/openapi.json"))
        assert_security_headers(client.get("/v1/search", headers={"Authorization": "Bearer no"}))


def test_cors_is_off_by_default(tmp_path: Path) -> None:
    origin = {"Origin": "https://site.example.com"}
    with serve(tmp_path) as served:
        client = served.client()
        response = client.get("/v1/coverage", headers=origin)
        assert response.status_code == 200
        assert not [name for name in response.headers if name.startswith("access-control-")]
        preflight = client.options(
            "/v1/search", headers={**origin, "Access-Control-Request-Method": "GET"}
        )
        assert preflight.status_code == 405
        assert not [name for name in preflight.headers if name.startswith("access-control-")]


def test_cors_allows_only_the_configured_origins(tmp_path: Path) -> None:
    settings = ServerSettings(cors_origins=("https://site.example.com",))
    with serve(tmp_path, settings=settings) as served:
        client = served.client()
        allowed = client.get("/v1/coverage", headers={"Origin": "https://site.example.com"})
        assert allowed.status_code == 200
        assert allowed.headers["access-control-allow-origin"] == "https://site.example.com"
        assert "access-control-allow-credentials" not in allowed.headers
        assert_security_headers(allowed)
        preflight = client.options(
            "/v1/search",
            headers={
                "Origin": "https://site.example.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization, content-type",
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers["access-control-allow-origin"] == "https://site.example.com"
        assert "POST" in preflight.headers["access-control-allow-methods"]
        other = client.get("/v1/coverage", headers={"Origin": "https://other.example.net"})
        assert other.status_code == 200 and "access-control-allow-origin" not in other.headers
        refused = client.options(
            "/v1/search",
            headers={"Origin": "https://other.example.net", "Access-Control-Request-Method": "GET"},
        )
        assert "access-control-allow-origin" not in refused.headers


# ------------------------------------------------------------------------ modes


def mode_of(client: TestClient, **kwargs: Any) -> str:
    return data_of(client.get("/v1/coverage", **kwargs))["mode"]


def test_a_shared_install_is_shared_for_everyone(tmp_path: Path) -> None:
    with serve(tmp_path) as served:
        assert mode_of(served.client()) == "shared"
        assert mode_of(served.client(local=True)) == "shared"
        assert mode_of(served.client(), headers=OPERATOR) == "shared"


def test_local_mode_comes_from_loopback_only_while_no_token_exists(tmp_path: Path) -> None:
    with serve_local(tmp_path) as served:
        assert mode_of(served.client(local=True)) == "local"
        assert mode_of(served.client(local=True), headers=PROXIED) == "shared"
        assert mode_of(served.client()) == "shared"  # not a loopback peer
        assert mode_of(served.client(local=True), headers={"Host": "attacker.example.com"}) == (
            "shared"
        )
        # Once any token exists, loopback alone is shared (mode.request_mode, tokens_configured).
        issue_token(served.rig.keystore)
        assert mode_of(served.client(local=True)) == "shared"


def test_with_a_token_configured_local_mode_needs_the_operators_token(tmp_path: Path) -> None:
    with serve(tmp_path, mode="local") as served:  # the rig's key store knows the operator token
        assert mode_of(served.client(local=True)) == "shared"
        assert mode_of(served.client(), headers=OPERATOR) == "local"  # from a non-loopback peer
        assert mode_of(served.client(local=True), headers=OPERATOR) == "local"
        assert mode_of(served.client(), headers={**OPERATOR, **PROXIED}) == "shared"
        issued = {"Authorization": f"Bearer {issue_token(served.rig.keystore)}"}
        assert mode_of(served.client(local=True), headers=issued) == "shared"


# ------------------------------------------------------------- auth and limits


def test_an_invalid_token_is_401_and_never_anonymous(tmp_path: Path) -> None:
    with serve(tmp_path) as served:
        response = served.client().get(
            "/v1/coverage", headers={"Authorization": "Bearer not-a-token-anyone-issued"}
        )
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == WWW_AUTHENTICATE
        assert error_of(response)["kind"] == "unauthorized"
        assert error_of(response)["message"] == UNAUTH_INVALID
        assert "not-a-token" not in response.text
        assert served.rig.standins.calls == []


def test_require_token_gates_the_tools_but_not_health_or_the_document(tmp_path: Path) -> None:
    with serve(tmp_path, require_token=True) as served:
        client = served.client()
        for path in ("/v1/coverage", "/v1/tombstones/version"):
            refused = client.get(path)
            assert refused.status_code == 401 and error_of(refused)["message"] == UNAUTH_REQUIRED
            assert refused.headers["www-authenticate"] == WWW_AUTHENTICATE
        token = issue_token(served.rig.keystore)
        admitted = client.get("/v1/coverage", headers={"Authorization": f"Bearer {token}"})
        assert admitted.status_code == 200 and token not in admitted.text
        assert client.get("/v1/coverage", headers=OPERATOR).status_code == 200
        assert data_of(client.get("/healthz")) == {"status": "ok"}
        assert client.get("/healthz?anything=1").status_code == 200
        document = client.get("/v1/openapi.json")
        assert document.status_code == 200 and document.json()["openapi"].startswith("3.")


def test_the_plan_limit_is_enforced_before_any_work(tmp_path: Path) -> None:
    plans = {
        "anonymous": {"per_minute": 2, "per_day": 0},
        "free": {"per_minute": 0, "per_day": 0},
        "operator": {"per_minute": 0, "per_day": 0},
    }
    with serve(tmp_path, plans=plans) as served:
        client = served.client(address="203.0.113.5")
        assert client.get("/v1/search", params={"query": "q"}).status_code == 200
        assert client.get("/v1/coverage").status_code == 200
        before = len(served.rig.standins.calls)
        third = client.get("/v1/search", params={"zebra_param": "1"})  # not even validated
        assert third.status_code == 429 and third.headers["retry-after"] == "60"
        assert error_of(third)["kind"] == "rate_limited"
        assert error_of(third)["retry_after_s"] == 60
        assert len(served.rig.standins.calls) == before
        # Another caller, and a caller with a token, have their own allowance.
        assert served.client(address="198.51.100.7").get("/v1/coverage").status_code == 200
        assert client.get("/v1/coverage", headers=OPERATOR).status_code == 200
        # Health and the document are not counted.
        assert client.get("/healthz").status_code == 200
        served.rig.clock.advance(60)
        assert client.get("/v1/coverage").status_code == 200


# --------------------------------------------------------------------- metering


def stored_bytes(keystore: KeyStore) -> bytes:
    return b"".join(
        path.read_bytes()
        for path in sorted(keystore.path.parent.glob(keystore.path.name + "*"))
        if path.is_file()
    )


def test_calls_are_metered_by_route_name_with_no_query_text(tmp_path: Path) -> None:
    with serve(tmp_path, plan=Plan(archive_requests=2)) as served:
        client = served.client()
        text = "zebra crossings 1999 quartz"
        window = {"date_from": "1999", "date_to": "1999"}
        assert client.get("/v1/search_past", params={"query": text, **window}).status_code == 200
        assert client.post("/v1/search_past", json={"query": text, **window}).status_code == 200
        assert client.get("/v1/fetch", params={"url": ZEBRA}).status_code == 200
        assert client.get("/v1/search", params={"quartz": text}).status_code == 400
        assert client.get("/v1/tombstones/version").status_code == 200
        assert client.get("/healthz").status_code == 200  # not metered
        assert client.get("/v1/coverage", headers=OPERATOR).status_code == 200
        report = served.rig.keystore.usage_report("2026-03")
        rows = {(row["plan"], row["route"]): row for row in report}
        assert set(rows) == {
            ("anonymous", "/v1/search_past"),
            ("anonymous", "/v1/fetch"),
            ("anonymous", "/v1/search"),
            ("anonymous", "/v1/tombstones/version"),
            ("operator", "/v1/coverage"),
        }
        searched = rows[("anonymous", "/v1/search_past")]
        assert (searched["calls"], searched["results"], searched["upstream_requests"]) == (2, 6, 0)
        fetched = rows[("anonymous", "/v1/fetch")]
        assert (fetched["calls"], fetched["results"], fetched["upstream_requests"]) == (1, 1, 3)
        refused = rows[("anonymous", "/v1/search")]
        assert (refused["calls"], refused["results"]) == (1, 0)
        stored = stored_bytes(served.rig.keystore)
        assert stored and b"quartz" not in stored and b"zebra" not in stored
        assert b"example.com" not in stored


def test_a_metering_failure_never_changes_the_answer(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with serve(tmp_path) as served:

        def broken(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("secret text")

        served.rig.keystore.meter = broken  # type: ignore[method-assign]
        with caplog.at_level(logging.WARNING):
            response = served.client().get("/v1/coverage")
        assert response.status_code == 200
        assert "RuntimeError" in caplog.text and "secret text" not in caplog.text


# --------------------------------------------------- tombstones, health, openapi


def test_the_tombstones_version_is_the_ledgers(tmp_path: Path) -> None:
    with serve(tmp_path) as served:
        exclusions = served.rig.app.exclusions
        response = served.client().get("/v1/tombstones/version")
        assert data_of(response) == {
            "version": exclusions.version(),
            "freshness": exclusions.freshness(),
        }
        assert response.json()["request"] == {"tool": "tombstones_version"}
        refused = served.client().get("/v1/tombstones/version?since=2005")
        assert refused.status_code == 400
        assert error_of(refused)["message"] == "this route takes no parameters"
        assert served.rig.server.calls == 0


def test_health_holds_no_data_and_touches_nothing(tmp_path: Path) -> None:
    with serve(tmp_path) as served:
        response = served.client().get("/healthz")
        assert data_of(response) == {"status": "ok"}
        assert response.json()["coverage"] is None and response.json()["request"] is None
        assert served.rig.standins.calls == [] and served.rig.runner.pending == 0
        assert served.rig.keystore.usage_report("2026-03") == []


def live_operations(asgi: Starlette) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for route in asgi.routes:
        assert isinstance(route, Route)
        found |= {(route.path, method) for method in route.methods or () if method != "HEAD"}
    return found


def test_the_openapi_document_matches_the_live_routes(tmp_path: Path) -> None:
    with serve(tmp_path) as served:
        client = served.client()
        document = client.get("/v1/openapi.json").json()
        from pastsearch import openapi

        assert document == openapi.build_openapi(served.rig.registry)
        documented = {
            (path, method.upper())
            for path, item in document["paths"].items()
            for method in item
            if method in ("get", "post", "put", "delete", "patch")
        }
        # The chat routes are added by their own module through extra_routes; this app has none.
        chat = {("/v1/models", "GET"), ("/v1/chat/completions", "POST")}
        assert chat <= documented
        assert live_operations(served.asgi) == documented - chat
        assert len(documented) == 9 * 2 + 1 + 3 + 2

        for path, item in document["paths"].items():
            operation = item.get("get")
            if operation is None or (path, "GET") in chat or path == "/v1/openapi.json":
                continue
            listed = [parameter["name"] for parameter in operation.get("parameters", [])]
            assert all(parameter["in"] == "query" for parameter in operation.get("parameters", []))
            for name in listed:
                response = client.get(path, params={name: "1"})
                message = (response.json().get("error") or {}).get("message", "")
                assert not message.startswith("unknown parameter"), (path, name)
            unlisted = client.get(path, params={"zz_unlisted": "1"})
            if path == "/healthz":
                assert unlisted.status_code == 200  # any query parameter is ignored there
            elif path == "/v1/tombstones/version":
                assert unlisted.status_code == 400
            else:
                assert unlisted.status_code == 400, path
                assert error_of(unlisted)["message"] == "unknown parameter zz_unlisted"
        assert served.rig.server.calls <= 2  # only the fetch and history probes sent anything


# ------------------------------------------------------- lifespan and handlers


def test_shutdown_steps_run_once_after_the_lifespans_exit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[str] = []

    def factory(label: str) -> Callable[[Any], contextlib.AbstractAsyncContextManager[None]]:
        @contextlib.asynccontextmanager
        async def lifespan(app: Any) -> Any:
            assert isinstance(app, Starlette)
            events.append(f"enter {label}")
            yield
            events.append(f"exit {label}")

        return lifespan

    def failing() -> None:
        events.append("shutdown 2")
        raise RuntimeError("secret text")

    async def awaited() -> None:
        events.append("shutdown 3")

    steps = [lambda: events.append("shutdown 1"), failing, awaited]
    with serve(tmp_path, lifespans=[factory("a"), factory("b")], on_shutdown=steps) as served:
        with caplog.at_level(logging.WARNING), served.client() as client:
            assert events == ["enter a", "enter b"]
            assert client.get("/healthz").status_code == 200
            assert events == ["enter a", "enter b"]
        assert events == [
            "enter a", "enter b", "exit b", "exit a", "shutdown 1", "shutdown 2", "shutdown 3",
        ]  # fmt: skip
        assert "RuntimeError" in caplog.text and "secret text" not in caplog.text
        # The app never closes what it was given: the runner still answers.
        assert served.rig.runner.closed is False
        assert served.client().get("/v1/coverage").status_code == 200


def test_build_app_refuses_bad_arguments(tmp_path: Path) -> None:
    with serve(tmp_path) as served:
        with pytest.raises(ValueError):
            api.build_app(served.rig.runner, served.gate, settings=None)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            api.build_app(
                served.rig.runner,
                served.gate,
                settings=ServerSettings(),
                on_shutdown=["x"],  # type: ignore[list-item]
            )
        routes = api.tool_routes(served.rig.runner, served.gate, ServerSettings())
        assert [route.path for route in routes] == [f"/v1/{name}" for name in tools.TOOL_NAMES]
        assert [route.name for route in routes] == list(tools.TOOL_NAMES)
        methods = {route.name: route.methods for route in routes}
        assert methods["verify_answer"] == {"POST"}
        assert methods["search"] == {"GET", "HEAD", "POST"}


def test_an_exception_in_a_route_is_the_internal_envelope_and_no_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def half_sent(request: Request) -> Response:
        async def body(scope: Any, receive: Any, send: Any) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            raise RuntimeError("secret text")

        return body  # type: ignore[return-value]

    extra = [Route("/boom", boom, methods=["GET"]), Route("/half", half_sent, methods=["GET"])]
    with serve(tmp_path, extra_routes=extra) as served:
        with caplog.at_level(logging.DEBUG):
            response = served.client(raise_server_exceptions=False).get("/boom")
            # The exception stops at the app's own boundary: the server never sees its text.
            again = served.client(raise_server_exceptions=True).get("/boom")
        for answer in (response, again):
            assert answer.status_code == 500
            assert error_of(answer) == {
                "kind": "internal",
                "message": "Internal error.",
                "retry_after_s": None,
            }
            for name, value in security_headers().items():
                assert answer.headers[name] == value
            assert "secret text" not in answer.text
        assert "unhandled RuntimeError" in caplog.text and "secret text" not in caplog.text
        # A response that had already started cannot be replaced; nothing is raised or shown.
        with caplog.at_level(logging.DEBUG):
            started = served.client(raise_server_exceptions=True).get("/half")
        assert started.status_code == 200 and "secret text" not in caplog.text


def test_the_exception_handler_of_last_resort_adds_the_headers_itself(tmp_path: Path) -> None:
    # Starlette sends this handler's response from outside the user middleware (an exception
    # raised by a middleware itself lands here), so it must carry the headers on its own.
    with serve(tmp_path) as served:
        handler = served.asgi.exception_handlers[Exception]
        request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
        import asyncio

        response = asyncio.run(handler(request, RuntimeError("secret text")))  # type: ignore[arg-type, misc]
        assert response.status_code == 500 and b"secret text" not in response.body
        assert json.loads(response.body)["error"]["kind"] == "internal"
        for name, value in security_headers().items():
            assert response.headers[name] == value
        value_error = asyncio.run(handler(request, ValueError("secret text")))  # type: ignore[arg-type, misc]
        assert value_error.status_code == 500 and b"secret text" not in value_error.body


def test_the_demo_tags_of_the_scope_reach_the_tool(tmp_path: Path) -> None:
    seen: list[dict[str, str]] = []

    class TagMiddleware:
        def __init__(self, app: Any) -> None:
            self.app = app

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] == "http":
                scope[SCOPE_TAGS_KEY] = {"demo_fault": "timeout", "other": "dropped"}
            await self.app(scope, receive, send)

    with serve(tmp_path) as served:
        original = served.rig.standins.search

        def recording(*args: Any, **kwargs: Any) -> Any:
            seen.append(dict(tools.current_tags()))
            return original(*args, **kwargs)

        runner = tools.ToolRunner(
            served.rig.app,
            served.rig.registry,
            tools.Retrieval(**{**vars(served.rig.standins.retrieval()), "search": recording}),
        )
        try:
            asgi = api.build_app(runner, served.gate, settings=ServerSettings())
            client = TestClient(TagMiddleware(asgi))
            assert client.get("/v1/search", params={"query": "q"}).status_code == 200
            assert TestClient(asgi).get("/v1/search", params={"query": "q"}).status_code == 200
        finally:
            runner.close()
        assert seen == [{"demo_fault": "timeout"}, {}]


# ------------------------------------------- the real retrieval code, no stand-in

FIRST_TEXT = (
    "The new zebra crossings went in on Monday and the school traffic changed at once. "
    "Parents said the walk to the gate felt calmer than it had all year."
)
SECOND_TEXT = (
    "Council minutes: two more zebra crossings were approved near the market, "
    "to be painted before the summer fair."
)
MARKET = "https://news.example.org/2005/market-crossings.html"
CAPTURE_14 = "20050601000000"
CDX_HEADER = ["urlkey", "timestamp", "original", "mimetype", "statuscode", "digest", "length"]


class Archive:
    """The whole mock web of the real-code tests: the CDX API, while ``open``; nothing else ever.

    Any other request, and any request at all once ``open`` is False, fails the test.
    """

    def __init__(self) -> None:
        self.open = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if self.open and host == "web.archive.org" and path == "/cdx/search/cdx":
            rows = [
                ["com,example)/zebra-2005.html", CAPTURE_14, ZEBRA, "text/html", "200",
                 "A" * 32, "2048"],
                ["com,example)/zebra-2005.html", "20050901000000", ZEBRA, "text/html", "200",
                 "B" * 32, "2210"],
            ]  # fmt: skip
            return httpx.Response(200, json=[CDX_HEADER, *rows])
        raise AssertionError(f"the test sent a request it must not send, to {host}")


@dataclass
class Real:
    """A real ``App`` over a temporary store, the real binding, and the app built over them."""

    app: Any
    server: Any
    archive: Archive
    runner: tools.ToolRunner
    keystore: KeyStore
    asgi: Starlette

    def client(self, *, local: bool = False) -> TestClient:
        if local:
            return TestClient(self.asgi, base_url=LOCAL_URL, client=LOOPBACK)
        return TestClient(self.asgi)


@contextlib.contextmanager
def serve_real(tmp_path: Path, *, mode: str = "shared") -> Iterator[Real]:
    archive = Archive()
    clock = FakeClock()
    app, server = make_app(
        tmp_path, mode=mode, respond=archive, clock=clock, enable_arquivo=False, enable_hn=False,
        enable_commoncrawl=False, check_dead_limit=0,
    )  # fmt: skip
    runner: tools.ToolRunner | None = None
    keystore: KeyStore | None = None
    try:
        for url, text, dateline in (
            (ZEBRA, FIRST_TEXT, "2005-05-10"),
            (MARKET, SECOND_TEXT, "2005-03-02"),
        ):
            page = Page(
                url=url,
                host="",
                title="Zebra crossings",
                source="wayback",
                capture_ts="2005-06-01T00:00:00Z",
                dateline=dateline,
                replay_url=f"https://web.archive.org/web/{CAPTURE_14}/{url}",
            )
            _, created = app.store.add_page(page, text)
            assert created
        runner = tools.ToolRunner(app, tools.ToolRegistry())  # no retrieval given: the real one
        assert runner.retrieval is tools.BUILD2
        # No token at all in local mode, so that loopback alone is local (mode.request_mode).
        keystore = make_keystore(
            tmp_path, operator_token=None if mode == "local" else OPERATOR_TOKEN, clock=clock
        )
        asgi = api.build_app(runner, Gate(app.cfg, keystore), settings=ServerSettings())
        yield Real(app, server, archive, runner, keystore, asgi)
    finally:
        if runner is not None:
            runner.close(close_app=True)
        else:
            app.close()
        if keystore is not None:
            keystore.close()


def test_the_real_tools_answer_over_http_from_a_temporary_store(tmp_path: Path) -> None:
    window = {"date_from": "2005", "date_to": "2005"}
    with serve_real(tmp_path) as real:
        client = real.client()

        # history needs the Archive's CDX list once; after that the store's cache answers.
        first = data_of(client.get("/v1/history", params={"url": ZEBRA}))
        assert list(first) == DATA_KEYS["history"] and first["url"] == ZEBRA
        assert [version["first_ts"] for version in first["versions"]] == [
            CAPTURE_14,
            "20050901000000",
        ]
        assert real.server.calls == 1 and real.server.hosts() == ["web.archive.org"]
        real.archive.open = False  # from here on, no request of any kind is answered

        assert data_of(client.get("/v1/history", params={"url": ZEBRA})) == first

        found = data_of(
            client.get("/v1/search_past", params={"query": "zebra crossings", **window})
        )
        assert list(found) == DATA_KEYS["search_past"]
        assert {hit["url"] for hit in found["hits"]} == {ZEBRA, MARKET}
        assert all(hit["label"] == "P1" and hit["hit_id"] for hit in found["hits"])
        assert found["window"] == {"from": "2005-01-01", "to": "2005-12-31"}
        answer_id = found["answer_id"]
        hit_id = next(hit["hit_id"] for hit in found["hits"] if hit["url"] == ZEBRA)

        by_id = data_of(client.post("/v1/history", json={"answer_id": answer_id, "hit_id": hit_id}))
        assert by_id == first

        stored = data_of(client.get("/v1/search", params={"query": "market"}))
        assert list(stored) == DATA_KEYS["search"]
        assert [hit["url"] for hit in stored["hits"]] == [MARKET]

        fetched = data_of(client.get("/v1/fetch", params={"url": ZEBRA, "when": CAPTURE_14}))
        assert list(fetched) == DATA_KEYS["fetch"]
        assert fetched["fetched_via"] == "local" and fetched["page"]["url"] == ZEBRA
        # No text on a shared server. The label is for the instant asked about: dated before it.
        assert fetched["text"] == "" and fetched["label"] == "E"

        counted = data_of(client.get("/v1/timeline", params={"query": "zebra", **window}))
        assert list(counted) == DATA_KEYS["timeline"]
        assert [(bucket["start"], bucket["total"]) for bucket in counted["buckets"]] == [
            ("2005", 2)
        ]

        trails = data_of(
            client.get("/v1/trails", params={"answer_id": answer_id, "hit_id": hit_id})
        )
        assert list(trails) == DATA_KEYS["trails"]
        assert trails["answer_id"] == answer_id and isinstance(trails["trails"], list)
        stale = client.get("/v1/trails", params={"answer_id": "a" + "b" * 26, "hit_id": hit_id})
        assert stale.status_code == 400

        answered = data_of(
            client.post("/v1/answer_past", json={"question": "zebra crossings", **window})
        )
        assert list(answered) == DATA_KEYS["answer_past"]
        quotes = answered["answer"]["period"]
        assert {quote["url"] for quote in quotes} == {ZEBRA, MARKET}
        for quote in quotes:
            assert quote["text"] in (FIRST_TEXT + SECOND_TEXT) and len(quote["text"].split()) <= 25
            assert quote["text"] in answered["text"]
        assert answered["validation"] == {"ok": True, "errors": [], "dropped": []}

        verified = data_of(client.post("/v1/verify_answer", json={"answer": answered["answer"]}))
        assert verified == {"report": {"ok": True, "errors": [], "dropped": []}}
        forged = json.loads(json.dumps(answered["answer"]))
        forged["period"][0]["text"] = "zebra crossings were never built"
        report = data_of(client.post("/v1/verify_answer", json={"answer": forged}))["report"]
        assert report["ok"] is False and report["errors"][0]["rule"] == "not_exact"

        covered = data_of(client.get("/v1/coverage"))
        assert list(covered) == DATA_KEYS["coverage"]
        assert covered["mode"] == "shared"
        assert covered["tools"] == [name for name in tools.TOOL_NAMES if name != "host_as_of"]
        lanes = {lane["name"]: lane["status"] for lane in covered["lanes"]}
        assert lanes == {
            "local": "ready",
            "delicious": "not_enabled",
            "arquivo": "not_enabled",
            "hn": "not_enabled",
        }
        assert covered["questions_kept_days"] == real.app.cfg.asks_retention_days == 30

        refused = client.get("/v1/host_as_of", params={"host": "www.example.com", **window})
        assert refused.status_code == 403

        tombstones = data_of(client.get("/v1/tombstones/version"))
        assert tombstones["version"] == real.app.exclusions.version()

        # After the one CDX request, nothing at all was sent.
        assert real.server.calls == 1
        usage = {row["route"]: row for row in real.keystore.usage_report("2026-03")}
        assert usage["/v1/history"]["upstream_requests"] == 1
        assert usage["/v1/search_past"]["results"] == 2


def test_the_real_local_tools_answer_over_http(tmp_path: Path) -> None:
    window = {"date_from": "2005", "date_to": "2005"}
    with serve_real(tmp_path, mode="local") as real:
        client = real.client(local=True)
        assert data_of(client.get("/v1/coverage"))["mode"] == "local"

        listed = data_of(client.get("/v1/host_as_of", params={"host": "www.example.com", **window}))
        assert list(listed) == DATA_KEYS["host_as_of"] and listed["host"] == "www.example.com"
        assert [row["original"] for row in listed["captures"]] == [ZEBRA, ZEBRA]
        assert listed["complete"] is True and real.server.calls == 1
        real.archive.open = False

        again = data_of(client.post("/v1/host_as_of", json={"host": "www.example.com", **window}))
        assert again == listed

        fetched = data_of(client.get("/v1/fetch", params={"url": ZEBRA, "when": CAPTURE_14}))
        assert fetched["fetched_via"] == "local" and fetched["text"] == FIRST_TEXT
        cut = data_of(
            client.get("/v1/fetch", params={"url": ZEBRA, "when": CAPTURE_14, "max_chars": 13})
        )
        assert cut["text"] == FIRST_TEXT[:13] and cut["truncated"] is True

        found = data_of(client.get("/v1/search_past", params={"query": "zebra", **window}))
        assert {hit["url"] for hit in found["hits"]} == {ZEBRA, MARKET}
        assert found["dead_pages"] == []

        # A proxied request to the same install is shared: no text, no host_as_of.
        shared = data_of(
            client.get("/v1/fetch", params={"url": ZEBRA, "when": CAPTURE_14}, headers=PROXIED)
        )
        assert shared["text"] == ""
        assert client.get("/v1/host_as_of", params={"host": "www.example.com", **window},
                          headers=PROXIED).status_code == 403  # fmt: skip
        assert real.server.calls == 1


def test_a_real_shared_fetch_of_an_unknown_page_reaches_only_the_archive(tmp_path: Path) -> None:
    """The not-a-proxy rule over HTTP with the real fetch chain: a trap on any other host."""
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if not tools.egress_allowed(request.url.host):
            raise AssertionError("a shared server sent a request to a host that is not an archive")
        if request.url.path == "/wayback/available":
            return httpx.Response(200, json={"url": "x", "archived_snapshots": {}})
        return httpx.Response(404, text="not here")

    app, server = make_app(tmp_path, respond=respond, enable_commoncrawl=False)
    runner = tools.ToolRunner(app, tools.ToolRegistry())
    keystore = make_keystore(tmp_path)
    try:
        asgi = api.build_app(runner, Gate(app.cfg, keystore), settings=ServerSettings())
        response = TestClient(asgi).get("/v1/fetch", params={"url": "https://blog.example.net/x"})
        assert response.status_code == 404 and error_of(response)["kind"] == "not_found"
        assert seen == ["archive.org"]
        private = TestClient(asgi).get("/v1/fetch", params={"url": "http://10.1.2.3/admin"})
        assert private.status_code == 403 and seen == ["archive.org"]
    finally:
        runner.close(close_app=True)
        keystore.close()
    assert server.calls == 1
