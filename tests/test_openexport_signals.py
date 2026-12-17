"""Tests for pastsearch.openexport.signals: robots.txt, Content Signals, TDMRep, aipref, opt-in."""

from __future__ import annotations

import hashlib
import json
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pastsearch.openexport.signals import (
    AGENT_PATTERN,
    MAX_REDIRECTS,
    ROBOTS_OUTCOMES,
    AgentEntry,
    AiAgents,
    HostCheck,
    OptIn,
    OptInEntry,
    PageSignals,
    RobotsGroup,
    Signals,
    at_capture,
    build_signals,
    content_signals,
    host_cleared,
    is_allowed,
    load_ai_agents,
    load_optin,
    load_recheck,
    opted_in,
    opted_out,
    page_signals,
    parse_robots,
    parse_tdmrep,
    robots_outcome,
)
from tests.helpers import T0

NOW_AT = datetime.fromtimestamp(T0, UTC)
NOW = NOW_AT.strftime("%Y-%m-%dT%H:%M:%SZ")
TODAY = NOW[:10]
HOST = "www.example.com"
CAPTURE_TS = "20080501120000"
CLEAN_ROBOTS = "User-agent: *\nDisallow:\n"
EVIDENCE = hashlib.sha256(b"signed permission letter, kept offline").hexdigest()


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _line(
    kind: str,
    *,
    host: str = HOST,
    status: int | None = 200,
    body: str | None = None,
    error: str | None = None,
    redirects: int = 0,
    time: str = NOW,
) -> dict[str, Any]:
    path = {"robots": "/robots.txt", "tdmrep": "/.well-known/tdmrep.json", "page": "/a.html"}[kind]
    url = f"https://{host}{path}"
    return {
        "host": host,
        "kind": kind,
        "url": url,
        "time": time,
        "status": status,
        "final_url": url if status is not None else None,
        "redirects": redirects,
        "error": error,
        "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest() if body else None,
        "body": body,
    }


def _clean_lines(host: str = HOST, time: str = NOW) -> list[dict[str, Any]]:
    return [
        _line("robots", host=host, body=CLEAN_ROBOTS, time=time),
        _line("tdmrep", host=host, status=404, time=time),
        _line("page", host=host, time=time),
    ]


def _write_recheck(tmp_path: Path, lines: list[dict[str, Any] | str]) -> Path:
    path = tmp_path / "recheck.jsonl"
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for line in lines:
            text = line if isinstance(line, str) else json.dumps(line, sort_keys=True)
            handle.write(text + "\n")
    return path


def _check(tmp_path: Path, lines: list[dict[str, Any]], host: str = HOST) -> HostCheck:
    return load_recheck(_write_recheck(tmp_path, lines))[host]


def _agents(tmp_path: Path, extra: list[dict[str, str]] | None = None, **top: Any) -> AiAgents:
    agents = [
        {
            "name": "GPTBot",
            "purpose": "ai",
            "source_url": "https://docs.example.com/crawlers/gptbot",
            "read_on": "2026-02-01",
        },
        {
            "name": "ExampleHarvester",
            "purpose": "ai",
            "source_url": "https://docs.example.org/harvester",
            "read_on": "2026-02-01",
        },
        {
            "name": "Googlebot",
            "purpose": "search",
            "source_url": "https://docs.example.net/search-crawlers",
            "read_on": "2026-02-01",
        },
    ]
    data: dict[str, Any] = {"updated_on": "2026-02-01", "agents": agents + (extra or [])}
    data.update(top)
    path = tmp_path / "ai_agents.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return load_ai_agents(path, today=TODAY)


def _capture(**kwargs: Any) -> Signals:
    values: dict[str, Any] = {
        "ts": CAPTURE_TS,
        "robots_status": None,
        "robots_text": None,
        "tdmrep_status": None,
        "tdmrep_text": None,
    }
    values.update(kwargs)
    return at_capture(**values)


def _now(**kwargs: Any) -> Signals:
    values: dict[str, Any] = {
        "when": "now",
        "ts": "20260301120000",
        "robots_status": 200,
        "robots_text": CLEAN_ROBOTS,
        "tdmrep_status": 404,
        "tdmrep_text": None,
    }
    values.update(kwargs)
    return build_signals(**values)


def _host_check(signals: Signals, checked_at: str = NOW) -> HostCheck:
    return HostCheck(host=HOST, checked_at=checked_at, signals=signals)


# --- constants -----------------------------------------------------------------


def test_constants_match_the_contract() -> None:
    assert ROBOTS_OUTCOMES == ("rules", "no_rules", "disallow_all", "excluded", "not_held")
    assert MAX_REDIRECTS == 5
    assert AGENT_PATTERN.pattern == r"bot|crawl|spider|ai|gpt|llm|train"
    assert AGENT_PATTERN.search("NewAIBot") and not AGENT_PATTERN.search("examplehrvstr")


# --- RFC 9309 --------------------------------------------------------------------


def test_a_group_for_a_listed_agent_overrides_the_star_group() -> None:
    groups = parse_robots("User-agent: *\nDisallow: /\n\nUser-agent: ExampleBot\nAllow: /\n")
    assert is_allowed(groups, "ExampleBot/2.1", "/page") is True
    assert is_allowed(groups, "OtherBot", "/page") is False
    # A group with no rules at all also replaces the star group for its agent.
    empty = parse_robots("User-agent: *\nDisallow: /\n\nUser-agent: quietbot\n")
    assert is_allowed(empty, "quietbot", "/x") is True


