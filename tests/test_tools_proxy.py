"""A shared server is not a proxy: the proof, with the stand-ins and with the real functions.

In shared mode no caller may make the server request a live address, a private or
loopback address, or anything but the archive services. ``Net`` has no list of allowed
hosts, so the rule rests on which calls the serving layer makes; these tests pin those
calls. The transport of every shared test here is ``trap_responder``, which fails the
test on any request to a host that is not an archive service, and each rule has a control
in local mode that shows the test can fail.

The stand-ins send the requests the real functions would send, through the ``App``'s own
``Net``. The last tests bind the real functions over a seeded temporary store.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from pastsearch import tools
from pastsearch.models import Hit, Page
from tests import trackc_standins as standins
from tests.test_tools import PAGES, Real
from tests.trackc_standins import Plan, Rig, make_rig

URL = "https://www.example.com/zebra-2005.html"
WINDOW = {"date_from": "2005", "date_to": "2005"}
PRIVATE_ADDRESSES = (
    "http://127.0.0.1:9/x",
    "http://router.local/",
    "http://[fd00::1]/",
    "http://2130706433/",
    "http://127.1/",
    "https://web.archive.org/web/20050601000000/http://10.1.2.3/",
)
STEERING_ADDRESSES = (
    "http://www.example.com/../../../save/http://www.example.net/",
    "http://www.example.com/%2e%2e/%2e%2e/save/x",
)
QUESTION = "zebra crossings 1999 quartz"


@pytest.fixture
def make(tmp_path: Path) -> Iterator[Callable[..., Rig]]:
    """A factory of rigs, each under its own folder of tmp_path; all closed after the test."""
    rigs: list[Rig] = []

    def build(**kwargs: Any) -> Rig:
        home = tmp_path / f"rig{len(rigs)}"
        home.mkdir()
        rigs.append(make_rig(home, **kwargs))
        return rigs[-1]

    yield build
    for rig in rigs:
        rig.close()


def run(rig: Rig, name: str, args: Any, mode: str | None = None) -> tools.CallOutcome:
    chosen = mode if mode is not None else rig.app.cfg.mode
    return asyncio.run(rig.runner.call(name, args, mode=chosen, deadline_s=10))


def kind_of(outcome: tools.CallOutcome) -> str | None:
    error = outcome.envelope["error"]
    return None if error is None else error["kind"]


def refusal(outcome: tools.CallOutcome) -> tuple[str | None, str | None]:
    error = outcome.envelope["error"]
    assert error is not None, outcome.envelope["data"]
    return error["kind"], error["message"]


def tool_calls(rig: Rig) -> list[standins.Call]:
    """The recorded calls of retrieval functions (the budget is opened for every call that runs)."""
    return [call for call in rig.standins.calls if call.name != "ensure_budget"]


def every_shared_tool(
    call: Callable[[str, dict[str, Any]], tools.CallOutcome],
) -> dict[str, tools.CallOutcome]:
    """One valid call of every tool a shared server offers, in an order that feeds the ids on."""
    done: dict[str, tools.CallOutcome] = {}
    done["search_past"] = call("search_past", {"query": "zebra crossings", **WINDOW})
    found = done["search_past"].envelope["data"]
    ids = {"answer_id": found["answer_id"], "hit_id": found["hits"][0]["hit_id"]}
    done["search"] = call("search", {"query": "zebra crossings"})
    done["fetch"] = call("fetch", {"url": URL})
    done["history"] = call("history", {"url": URL})
    done["history by id"] = call("history", ids)
    done["timeline"] = call("timeline", {"query": "zebra crossings", **WINDOW})
    done["trails"] = call("trails", ids)
    done["answer_past"] = call("answer_past", {"question": "zebra crossings", **WINDOW})
    answer = done["answer_past"].envelope["data"]["answer"]
    done["verify_answer"] = call("verify_answer", {"answer": answer})
    done["coverage"] = call("coverage", {})
    return done


# ------------------------------------------------------------ 1 to 3: egress


def test_every_shared_tool_reaches_only_the_archive_services(make: Callable[..., Rig]) -> None:
    rig = make(mode="shared", plan=Plan(archive_requests=2))
    done = every_shared_tool(lambda name, args: run(rig, name, args))
    assert {name.split(" ")[0] for name in done} == set(rig.registry.names("shared"))
    for name, outcome in done.items():
        assert outcome.envelope["ok"], (name, outcome.envelope["error"])
        assert kind_of(outcome) != "internal"
    hosts = rig.server.hosts()
    # The control inside the test: the stand-ins really sent requests through the App's Net.
    assert len(hosts) >= 5
    assert {"archive.org", "web.archive.org"} <= set(hosts)
    for host in hosts:
        assert tools.egress_allowed(host), host
    # 3. The calls the serving layer made: the request's mode, and never worker or question.
    fetches = [call for call in rig.standins.calls if call.name == "fetch"]
    assert fetches
    for call in fetches:
        assert call.kwargs["mode"] == "shared"
        assert "worker" not in call.kwargs and "question" not in call.kwargs
        assert len(call.args) == 4
    searches = [call for call in rig.standins.calls if call.name == "search_past"]
    assert searches
    for call in searches:
        assert call.args[6] == "shared"
    for call in rig.standins.calls:
        assert "worker" not in call.kwargs, call.name
    assert not [call for call in rig.standins.calls if call.name == "wayback.host_captures"]


def test_the_same_fetch_in_local_mode_reaches_the_pages_own_host(make: Callable[..., Rig]) -> None:
    # The control of the test above: this request is what the trap would have caught.
    local = make(mode="local", respond=standins.open_responder())
    assert run(local, "fetch", {"url": URL}).envelope["ok"]
    assert "www.example.com" in local.server.hosts()
    assert not tools.egress_allowed("www.example.com")
    # With the trap as its transport the local call cannot hide the request: the stand-in
    # notes the failed live request the way the real fetch does, and the host is on record.
    trapped = make(mode="local")
    with pytest.raises(AssertionError, match="non-archive host"):
        trapped.app.net.get(URL, kind="live")
    assert trapped.server.hosts() == ["www.example.com"]
    # A shared call of the same address, on a server whose own configuration is local, sends
    # nothing to the page's host: the mode that counts is the request's.
    proxied = make(mode="local")
    assert run(proxied, "fetch", {"url": URL}, mode="shared").envelope["ok"]
    assert proxied.server.hosts() == ["archive.org"]
    assert [call.kwargs["mode"] for call in proxied.standins.calls if call.name == "fetch"] == [
        "shared"
    ]


def test_a_shared_search_makes_no_live_check_and_a_local_one_does(make: Callable[..., Rig]) -> None:
    shared = make(mode="shared")
    env = run(shared, "search_past", {"query": "zebra crossings", **WINDOW}).envelope
    assert env["ok"] and shared.server.calls == 0
    assert env["coverage"]["lanes"]["live_check"]["status"] == "not_enabled"
    local = make(mode="local", respond=standins.open_responder())
    assert run(local, "search_past", {"query": "zebra crossings", **WINDOW}).envelope["ok"]
    assert local.server.hosts() == ["www.example.com"]
    # The binding has no field for the live-page check, so no surface can call it.
    assert "live_check" not in {field for field in tools.Retrieval.__dataclass_fields__}
    assert len(tools.Retrieval.__dataclass_fields__) == 12


# ------------------------------------------------------ 4: private addresses


@pytest.mark.parametrize("address", PRIVATE_ADDRESSES)
def test_a_private_address_is_refused_on_a_shared_server(
    make: Callable[..., Rig], address: str
) -> None:
    rig = make(mode="shared", respond=standins.open_responder())
    for name in ("fetch", "history"):
        outcome = run(rig, name, {"url": address})
        assert refusal(outcome) == ("forbidden_mode", tools.PRIVATE_MESSAGE)
        assert outcome.envelope["request"] == {"tool": name, "mode": "shared"}
        assert (outcome.results, outcome.upstream_requests) == (0, 0)
    assert rig.server.calls == 0
    assert rig.standins.calls == []
    # The control: in local mode the same address reaches the function.
    local = make(mode="local", plan=Plan(network=False))
    assert run(local, "fetch", {"url": address}).envelope["ok"]
    (call,) = [call for call in local.standins.calls if call.name == "fetch"]
    assert call.args[1] == address and call.kwargs["mode"] == "local"
    assert local.server.calls == 0


def test_a_private_address_found_by_id_is_refused_too(make: Callable[..., Rig]) -> None:
    page = Page(url="http://192.168.1.2/status", host="", source="local")
    hit = Hit(
        page=page,
        lane="local",
        label="P2",
        hit_id=standins.hit_id_for(page.url, page.capture_ts),
    )
    rig = make(mode="shared", plan=Plan(hits=[hit]))
    found = run(rig, "search", {"query": "zebra"}).envelope["data"]
    ids = {"answer_id": found["answer_id"], "hit_id": hit.hit_id}
    assert refusal(run(rig, "history", ids)) == ("forbidden_mode", tools.PRIVATE_MESSAGE)
    assert rig.server.calls == 0
    assert not [call for call in rig.standins.calls if call.name == "wayback.history"]
    assert run(rig, "history", ids, mode="local").envelope["ok"]
    assert [call.args[0] for call in rig.standins.calls if call.name == "wayback.history"] == [
        page.url
    ]


# -------------------------------------------------------- 5: local-only rows


def test_a_local_only_row_never_leaves_a_shared_server(make: Callable[..., Rig]) -> None:
    rig = make(mode="shared", plan=Plan(leak=True, network=False))
    args = {"query": "zebra crossings", **WINDOW}
    withheld = run(rig, "search_past", args)
    assert refusal(withheld) == ("internal", tools.LEAK_MESSAGE)
    assert withheld.envelope["data"] is None and withheld.results == 0
    assert refusal(run(rig, "search", {"query": "zebra"})) == ("internal", tools.LEAK_MESSAGE)
    kept = run(rig, "search_past", args, mode="local").envelope
    assert kept["ok"]
    assert [hit["lane"] for hit in kept["data"]["hits"]].count("delicious") == 1
    # Without the leak the same shared call answers: the check does not refuse ordinary rows.
    clean = make(mode="shared", plan=Plan(network=False))
    answered = run(clean, "search_past", args).envelope
    assert answered["ok"] and len(answered["data"]["hits"]) == 3


def test_bookmark_evidence_alone_is_withheld(make: Callable[..., Rig]) -> None:
    # The default local-only hit would be caught by its lane and its n_users. This one has
    # neither: lane and source "local", nobody counted, and only bookmark evidence.
    page = Page(url="https://bookmarks.example.net/zebra", host="", source="local")
    hit = Hit(
        page=page,
        lane="local",
        label="U",
        evidence_basis="bookmark",
        evidence_count=1,
        evidence_date="2005-04-01",
        hit_id=standins.hit_id_for(page.url, None),
    )
    row = hit.to_dict()
    assert (row["lane"], row["source"], row["n_users"]) == ("local", "local", None)
    rig = make(mode="shared", plan=Plan(leak=True, local_only_hits=[hit], network=False))
    args = {"query": "zebra crossings", **WINDOW}
    assert refusal(run(rig, "search_past", args)) == ("internal", tools.LEAK_MESSAGE)
    assert run(rig, "search_past", args, mode="local").envelope["ok"]
    # The same row with evidence of another kind is an ordinary row.
    plain = Hit(page=page, lane="local", label="U", hit_id=hit.hit_id)
    other = make(mode="shared", plan=Plan(leak=True, local_only_hits=[plain], network=False))
    assert run(other, "search_past", args).envelope["ok"]


def test_a_shared_fetch_that_returned_page_text_is_withheld(make: Callable[..., Rig]) -> None:
    rig = make(mode="local", plan=Plan(network=False))
    # A retrieval function that ignored the mode would hand back stored text; the runner
    # checks what leaves, whatever the function did.
    real_fetch = rig.standins.fetch

    def careless(app: Any, url: str, *args: Any, **kwargs: Any) -> Any:
        return real_fetch(app, url, *args, **{**kwargs, "mode": "local"})

    runner = tools.ToolRunner(
        rig.app,
        rig.registry,
        tools.Retrieval(**{**vars(rig.standins.retrieval()), "fetch": careless}),
    )
    try:
        outcome = asyncio.run(runner.call("fetch", {"url": URL}, mode="shared", deadline_s=10))
        assert refusal(outcome) == ("internal", tools.LEAK_MESSAGE)
        kept = asyncio.run(runner.call("fetch", {"url": URL}, mode="local", deadline_s=10))
        assert kept.envelope["data"]["text"] != ""
    finally:
        runner.close()


# ------------------------------------------------------------- 6: steering


@pytest.mark.parametrize("mode", ["shared", "local"])
@pytest.mark.parametrize("address", STEERING_ADDRESSES)
def test_an_address_cannot_steer_a_request_on_an_archives_host(
    make: Callable[..., Rig], mode: str, address: str
) -> None:
    rig = make(mode=mode, respond=standins.open_responder())
    for name in ("fetch", "history"):
        outcome = run(rig, name, {"url": address})
        assert refusal(outcome) == ("bad_request", tools.UNSAFE_MESSAGE)
    assert rig.server.calls == 0
    assert rig.standins.calls == []
    # An ordinary address on the same host is served, so the refusal is about the dot segment.
    assert run(rig, "history", {"url": "http://www.example.com/save/x"}).envelope["ok"]


def test_why_a_dot_segment_is_refused() -> None:
    # The replay address is the archive's prefix followed by the caller's address as written.
    # The HTTP client collapses dot segments before it sends, so the request would leave the
    # replay prefix for another endpoint of the same host.
    prefix = "https://web.archive.org/web/2005id_/"
    steered = httpx.URL(prefix + STEERING_ADDRESSES[0])
    assert steered.host == "web.archive.org"
    assert not steered.path.startswith("/web/2005id_/")
    assert steered.path.startswith("/web/save/")
    assert httpx.URL(prefix + URL).path.startswith("/web/2005id_/")
    for address in STEERING_ADDRESSES:
        assert tools.unsafe_address(address)
        assert tools.unsafe_address(prefix + address)
    assert not tools.unsafe_address(URL) and not tools.unsafe_address(prefix + URL)


# -------------------------------------------------------- 7: verify_answer


def _answer(rig: Rig, mode: str) -> dict[str, Any]:
    outcome = run(rig, "answer_past", {"question": "zebra crossings", **WINDOW}, mode=mode)
    assert outcome.envelope["ok"], outcome.envelope["error"]
    return outcome.envelope["data"]["answer"]


def _validations(rig: Rig) -> int:
    return len([call for call in rig.standins.calls if call.name == "validate"])


def test_verify_answer_cannot_be_used_to_read_stored_text(make: Callable[..., Rig]) -> None:
    rig = make(mode="shared", plan=Plan(network=False))
    answer = _answer(rig, "shared")
    before = _validations(rig)
    # The answer answer_past gave still verifies on a shared server.
    checked = run(rig, "verify_answer", {"answer": answer})
    assert checked.envelope["data"] == {"report": {"ok": True, "errors": [], "dropped": []}}
    assert checked.envelope["request"] == {"tool": "verify_answer", "mode": "shared"}
    assert _validations(rig) == before + 1
    # Two guesses at the text of one page in one call: refused before the check runs.
    first = answer["period"][0]
    second = {**first, "n": 2, "text": "a guess at the words of the page", "start": 5, "end": 37}
    twice = {**answer, "period": [first, second], "later_copies": []}
    assert refusal(run(rig, "verify_answer", {"answer": twice})) == (
        "bad_request",
        tools.VERIFY_PAGE_MESSAGE,
    )
    # The page is counted as text, and across both sections.
    spread = {
        **answer,
        "period": [first],
        "later_copies": [{**second, "page_id": str(first["page_id"])}],
    }
    assert refusal(run(rig, "verify_answer", {"answer": spread})) == (
        "bad_request",
        tools.VERIFY_PAGE_MESSAGE,
    )
    assert _validations(rig) == before + 1
    # In local mode the same answer reaches the check.
    assert run(rig, "verify_answer", {"answer": twice}, mode="local").envelope["ok"]
    assert _validations(rig) == before + 2


@pytest.mark.parametrize("mode", ["shared", "local"])
def test_verify_answer_takes_a_bounded_number_of_quotes(
    make: Callable[..., Rig], mode: str
) -> None:
    rig = make(mode=mode, plan=Plan(network=False))
    answer = _answer(rig, mode)
    before = _validations(rig)
    quote = answer["period"][0]
    many = [{**quote, "n": n, "page_id": n} for n in range(1, tools.MAX_VERIFY_QUOTES + 2)]
    assert len(many) == tools.MAX_VERIFY_QUOTES + 1
    too_many = {**answer, "period": many, "later_copies": []}
    assert refusal(run(rig, "verify_answer", {"answer": too_many})) == (
        "bad_request",
        tools.VERIFY_SIZE_MESSAGE,
    )
    assert _validations(rig) == before
    # One fewer, each naming its own page, is checked.
    assert run(rig, "verify_answer", {"answer": {**too_many, "period": many[:-1]}}).envelope["ok"]
    assert _validations(rig) == before + 1


# ------------------------------------------------------------ 8: questions


def _holds(root: Path, word: bytes) -> list[str]:
    """The files under ``root`` whose bytes hold ``word``."""
    return sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
        if path.is_file() and word in path.read_bytes()
    )


def _ask(rig: Rig) -> None:
    searched = run(rig, "search_past", {"query": QUESTION, **WINDOW})
    assert searched.envelope["ok"] and searched.envelope["data"]["query"] == QUESTION
    assert run(rig, "answer_past", {"question": QUESTION, **WINDOW}).envelope["ok"]


def test_a_server_that_keeps_no_questions_writes_none_down(
    make: Callable[..., Rig], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        rig = make(mode="shared", plan=Plan(network=False), asks_retention_days=0)
        _ask(rig)
        assert rig.app.store.asks.count() == 0
        root = rig.app.cfg.archive_root
        assert root.is_dir() and any(root.rglob("*"))
        assert _holds(root, b"quartz") == []
        coverage = run(rig, "coverage", {}).envelope["data"]
        assert coverage["questions_kept_days"] == 0
        # The control: with the default retention the same search leaves one ask (the
        # search_past one; answer_past records nothing), so the test above can fail.
        keeping = make(mode="shared", plan=Plan(network=False))
        assert keeping.app.cfg.asks_retention_days > 0
        _ask(keeping)
        assert keeping.app.store.asks.count() == 1
        assert _holds(keeping.app.cfg.archive_root, b"quartz") != []
        told = run(keeping, "coverage", {}).envelope["data"]
        assert told["questions_kept_days"] == keeping.app.cfg.asks_retention_days
        # A refused question is not written anywhere either.
        refused = run(rig, "search_past", {"query": QUESTION, "zebra quartz": 1})
        assert refusal(refused) == ("bad_request", "unknown parameter")
    assert caplog.records, "nothing was logged at all, so the check below proves nothing"
    for record in caplog.records:
        assert "quartz" not in record.getMessage()
        assert "quartz" not in str(record.args)


# ------------------------------------- the real functions on a shared server


def _real_call(rig: Real) -> Callable[[str, dict[str, Any]], tools.CallOutcome]:
    return lambda name, args: rig.call(name, args)


def test_the_real_functions_reach_only_the_archive_services_in_shared_mode(
    tmp_path: Path,
) -> None:
    # The store is seeded, the Arquivo.pt lane and the live check are switched on, and the
    # transport fails the test on any host that is not an archive service.
    rig = Real(
        tmp_path,
        "shared",
        respond=standins.trap_responder(),
        enable_arquivo=True,
        check_dead_limit=10,
    )
    try:
        done = every_shared_tool(_real_call(rig))
        # An address the store does not hold, so the lookup has to ask the Archive.
        done["fetch elsewhere"] = rig.call("fetch", {"url": "https://www.example.org/gone.html"})
        done["history elsewhere"] = rig.call(
            "history", {"url": "https://www.example.org/gone.html"}
        )
        for name, outcome in done.items():
            assert kind_of(outcome) != "internal", name
            assert outcome.upstream_requests <= rig.app.cfg.per_answer_cap
        assert kind_of(done["fetch elsewhere"]) == "not_found"
        assert done["fetch"].envelope["data"]["text"] == ""
        hosts = rig.server.hosts()
        assert hosts, "no request was sent at all, so the trap proves nothing"
        assert {"arquivo.pt", "archive.org", "web.archive.org"} <= set(hosts)
        for host in hosts:
            assert tools.egress_allowed(host), host
        page_hosts = {httpx.URL(url).host for url in PAGES}
        assert not page_hosts & set(hosts)
        assert sum(outcome.upstream_requests for outcome in done.values()) >= 2
    finally:
        rig.close()


def test_the_real_fetch_in_local_mode_reaches_the_pages_own_host(tmp_path: Path) -> None:
    # The control: the same call in local mode asks the live web, which the trap would catch.
    home = tmp_path / "local"
    home.mkdir()
    local = Real(home, "local", respond=standins.open_responder())
    try:
        address = "https://www.example.org/still-here.html"
        outcome = local.call("fetch", {"url": address})
        assert outcome.envelope["ok"], outcome.envelope["error"]
        assert outcome.envelope["data"]["fetched_via"] == "live"
        assert local.server.hosts() == ["www.example.org"]
    finally:
        local.close()
    home = tmp_path / "shared"
    home.mkdir()
    shared = Real(home, "shared", respond=standins.open_responder())
    try:
        shared.call("fetch", {"url": "https://www.example.org/still-here.html"})
        assert shared.server.calls >= 1
        for host in shared.server.hosts():
            assert tools.egress_allowed(host), host
    finally:
        shared.close()


@pytest.mark.parametrize("mode", ["shared", "local"])
def test_the_real_functions_never_see_a_steering_or_private_address(
    tmp_path: Path, mode: str
) -> None:
    rig = Real(tmp_path, mode, respond=standins.open_responder())
    try:
        for name in ("fetch", "history"):
            for address in STEERING_ADDRESSES:
                assert refusal(rig.call(name, {"url": address})) == (
                    "bad_request",
                    tools.UNSAFE_MESSAGE,
                )
            for address in PRIVATE_ADDRESSES:
                outcome = rig.call(name, {"url": address})
                if mode == "shared":
                    assert refusal(outcome) == ("forbidden_mode", tools.PRIVATE_MESSAGE)
        if mode == "shared":
            assert rig.server.calls == 0
        for request in rig.server.requests:
            assert not request.url.path.startswith("/save")
            assert "/web/save" not in request.url.path
    finally:
        rig.close()


def test_the_real_verify_answer_refuses_two_quotes_of_one_page_on_a_shared_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pastsearch import citecheck

    rig = Real(tmp_path, "shared")
    try:
        answered = rig.call("answer_past", {"question": "zebra crossings", **WINDOW})
        answer = answered.envelope["data"]["answer"]
        seen: list[str] = []
        real_validate = citecheck.validate

        def recording(answer: Any, app: Any, mode: str) -> Any:
            seen.append(mode)
            return real_validate(answer, app, mode)

        monkeypatch.setattr(citecheck, "validate", recording)
        first = answer["period"][0]
        guess = {**first, "n": 2, "text": "a guess at the words of the page"}
        twice = {**answer, "period": [first, guess], "later_copies": []}
        assert refusal(rig.call("verify_answer", {"answer": twice})) == (
            "bad_request",
            tools.VERIFY_PAGE_MESSAGE,
        )
        assert seen == []
        assert rig.call("verify_answer", {"answer": answer}).envelope["ok"]
        assert seen == ["shared"]
        assert rig.server.calls == 0
    finally:
        rig.close()


def test_the_real_search_keeps_no_question_when_retention_is_zero(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        home = tmp_path / "none"
        home.mkdir()
        rig = Real(home, "shared", asks_retention_days=0)
        try:
            assert rig.call("search_past", {"query": QUESTION, **WINDOW}).envelope["ok"]
            assert rig.call("answer_past", {"question": QUESTION, **WINDOW}).envelope["ok"]
            assert rig.call("search", {"query": QUESTION}).envelope["ok"]
            assert rig.call("timeline", {"query": QUESTION, **WINDOW}).envelope["ok"]
            assert rig.app.store.asks.count() == 0
            assert _holds(rig.app.cfg.archive_root, b"quartz") == []
        finally:
            rig.close()
        home = tmp_path / "kept"
        home.mkdir()
        keeping = Real(home, "shared")
        try:
            assert keeping.call("search_past", {"query": QUESTION, **WINDOW}).envelope["ok"]
            assert keeping.call("answer_past", {"question": QUESTION, **WINDOW}).envelope["ok"]
            assert keeping.call("search", {"query": QUESTION}).envelope["ok"]
            assert keeping.call("timeline", {"query": QUESTION, **WINDOW}).envelope["ok"]
            # Only search_past records the question; the other tools keep nothing.
            assert keeping.app.store.asks.count() == 1
        finally:
            keeping.close()
    for record in caplog.records:
        assert "quartz" not in record.getMessage()
        assert "quartz" not in str(record.args)