def test_two_groups_naming_one_token_are_combined() -> None:
    groups = parse_robots(
        "User-agent: examplebot\nDisallow: /a\n\nUser-agent: *\nDisallow: /c\n\n"
        "User-agent: ExampleBot\nDisallow: /b\n"
    )
    assert is_allowed(groups, "examplebot", "/a/1") is False
    assert is_allowed(groups, "examplebot", "/b/1") is False
    assert is_allowed(groups, "examplebot", "/c/1") is True  # the star group does not apply
    assert is_allowed(groups, "*", "/c/1") is False


def test_longest_match_wins_and_allow_wins_a_tie() -> None:
    groups = parse_robots(
        "User-agent: *\nDisallow: /folder\nAllow: /folder/page\nAllow: /tie\nDisallow: /tie\n"
    )
    assert is_allowed(groups, "*", "/folder/page.html") is True
    assert is_allowed(groups, "*", "/folder/other.html") is False
    assert is_allowed(groups, "*", "/tie/x") is True
    longer_disallow = parse_robots("User-agent: *\nAllow: /a\nDisallow: /a/b\n")
    assert is_allowed(longer_disallow, "*", "/a/b/c") is False


def test_star_and_dollar_wildcards_and_the_query() -> None:
    groups = parse_robots(
        "User-agent: *\nDisallow: /*.pdf$\nDisallow: /*?session=\nDisallow: /exact$\n"
    )
    assert is_allowed(groups, "*", "/docs/report.pdf") is False
    assert is_allowed(groups, "*", "/docs/report.pdf?x=1") is True
    assert is_allowed(groups, "*", "/page?session=12") is False
    assert is_allowed(groups, "*", "/page?other=1") is True
    assert is_allowed(groups, "*", "/exact") is False
    assert is_allowed(groups, "*", "/exact/more") is True


def test_percent_encoding_is_compared_after_normalising() -> None:
    groups = parse_robots("User-agent: *\nDisallow: /caf%c3%a9\nDisallow: /%7Euser\n")
    assert is_allowed(groups, "*", "/café/menu") is False
    assert is_allowed(groups, "*", "/~user/home") is False
    assert is_allowed(groups, "*", "/cafe/menu") is True


def test_robots_txt_itself_is_always_allowed_and_no_group_allows_all() -> None:
    groups = parse_robots("User-agent: *\nDisallow: /\n")
    assert is_allowed(groups, "*", "/robots.txt") is True
    assert is_allowed((), "*", "/anything") is True
    assert is_allowed(parse_robots("User-agent: otherbot\nDisallow: /\n"), "mybot", "/x") is True


def test_parse_robots_reads_groups_as_rfc_9309_describes() -> None:
    text = (
        "﻿Disallow: /before-any-agent\r\n"
        "# a comment line\r\n"
        "User-agent: FirstBot/1.0 (+https://www.example.com/bot)\r\n"
        "Sitemap: https://www.example.com/sitemap.xml\r\n"
        "User-agent: SecondBot\r\n"
        "Disallow: /private # trailing comment\r\n"
        "Disallow:\r\n"
        "Crawl-delay: 5\r\n"
        "Allow: /private/open\r\n"
        "User-agent: 123\r\n"
        "user-AGENT: *\r\n"
        "disallow: /tmp\r\n"
    )
    groups = parse_robots(text)
    assert groups == (
        RobotsGroup(
            agents=("firstbot", "secondbot"),
            rules=(("disallow", "/private"), ("allow", "/private/open")),
        ),
        RobotsGroup(agents=("*",), rules=(("disallow", "/tmp"),)),
    )


@pytest.mark.parametrize(
    ("groups", "token", "path"),
    [
        ("text", "*", "/"),
        ([{"agents": ["*"]}], "*", "/"),
        ((), "", "/"),
        ((), "1234", "/"),
        ((), 5, "/"),
        ((), "*", "page"),
        ((), "*", None),
    ],
)
def test_is_allowed_refuses_bad_input(groups: Any, token: Any, path: Any) -> None:
    with pytest.raises(ValueError):
        is_allowed(groups, token, path)


def test_robots_group_refuses_bad_values() -> None:
    with pytest.raises(ValueError):
        RobotsGroup(agents=(), rules=())
    with pytest.raises(ValueError):
        RobotsGroup(agents=("Upper",), rules=())
    with pytest.raises(ValueError):
        RobotsGroup(agents=("*",), rules=(("block", "/"),))


# --- status handling --------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "kwargs", "expected"),
    [
        (200, {}, "rules"),
        (204, {}, "rules"),
        (404, {}, "no_rules"),
        (410, {}, "no_rules"),
        (401, {}, "excluded"),
        (403, {}, "excluded"),
        (429, {}, "excluded"),
        (500, {}, "disallow_all"),
        (503, {}, "disallow_all"),
        (None, {}, "disallow_all"),
        (None, {"network_error": True}, "disallow_all"),
        (200, {"redirects": MAX_REDIRECTS}, "rules"),
        (200, {"redirects": MAX_REDIRECTS + 1}, "excluded"),
        (None, {"timed_out": True}, "excluded"),
        (503, {"timed_out": True}, "excluded"),
        (301, {}, "excluded"),
        (100, {}, "excluded"),
    ],
)
def test_robots_outcome_table(status: int | None, kwargs: dict[str, Any], expected: str) -> None:
    assert robots_outcome(status, **kwargs) == expected


@pytest.mark.parametrize(
    ("status", "kwargs"),
    [
        (True, {}),
        ("200", {}),
        (99, {}),
        (600, {}),
        (200, {"redirects": -1}),
        (200, {"redirects": 1.0}),
        (200, {"timed_out": 1}),
        (200, {"network_error": None}),
    ],
)
def test_robots_outcome_refuses_bad_types(status: Any, kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        robots_outcome(status, **kwargs)


# --- clearing a host ----------------------------------------------------------------


def test_robots_200_allowing_the_path_clears_the_host(tmp_path: Path) -> None:
    check = _check(tmp_path, _clean_lines())
    assert check.signals.robots_outcome == "rules"
    assert host_cleared(check, NOW) is True
    assert opted_out("/a.html", _capture(), check, _agents(tmp_path)) == (False, "")


def test_robots_404_means_no_robots_rules_and_clears(tmp_path: Path) -> None:
    lines = [_line("robots", status=404), _line("tdmrep", status=404)]
    check = _check(tmp_path, lines)
    assert check.signals.robots_outcome == "no_rules"
    assert host_cleared(check, NOW) is True
    assert opted_out("/a.html", _capture(), check, _agents(tmp_path)) == (False, "")


@pytest.mark.parametrize(
    ("robots", "outcome"),
    [
        (_line("robots", status=403), "excluded"),
        (_line("robots", status=503), "disallow_all"),
        (_line("robots", status=None, error="timeout"), "excluded"),
        (_line("robots", status=None, error="too_many_redirects", redirects=5), "excluded"),
        (_line("robots", status=200, body=CLEAN_ROBOTS, redirects=6), "excluded"),
        (_line("robots", status=None, error="network"), "disallow_all"),
    ],
)
def test_refusing_robots_answers_opt_out_and_do_not_clear(
    tmp_path: Path, robots: dict[str, Any], outcome: str
) -> None:
    check = _check(tmp_path, [robots, _line("tdmrep", status=404)])
    assert check.signals.robots_outcome == outcome
    assert host_cleared(check, NOW) is False
    assert opted_out("/a.html", _capture(), check, _agents(tmp_path)) == (True, "robots")


def test_host_gone_with_no_robots_txt_held_is_excluded(tmp_path: Path) -> None:
    lines = [
        _line("robots", status=None, error="network"),
        _line("tdmrep", status=None, error="network"),
        _line("page", status=None, error="network"),
    ]
    check = _check(tmp_path, lines)
    sig_capture = _capture()
    assert sig_capture.robots_outcome == "not_held"
    assert host_cleared(check, NOW) is False
    assert opted_out("/a.html", sig_capture, check, _agents(tmp_path)) == (True, "robots")


def test_a_disallow_only_for_an_unlisted_token_opts_out_by_pattern(tmp_path: Path) -> None:
    robots = "User-agent: *\nAllow: /\n\nUser-agent: NewAIBot\nDisallow: /\n"
    check = _check(tmp_path, [_line("robots", body=robots), _line("tdmrep", status=404)])
    assert opted_out("/a.html", _capture(), check, _agents(tmp_path)) == (True, "robots")


def test_a_disallow_only_for_a_listed_search_crawler_does_not_opt_out(tmp_path: Path) -> None:
    robots = "User-agent: *\nAllow: /\n\nUser-agent: Googlebot\nDisallow: /\n"
    check = _check(tmp_path, [_line("robots", body=robots), _line("tdmrep", status=404)])
    assert opted_out("/a.html", _capture(), check, _agents(tmp_path)) == (False, "")
    # The same file without the search listing opts out by pattern ("bot").
    no_listing = AiAgents(updated_on="2026-02-01", entries=())
    assert opted_out("/a.html", _capture(), check, no_listing) == (True, "robots")


def test_a_disallow_for_a_listed_ai_agent_opts_out_even_without_the_pattern(
    tmp_path: Path,
) -> None:
    robots = "User-agent: *\nAllow: /\n\nUser-agent: ExampleHarvester\nDisallow: /\n"
    assert not AGENT_PATTERN.search("exampleharvester")
    check = _check(tmp_path, [_line("robots", body=robots), _line("tdmrep", status=404)])
    agents = _agents(tmp_path)
    assert opted_out("/a.html", _capture(), check, agents) == (True, "robots")
    no_listing = AiAgents(updated_on="2026-02-01", entries=())
    assert opted_out("/a.html", _capture(), check, no_listing) == (False, "")


def test_a_disallow_for_the_star_group_on_the_path_only_opts_out_that_path(
    tmp_path: Path,
) -> None:
    robots = "User-agent: *\nDisallow: /private/\n"
    check = _check(tmp_path, [_line("robots", body=robots), _line("tdmrep", status=404)])
    agents = _agents(tmp_path)
    assert opted_out("/private/a.html", _capture(), check, agents) == (True, "robots")
    assert opted_out("/public/a.html", _capture(), check, agents) == (False, "")


def test_a_recheck_older_than_24_hours_is_not_cleared(tmp_path: Path) -> None:
    old = _iso(NOW_AT - timedelta(hours=24, seconds=1))
    check = _check(tmp_path, _clean_lines(time=old))
    assert host_cleared(check, NOW) is False
    edge = _iso(NOW_AT - timedelta(hours=24))
    assert host_cleared(_check(tmp_path, _clean_lines(time=edge)), NOW) is True
    assert host_cleared(_check(tmp_path, _clean_lines(time=old)), NOW, max_age_hours=48) is True


def test_a_recheck_from_the_future_is_not_trusted(tmp_path: Path) -> None:
    future = _iso(NOW_AT + timedelta(minutes=5))
    assert host_cleared(_check(tmp_path, _clean_lines(time=future)), NOW) is False
    soon = _iso(NOW_AT + timedelta(seconds=30))
    assert host_cleared(_check(tmp_path, _clean_lines(time=soon)), NOW) is True


def test_host_cleared_needs_a_check_and_refuses_bad_values(tmp_path: Path) -> None:
    assert host_cleared(None, NOW) is False
    check = _check(tmp_path, _clean_lines())
    for bad_now in ("2026-03-01", "yesterday", None):
        with pytest.raises(ValueError):
            host_cleared(check, bad_now)  # type: ignore[arg-type]
    for bad_age in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            host_cleared(check, NOW, max_age_hours=bad_age)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        host_cleared("check", NOW)  # type: ignore[arg-type]


# --- the added cases of contract 14.2 -------------------------------------------


def test_robots_not_held_at_capture_and_a_clean_recheck_is_not_opted_out(tmp_path: Path) -> None:
    sig_capture = _capture()
    assert (sig_capture.robots_outcome, sig_capture.tdmrep_outcome) == ("not_held", "not_held")
    check = _check(tmp_path, _clean_lines())
    assert opted_out("/a.html", sig_capture, check, _agents(tmp_path)) == (False, "")
    assert host_cleared(check, NOW) is True


def test_robots_not_held_at_capture_and_no_recheck_opts_out(tmp_path: Path) -> None:
    assert opted_out("/a.html", _capture(), None, _agents(tmp_path)) == (True, "no_recheck")


def test_a_capture_time_disallow_is_not_cleared_by_a_later_allow(tmp_path: Path) -> None:
    sig_capture = _capture(robots_status=200, robots_text="User-agent: *\nDisallow: /\n")
    check = _check(tmp_path, _clean_lines())
    assert opted_out("/a.html", sig_capture, check, _agents(tmp_path)) == (True, "robots")


def test_a_recheck_without_a_robots_line_opts_out(tmp_path: Path) -> None:
    check = _check(tmp_path, [_line("tdmrep", status=404), _line("page")])
    assert check.signals.robots_outcome == "disallow_all"
    assert opted_out("/a.html", _capture(), check, _agents(tmp_path)) == (True, "robots")
    assert host_cleared(check, NOW) is False


def test_a_tdmrep_json_that_is_not_json_now_opts_out(tmp_path: Path) -> None:
    lines = [_line("robots", body=CLEAN_ROBOTS), _line("tdmrep", body="<html>not json</html>")]
    check = _check(tmp_path, lines)
    assert check.signals.tdmrep_outcome == "excluded"
    assert opted_out("/a.html", _capture(), check, _agents(tmp_path)) == (True, "tdmrep")


def test_a_recheck_without_a_tdmrep_line_opts_out(tmp_path: Path) -> None:
    check = _check(tmp_path, [_line("robots", body=CLEAN_ROBOTS)])
    assert check.signals.tdmrep_outcome == "excluded"
    assert opted_out("/a.html", _capture(), check, _agents(tmp_path)) == (True, "tdmrep")


# --- the other opt-out signals ---------------------------------------------------


@pytest.mark.parametrize(
    ("capture_kwargs", "reason"),
    [
        (
            {"robots_status": 200, "robots_text": "User-agent: *\nContent-Signal: ai-train=no\n"},
            "content_signals",
        ),
        (
            {
                "robots_status": 200,
                "robots_text": "User-agent: *\nContent-Signal: ai-train=maybe\n",
            },
            "content_signals",
        ),
        ({"page_headers": {"Content-Signal": "search=yes, ai-train=no"}}, "content_signals"),
        ({"page_headers": [("TDM-Reservation", "1")]}, "tdmrep"),
        ({"page_html": '<meta name="tdm-reservation" content="1">'}, "tdmrep"),
        (
            {"tdmrep_status": 200, "tdmrep_text": '[{"location": "/*", "tdm-reservation": 1}]'},
            "tdmrep",
        ),
        ({"tdmrep_status": 500, "tdmrep_text": None}, "tdmrep"),
        ({"page_headers": {"Content-Usage": "train-ai=n"}}, "aipref"),
        (
            {"robots_status": 200, "robots_text": "User-agent: *\nContent-Usage: train-ai=n\n"},
            "aipref",
        ),
        (
            {"robots_status": 200, "robots_text": "User-agent: *\nContent-Usage: /x train-ai=n\n"},
            "aipref",
        ),
        ({"page_html": '<meta name="ROBOTS" content="NOINDEX, follow">'}, "noindex"),
        ({"page_headers": {"X-Robots-Tag": "googlebot: noindex"}}, "noindex"),
        ({"page_headers": {"X-Robots-Tag": "none"}}, "noindex"),
    ],
)
def test_capture_time_signals_opt_out(
    tmp_path: Path, capture_kwargs: dict[str, Any], reason: str
) -> None:
    check = _check(tmp_path, _clean_lines())
    sig_capture = _capture(**capture_kwargs)
    assert opted_out("/a.html", sig_capture, check, _agents(tmp_path)) == (True, reason)


@pytest.mark.parametrize(
    "capture_kwargs",
    [
        {"robots_status": 200, "robots_text": "User-agent: *\nContent-Signal: ai-train=yes\n"},
        {"page_headers": {"X-Robots-Tag": "max-image-preview: none, nofollow"}},
        {"page_html": '<meta name="description" content="noindex">'},
        {"tdmrep_status": 200, "tdmrep_text": '[{"location": "/books/*", "tdm-reservation": 1}]'},
        {"tdmrep_status": 404, "tdmrep_text": None},
        {"page_headers": {"Content-Usage": "train-ai=y"}},
    ],
)
def test_signals_that_do_not_opt_out(tmp_path: Path, capture_kwargs: dict[str, Any]) -> None:
    check = _check(tmp_path, _clean_lines())
    sig_capture = _capture(**capture_kwargs)
    assert opted_out("/a.html", sig_capture, check, _agents(tmp_path)) == (False, "")


def test_the_check_order_is_now_before_capture_and_robots_first(tmp_path: Path) -> None:
    agents = _agents(tmp_path)
    now = _now(robots_text="User-agent: *\nContent-Signal: ai-train=no\n")
    sig_capture = _capture(robots_status=200, robots_text="User-agent: *\nDisallow: /\n")
    assert opted_out("/a.html", sig_capture, _host_check(now), agents) == (True, "content_signals")
    both = _now(
        robots_text="User-agent: *\nDisallow: /\nContent-Signal: ai-train=no\n",
        page_headers={"X-Robots-Tag": "noindex", "Content-Usage": "train-ai=n"},
    )
    assert opted_out("/a.html", _capture(), _host_check(both), agents) == (True, "robots")
    later = _now(page_headers={"X-Robots-Tag": "noindex", "Content-Usage": "train-ai=n"})
    assert opted_out("/a.html", _capture(), _host_check(later), agents) == (True, "aipref")


def test_opted_out_refuses_bad_arguments(tmp_path: Path) -> None:
    agents = _agents(tmp_path)
    check = _check(tmp_path, _clean_lines())
    with pytest.raises(ValueError):
        opted_out("/a.html", None, check, agents)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        opted_out("/a.html", _now(), check, agents)  # a "now" Signals is not capture-time
    with pytest.raises(ValueError):
        opted_out("a.html", _capture(), check, agents)
    with pytest.raises(ValueError):
        opted_out("/a.html", _capture(), "check", agents)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        opted_out("/a.html", _capture(), check, None)  # type: ignore[arg-type]


# --- parsing helpers ---------------------------------------------------------------


def test_content_signals_reads_every_line_and_no_wins_a_disagreement() -> None:
    text = (
        "User-agent: *\nContent-Signal: search=yes, ai-train=yes\n"
        "User-agent: otherbot\nContent-Signal: AI-Train=No; ai-input=yes\n"
    )
    assert content_signals(text) == {"search": "yes", "ai-train": "no", "ai-input": "yes"}
    assert content_signals("User-agent: *\nDisallow: /\n") == {}
    with pytest.raises(ValueError):
        content_signals(None)  # type: ignore[arg-type]


def test_page_signals_reads_headers_and_meta() -> None:
    found = page_signals(
        [
            ("Content-Signal", "ai-train=yes"),
            ("tdm-reservation", "0"),
            ("TDM-Policy", "https://www.example.com/tdm-policy.json"),
            ("Content-Usage", 'train-ai="y"'),
        ],
        "<html><head><meta name='robots' content='index, follow'></head><body></body></html>",
    )
    assert found == PageSignals(
        ai_train="yes",
        tdm_reservation=0,
        tdm_policy="https://www.example.com/tdm-policy.json",
        aipref_train_ai="y",
        noindex=False,
    )
    assert page_signals({}, None) == PageSignals(None, None, None, None, False)
    assert page_signals((), "") == PageSignals(None, None, None, None, False)


def test_page_signals_fail_closed_on_unreadable_or_conflicting_values() -> None:
    found = page_signals(
        [
            ("tdm-reservation", "maybe"),
            ("Content-Usage", "train-ai=y"),
            ("Content-Usage", "train-ai=n"),
            ("Content-Signal", "ai-train=yes"),
            ("Content-Signal", "ai-train=yes-please"),
        ],
        b"<html><head><meta name='tdm-reservation' content='0'></head></html>",
    )
    assert (found.tdm_reservation, found.aipref_train_ai, found.ai_train) == (1, "n", "no")


@pytest.mark.parametrize("bad", ["text", 5, [("only-name",)], [("name", 5)], {"a": None}])
def test_page_signals_refuses_bad_headers(bad: Any) -> None:
    with pytest.raises(ValueError):
        page_signals(bad, None)


def test_page_signals_refuses_bad_html() -> None:
    with pytest.raises(ValueError):
        page_signals({}, 5)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("text", "status", "expected"),
    [
        (
            '[{"location": "/*", "tdm-reservation": 1, "tdm-policy": "https://www.example.com/p"}]',
            200,
            ((("/*", 1, "https://www.example.com/p"),), "rules"),
        ),
        (
            '[{"location": "/open/*", "tdm-reservation": "0"}]',
            200,
            ((("/open/*", 0, None),), "rules"),
        ),
        ("[]", 200, ((), "rules")),
        (None, 404, ((), "no_rules")),
        ("ignored", 404, ((), "no_rules")),
        (None, 410, ((), "excluded")),
        ("[]", 500, ((), "excluded")),
        (None, None, ((), "excluded")),
        (None, 200, ((), "excluded")),
        ("{not json", 200, ((), "excluded")),
        ('{"location": "/*"}', 200, ((), "excluded")),
        ('[{"location": "/*", "tdm-reservation": 2}]', 200, ((), "excluded")),
        ('[{"location": "", "tdm-reservation": 1}]', 200, ((), "excluded")),
        ('[{"location": "/*", "tdm-reservation": true}]', 200, ((), "excluded")),
    ],
)
def test_parse_tdmrep_table(text: str | None, status: int | None, expected: Any) -> None:
    assert parse_tdmrep(text, status) == expected


def test_parse_tdmrep_refuses_bad_types() -> None:
    with pytest.raises(ValueError):
        parse_tdmrep(b"[]", 200)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        parse_tdmrep("[]", "200")  # type: ignore[arg-type]


def test_a_tdmrep_rule_applies_by_location(tmp_path: Path) -> None:
    rules = '[{"location": "https://www.example.com/books/*", "tdm-reservation": 1}]'
    sig_capture = _capture(tdmrep_status=200, tdmrep_text=rules)
    check = _check(tmp_path, _clean_lines())
    agents = _agents(tmp_path)
    assert opted_out("/books/one.html", sig_capture, check, agents) == (True, "tdmrep")
    assert opted_out("/music/one.html", sig_capture, check, agents) == (False, "")


# --- build_signals and at_capture ---------------------------------------------------


def test_not_held_is_only_given_at_capture_with_nothing_held() -> None:
    held = _capture()
    assert (held.robots_outcome, held.tdmrep_outcome, held.when) == (
        "not_held",
        "not_held",
        "capture",
    )
    assert held.page == PageSignals(None, None, None, None, False)
    assert _capture(robots_network_error=True).robots_outcome == "disallow_all"
    assert _capture(robots_timed_out=True).robots_outcome == "excluded"
    assert _capture(robots_redirects=2).robots_outcome == "disallow_all"
    now = _now(robots_status=None, robots_text=None, tdmrep_status=None)
    assert (now.robots_outcome, now.tdmrep_outcome) == ("disallow_all", "excluded")


def test_a_2xx_robots_answer_without_its_text_is_excluded() -> None:
    assert _capture(robots_status=200).robots_outcome == "excluded"
    assert _now(robots_text=None).robots_outcome == "excluded"


def test_build_signals_parses_rules_only_from_a_successful_download() -> None:
    sig = _capture(
        robots_status=503, robots_text="User-agent: *\nDisallow: /\nContent-Signal: ai-train=no\n"
    )
    assert sig.robots_outcome == "disallow_all"
    assert (sig.groups, sig.content_signals) == ((), {})
    ok = _capture(
        robots_status=200, robots_text="User-agent: *\nDisallow: /x\nContent-Signal: ai-train=no\n"
    )
    assert ok.groups == (RobotsGroup(agents=("*",), rules=(("disallow", "/x"),)),)
    assert ok.content_signals == {"ai-train": "no"}


@pytest.mark.parametrize(
    "changes",
    [
        {"when": "later"},
        {"ts": "2008"},
        {"ts": "20081399000000"},
        {"robots_status": "200"},
        {"robots_text": b"bytes"},
        {"tdmrep_text": 5},
        {"robots_redirects": -1},
        {"robots_redirects": False},
        {"robots_timed_out": "no"},
    ],
)
def test_build_signals_refuses_bad_values(changes: dict[str, Any]) -> None:
    values: dict[str, Any] = {
        "when": "capture",
        "ts": CAPTURE_TS,
        "robots_status": None,
        "robots_text": None,
        "tdmrep_status": None,
        "tdmrep_text": None,
    }
    values.update(changes)
    with pytest.raises(ValueError):
        build_signals(**values)


def test_at_capture_refuses_a_when_argument() -> None:
    with pytest.raises(ValueError):
        at_capture(when="now", ts=CAPTURE_TS)


def test_signals_refuses_not_held_now() -> None:
    with pytest.raises(ValueError):
        Signals(
            when="now",
            ts=CAPTURE_TS,
            robots_outcome="not_held",
            groups=(),
            content_signals={},
            tdmrep=(),
            tdmrep_outcome="excluded",
            page=PageSignals(None, None, None, None, False),
        )


# --- the AI agents list -------------------------------------------------------------


def test_load_ai_agents_reads_entries(tmp_path: Path) -> None:
    agents = _agents(tmp_path)
    assert agents.updated_on == "2026-02-01"
    assert agents.entries[0] == AgentEntry(
        name="GPTBot",
        purpose="ai",
        source_url="https://docs.example.com/crawlers/gptbot",
        read_on="2026-02-01",
    )


def test_an_ai_agents_file_older_than_the_limit_is_refused(tmp_path: Path) -> None:
    old = (NOW_AT - timedelta(days=181)).date().isoformat()
    with pytest.raises(ValueError, match="days old"):
        _agents(tmp_path, updated_on=old)
    limit = (NOW_AT - timedelta(days=180)).date().isoformat()
    assert _agents(tmp_path, updated_on=limit).updated_on == limit
    path = tmp_path / "ai_agents.json"
    with pytest.raises(ValueError):
        load_ai_agents(path, today=TODAY, max_age_days=10)


@pytest.mark.parametrize(
    "entry",
    [
        {"name": "NoSourceBot", "purpose": "ai", "read_on": "2026-02-01"},
        {"name": "NoDateBot", "purpose": "ai", "source_url": "https://docs.example.com/x"},
        {
            "name": "BadDateBot",
            "purpose": "ai",
            "source_url": "https://docs.example.com/x",
            "read_on": "Feb 2026",
        },
        {
            "name": "BadUrlBot",
            "purpose": "ai",
            "source_url": "docs.example.com/x",
            "read_on": "2026-02-01",
        },
        {
            "name": "BadPurposeBot",
            "purpose": "both",
            "source_url": "https://docs.example.com/x",
            "read_on": "2026-02-01",
        },
        {
            "name": "*",
            "purpose": "ai",
            "source_url": "https://docs.example.com/x",
            "read_on": "2026-02-01",
        },
        {
            "name": "ExtraBot",
            "purpose": "ai",
            "source_url": "https://docs.example.com/x",
            "read_on": "2026-02-01",
            "note": "x",
        },
        {
            "name": "googlebot",
            "purpose": "ai",
            "source_url": "https://docs.example.com/x",
            "read_on": "2026-02-01",
        },
    ],
)
def test_bad_ai_agents_entries_are_refused(tmp_path: Path, entry: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        _agents(tmp_path, [entry])


def test_ai_agents_file_level_problems_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        _agents(tmp_path, schema="x")
    with pytest.raises(ValueError):
        _agents(tmp_path, updated_on=(NOW_AT + timedelta(days=1)).date().isoformat())
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        load_ai_agents(path, today=TODAY)
    with pytest.raises(ValueError, match="remote inputs are refused"):
        load_ai_agents("https://www.example.com/ai_agents.json", today=TODAY)
    with pytest.raises(ValueError):
        load_ai_agents(tmp_path / "ai_agents.json", today="2026-13-01")


# --- the recheck file ----------------------------------------------------------------


def test_load_recheck_uses_the_newest_line_per_host_and_kind(tmp_path: Path) -> None:
    older = _iso(NOW_AT - timedelta(hours=2))
    lines = [
        _line("robots", body="User-agent: *\nDisallow: /\n", time=older),
        _line("robots", body=CLEAN_ROBOTS, time=NOW),
        _line("tdmrep", status=404, time=older),
        _line("robots", host="www.example.org", status=503, time=older),
    ]
    checks = load_recheck(_write_recheck(tmp_path, lines))
    assert sorted(checks) == [HOST, "www.example.org"]
    assert checks[HOST].signals.robots_outcome == "rules"
    assert checks[HOST].checked_at == NOW
    assert checks[HOST].signals.ts == NOW_AT.strftime("%Y%m%d%H%M%S")
    assert checks["www.example.org"].signals.robots_outcome == "disallow_all"
    assert checks["www.example.org"].checked_at == older


def test_on_a_time_tie_the_later_line_wins(tmp_path: Path) -> None:
    lines = [
        _line("robots", body=CLEAN_ROBOTS),
        _line("robots", status=403),
        _line("tdmrep", status=404),
    ]
    assert load_recheck(_write_recheck(tmp_path, lines))[HOST].signals.robots_outcome == "excluded"


@pytest.mark.parametrize(
    "bad",
    [
        "{not json",
        "[1, 2]",
        {**_line("robots", body=CLEAN_ROBOTS), "parsed": {}},
        {key: value for key, value in _line("robots").items() if key != "error"},
        {**_line("robots"), "kind": "sitemap"},
        {**_line("robots"), "time": "2026-03-01"},
        {**_line("robots"), "status": "200"},
        {**_line("robots"), "redirects": -1},
        {**_line("robots"), "error": "dns"},
        {**_line("robots"), "body_sha256": "abc"},
        {**_line("robots"), "url": "https://www.example.org/robots.txt"},
        {**_line("robots"), "url": "ftp://www.example.com/robots.txt"},
        {**_line("robots"), "host": "Not A Host"},
        {**_line("robots"), "body": 5},
    ],
)
def test_load_recheck_refuses_a_malformed_line_by_number(tmp_path: Path, bad: Any) -> None:
    path = _write_recheck(tmp_path, [_line("tdmrep", status=404), "", bad])
    with pytest.raises(ValueError, match="line 3"):
        load_recheck(path)


def test_load_recheck_refuses_a_remote_path() -> None:
    with pytest.raises(ValueError, match="remote inputs are refused"):
        load_recheck("https://www.example.com/recheck.jsonl")


def test_host_check_refuses_bad_values() -> None:
    with pytest.raises(ValueError):
        HostCheck(host=HOST, checked_at=NOW, signals=_capture())
    with pytest.raises(ValueError):
        HostCheck(host=HOST, checked_at="2026-03-01", signals=_now())
    with pytest.raises(ValueError):
        HostCheck(host="https://www.example.com/", checked_at=NOW, signals=_now())


# --- opt-in ---------------------------------------------------------------------------


def _optin_file(tmp_path: Path, entries: list[dict[str, Any]], version: Any = 1) -> Path:
    import yaml

    path = tmp_path / "optin.yaml"
    path.write_text(
        yaml.safe_dump({"schema_version": version, "entries": entries}), encoding="utf-8"
    )
    return path


def _entry(**changes: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "host": HOST,
        "path_prefix": "/blog",
        "scope": "all posts, training use, redistribution not granted",
        "date": "2026-01-15",
        "evidence_sha256": EVIDENCE,
    }
    entry.update(changes)
    return {key: value for key, value in entry.items() if value is not None}


def test_load_optin_reads_entries(tmp_path: Path) -> None:
    entries = load_optin(_optin_file(tmp_path, [_entry()]))
    assert entries == (
        OptInEntry(
            host=HOST,
            path_prefix="/blog",
            scope="all posts, training use, redistribution not granted",
            date="2026-01-15",
            evidence_sha256=EVIDENCE,
        ),
    )


def test_an_optin_entry_without_an_evidence_hash_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="evidence_sha256"):
        load_optin(_optin_file(tmp_path, [_entry(evidence_sha256=None)]))
    with pytest.raises(ValueError, match="evidence_sha256"):
        load_optin(_optin_file(tmp_path, [_entry(evidence_sha256="not-a-hash")]))


@pytest.mark.parametrize("key", ["name", "contact_name", "email", "owner", "signed_by", "author"])
def test_an_optin_entry_with_a_key_that_could_hold_a_name_is_rejected(
    tmp_path: Path, key: str
) -> None:
    with pytest.raises(ValueError, match="name"):
        load_optin(_optin_file(tmp_path, [{**_entry(), key: "someone"}]))


def test_load_optin_refuses_other_problems(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown key"):
        load_optin(_optin_file(tmp_path, [{**_entry(), "note": "x"}]))
    with pytest.raises(ValueError):
        load_optin(_optin_file(tmp_path, [_entry()], version=2))
    with pytest.raises(ValueError):
        load_optin(_optin_file(tmp_path, [_entry(date="2026-02-30")]))
    with pytest.raises(ValueError):
        load_optin(_optin_file(tmp_path, [_entry(path_prefix="blog")]))
    with pytest.raises(ValueError):
        load_optin(_optin_file(tmp_path, ["host only"]))  # type: ignore[list-item]
    with pytest.raises(ValueError, match="remote inputs are refused"):
        load_optin("https://www.example.com/optin.yaml")
    bad = tmp_path / "bad.yaml"
    bad.write_text("entries: [", encoding="utf-8")
    with pytest.raises(ValueError):
        load_optin(bad)


def test_a_written_opt_in_covers_its_path_prefix_at_a_slash_boundary(tmp_path: Path) -> None:
    registry = load_optin(_optin_file(tmp_path, [_entry()]))
    found = opted_in(HOST, "/blog/2008/post.html", _capture(), None, registry)
    assert found == OptIn(host=HOST, source="written", entry=registry[0])
    assert opted_in(HOST, "/blog", _capture(), None, registry) is not None
    assert opted_in(HOST, "/blogger/post.html", _capture(), None, registry) is None
    assert opted_in("www.example.org", "/blog/post.html", _capture(), None, registry) is None
    # A written opt-in counts for a personal voice too; the gate needs it for one.
    assert opted_in(HOST, "/blog/x", _capture(), None, registry, voice_kind="personal") is not None


MACHINE_ROBOTS = "User-agent: *\nAllow: /\nContent-Signal: ai-train=yes\n"


def test_a_machine_opt_in_needs_the_signal_both_at_capture_and_now(tmp_path: Path) -> None:
    sig_capture = _capture(robots_status=200, robots_text=MACHINE_ROBOTS)
    lines = [_line("robots", body=MACHINE_ROBOTS), _line("tdmrep", status=404)]
    check = _check(tmp_path, lines)
    assert opted_in(HOST, "/a.html", sig_capture, check, ()) == OptIn(
        host=HOST, source="machine", entry=None
    )
    clean_check = _check(tmp_path, _clean_lines())
    assert opted_in(HOST, "/a.html", sig_capture, clean_check, ()) is None  # capture only
    assert opted_in(HOST, "/a.html", _capture(), check, ()) is None  # now only
    assert opted_in(HOST, "/a.html", sig_capture, None, ()) is None  # no recheck


def test_a_machine_opt_in_needs_the_same_kind_at_both_times() -> None:
    sig_capture = _capture(page_headers={"Content-Usage": "train-ai=y"})
    now = _host_check(_now(robots_text=MACHINE_ROBOTS))
    assert opted_in(HOST, "/a.html", sig_capture, now, ()) is None
    tdm = '[{"location": "/*", "tdm-reservation": 0, "tdm-policy": "https://www.example.com/p"}]'
    tdm_capture = _capture(tdmrep_status=200, tdmrep_text=tdm)
    tdm_now = _host_check(_now(tdmrep_status=200, tdmrep_text=tdm))
    assert opted_in(HOST, "/a.html", tdm_capture, tdm_now, ()) is not None
    no_policy = '[{"location": "/*", "tdm-reservation": 0}]'
    bare_now = _host_check(_now(tdmrep_status=200, tdmrep_text=no_policy))
    bare_capture = _capture(tdmrep_status=200, tdmrep_text=no_policy)
    assert opted_in(HOST, "/a.html", bare_capture, bare_now, ()) is None


def test_a_machine_opt_in_is_refused_for_platform_hosts_and_personal_voices(
    tmp_path: Path,
) -> None:
    sig_capture = _capture(robots_status=200, robots_text=MACHINE_ROBOTS)
    check = _check(tmp_path, [_line("robots", body=MACHINE_ROBOTS), _line("tdmrep", status=404)])
    assert opted_in(HOST, "/a.html", sig_capture, check, ()) is not None
    platforms = frozenset({"example.com"})
    assert opted_in(HOST, "/a.html", sig_capture, check, (), platform_hosts=platforms) is None
    assert opted_in(HOST, "/a.html", sig_capture, check, (), voice_kind="personal") is None
    assert opted_in(HOST, "/a.html", sig_capture, check, (), voice_kind="organisation") is not None


def test_opted_in_refuses_bad_arguments() -> None:
    with pytest.raises(ValueError):
        opted_in(HOST, "/a", _capture(), None, (), voice_kind="blogger")
    with pytest.raises(ValueError):
        opted_in(HOST, "/a", _capture(), None, ["entry"])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        opted_in(HOST, "/a", _now(), None, ())
    with pytest.raises(ValueError):
        opted_in("", "/a", _capture(), None, ())
    with pytest.raises(ValueError):
        opted_in(HOST, "/a", _capture(), None, (), platform_hosts=["example.com"])  # type: ignore[arg-type]


def test_opt_in_values_refuse_bad_combinations() -> None:
    entry = OptInEntry(
        host=HOST, path_prefix="/", scope="site", date="2026-01-01", evidence_sha256=EVIDENCE
    )
    with pytest.raises(ValueError):
        OptIn(host=HOST, source="written", entry=None)
    with pytest.raises(ValueError):
        OptIn(host=HOST, source="machine", entry=entry)
    with pytest.raises(ValueError):
        OptIn(host=HOST, source="letter", entry=entry)


# --- no network ------------------------------------------------------------------------


class _NoSocket:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise OSError("sockets are refused in this test")


def test_no_socket_is_opened(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    agents = _agents(tmp_path)
    path = _write_recheck(tmp_path, _clean_lines())
    monkeypatch.setattr(socket, "socket", _NoSocket)
    with pytest.raises(OSError):
        socket.socket()
    check = load_recheck(path)[HOST]
    sig_capture = _capture(
        robots_status=200,
        robots_text="User-agent: *\nAllow: /\n",
        page_headers={"X-Robots-Tag": "all"},
        page_html="<html><head><meta name='robots' content='index'></head></html>",
    )
    assert opted_out("/a.html", sig_capture, check, agents) == (False, "")
    assert host_cleared(check, NOW) is True
    assert opted_in(HOST, "/a.html", sig_capture, check, ()) is None
