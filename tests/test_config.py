from __future__ import annotations

import dataclasses
import os
import re
from pathlib import Path

import pytest

from pastsearch import __version__
from pastsearch.config import (
    CONTACT_PLACEHOLDER,
    DAILY_LANE_NAMES,
    DEFAULT_DAILY_LANE_REQUESTS,
    DEFAULT_DENY_HOSTS,
    DEFAULT_PLANS,
    DEFAULT_SHALLOW_PATTERNS,
    LEDGER_KEY_ENV,
    MAX_AGENT_MODEL_CHARS,
    MAX_DAILY_LANE_REQUESTS,
    MAX_DAILY_WAYBACK_REQUESTS,
    MAX_LANE_PER_SECOND,
    MAX_QUOTE_FRACTION,
    MAX_QUOTE_WORDS,
    MAX_QUOTES_PER_RESULT,
    MAX_QUOTES_PER_VOICE,
    MAX_RECHECK_DAYS,
    MAX_SIMHASH_DISTANCE,
    MODES,
    PACKAGED_SOURCES_PATH,
    TOKEN_ENV,
    Config,
    load_config,
)


def write_yaml(tmp_path: Path, text: str, name: str = "pastsearch.yaml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------- defaults


def test_defaults_match_the_contract() -> None:
    c = Config()
    assert c.archive_root == Path("/archive/offline")
    assert c.models_root == Path("/archive/models")
    assert c.contact == CONTACT_PLACEHOLDER == "contact-not-set@example.invalid"
    assert c.cdx_per_minute == 24.0
    assert c.tool_fetch_per_second == 2.0
    assert c.worker_fetch_per_second == 1.0
    assert c.per_answer_cap == 6
    assert c.daily_cdx_rows == 20000
    assert c.daily_fetches == 50000
    assert c.cdx_cache_ttl_days == 7.0
    assert c.availability_cache_ttl_days == 30.0
    assert c.timeout_seconds == 15.0
    assert c.offline_after_failures == 3
    assert c.offline_probe_seconds == 30.0
    assert c.store_live is True
    assert c.check_dead_limit == 10
    assert c.max_body_bytes == 5_000_000
    assert c.deny_hosts == [
        "reddit.com",
        "fanfiction.net",
        "archiveofourown.org",
        "pinterest.*",
        "facebook.com",
        "twitter.com",
        "x.com",
    ]
    assert c.allow_hosts == []
    assert c.shallow_patterns == [
        r"^forums?\.",
        r"^boards?\.",
        r"/viewtopic\.php",
        r"/showthread\.php",
        r"/forums?/",
        r"/threads?/",
    ]
    assert c.depth_limit == 2
    assert c.per_host_daily_cap == 200
    assert c.useful_threshold == 0.35
    assert c.searxng_url is None
    assert c.pywb_url is None
    assert c.pywb_collection == "wayback"
    assert c.enable_arquivo is True
    assert c.enable_hn is True
    assert c.enable_commoncrawl is True


def test_default_derived_paths() -> None:
    c = Config()
    root = Path("/archive/offline")
    assert c.data_root == root / "pastsearch"
    assert c.warc_root == root / "warc"
    assert c.delicious_root == root / "corpus" / "delicious"
    assert c.wishlist_path == root / "pastsearch" / "wishlist.yaml"
    assert c.db_path == root / "pastsearch" / "pastsearch.db"


def test_derived_paths_follow_archive_root(tmp_path: Path) -> None:
    c = Config(archive_root=tmp_path / "a")
    assert c.data_root == tmp_path / "a" / "pastsearch"
    assert c.warc_root == tmp_path / "a" / "warc"
    assert c.delicious_root == tmp_path / "a" / "corpus" / "delicious"
    assert c.wishlist_path == tmp_path / "a" / "pastsearch" / "wishlist.yaml"
    assert c.db_path == tmp_path / "a" / "pastsearch" / "pastsearch.db"


def test_explicit_paths_win_and_wishlist_follows_data_root(tmp_path: Path) -> None:
    c = Config(archive_root=tmp_path / "a", data_root=tmp_path / "db", warc_root=tmp_path / "w")
    assert c.data_root == tmp_path / "db"
    assert c.warc_root == tmp_path / "w"
    assert c.wishlist_path == tmp_path / "db" / "wishlist.yaml"
    assert c.db_path == tmp_path / "db" / "pastsearch.db"
    assert c.delicious_root == tmp_path / "a" / "corpus" / "delicious"


def test_text_paths_become_paths(tmp_path: Path) -> None:
    c = Config(archive_root=str(tmp_path / "a"), models_root=str(tmp_path / "m"))
    assert isinstance(c.archive_root, Path)
    assert isinstance(c.models_root, Path)
    assert c.data_root == tmp_path / "a" / "pastsearch"


def test_replace_rederives_only_what_is_reset(tmp_path: Path) -> None:
    c = Config(archive_root=tmp_path / "a")
    kept = dataclasses.replace(c, archive_root=tmp_path / "b")
    assert kept.data_root == tmp_path / "a" / "pastsearch"  # copied as it was
    fresh = dataclasses.replace(
        c,
        archive_root=tmp_path / "b",
        data_root=None,
        warc_root=None,
        delicious_root=None,
        wishlist_path=None,
    )
    assert fresh.data_root == tmp_path / "b" / "pastsearch"
    assert fresh.wishlist_path == tmp_path / "b" / "pastsearch" / "wishlist.yaml"


def test_default_lists_are_not_shared_between_instances() -> None:
    a, b = Config(), Config()
    a.deny_hosts.append("example.com")
    a.allow_hosts.append("example.org")
    assert "example.com" not in b.deny_hosts
    assert b.allow_hosts == []
    assert list(DEFAULT_DENY_HOSTS) == Config().deny_hosts


def test_cfg_fixture_keeps_everything_under_tmp_path(cfg: Config, tmp_path: Path) -> None:
    for path in (
        cfg.archive_root,
        cfg.models_root,
        cfg.data_root,
        cfg.warc_root,
        cfg.delicious_root,
        cfg.wishlist_path,
        cfg.db_path,
        cfg.ledger_path,
        cfg.keys_db_path,
    ):
        assert path.is_relative_to(tmp_path)
    assert cfg.external_warc_roots == []


# ------------------------------------------------------------- user agent, contact


def test_user_agent_with_placeholder() -> None:
    c = Config()
    assert c.user_agent == f"pastsearch/{__version__} (+contact-not-set@example.invalid)"
    assert c.user_agent.startswith("pastsearch/0.1.0 (+")
    assert c.contact_is_placeholder


def test_user_agent_with_real_contact() -> None:
    c = Config(contact="  archive-contact@operator.test ")
    assert c.contact == "archive-contact@operator.test"
    assert c.user_agent == f"pastsearch/{__version__} (+archive-contact@operator.test)"
    assert not c.contact_is_placeholder
    url = Config(contact="https://operator.test/contact")
    assert url.user_agent.endswith("(+https://operator.test/contact)")
    assert not url.contact_is_placeholder


@pytest.mark.parametrize(
    "contact",
    [
        "",
        "   ",
        CONTACT_PLACEHOLDER,
        "someone@example.com",
        "someone@mail.example.org",
        "someone@host.invalid",
        "https://example.net/about",
        "ops@machine.localhost",
    ],
)
def test_contact_is_placeholder_for_reserved_names(contact: str) -> None:
    c = Config(contact=contact)
    assert c.contact_is_placeholder
    assert "(+" in c.user_agent and not c.user_agent.endswith("(+)")


# ------------------------------------------------------------------ is_shallow


@pytest.mark.parametrize(
    "url",
    [
        "http://forums.example.com/index.php",
        "http://forum.example.com/",
        "http://board.example.com/",
        "http://www.example.com/phpBB2/viewtopic.php?t=123",
        "http://example.com/showthread.php?t=9",
        "http://example.com/forum/general/1",
        "http://example.com/threads/42/",
        "example.com/forums/x",
    ],
)
def test_is_shallow_forum_pages(url: str) -> None:
    assert Config().is_shallow(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/2009/05/post.html",
        "http://forumfans.example.com/",  # "forum" must be the whole first label
        "http://example.com/forumrules.html",
        "http://blog.example.com/",
    ],
)
def test_is_shallow_other_pages(url: str) -> None:
    assert not Config().is_shallow(url)


def test_shallow_patterns_are_regexes() -> None:
    for pattern in DEFAULT_SHALLOW_PATTERNS:
        re.compile(pattern)


# ------------------------------------------------------------------- validation


@pytest.mark.parametrize(
    "kwargs",
    [
        {"cdx_per_minute": 0},
        {"tool_fetch_per_second": -1.0},
        {"timeout_seconds": 0.0},
        {"offline_after_failures": 0},
        {"per_answer_cap": -1},
        {"daily_fetches": -5},
        {"useful_threshold": 1.5},
        {"pywb_collection": " / "},
        {"shallow_patterns": ["(unclosed"]},
    ],
)
def test_invalid_values_are_rejected(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        Config(**kwargs)  # type: ignore[arg-type]


def test_service_urls_lose_trailing_slashes() -> None:
    c = Config(pywb_url="http://pywb:8080/", searxng_url="  http://searxng:8080/ ")
    assert c.pywb_url == "http://pywb:8080"
    assert c.searxng_url == "http://searxng:8080"
    assert Config(pywb_url="  ").pywb_url is None


# ------------------------------------------------------------------ load_config


def test_load_config_without_file_or_env_gives_defaults() -> None:
    assert load_config(env={}) == Config()


def test_load_config_empty_env_mapping_ignores_the_process_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PASTSEARCH_CDX_PER_MINUTE", "1")
    assert load_config(env={}).cdx_per_minute == 24.0


def test_load_config_reads_os_environ_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PASTSEARCH_CDX_PER_MINUTE", "12")
    monkeypatch.setenv("PASTSEARCH_ARCHIVE_ROOT", str(tmp_path / "a"))
    c = load_config()
    assert c.cdx_per_minute == 12.0
    assert c.archive_root == tmp_path / "a"


def test_load_config_from_yaml(tmp_path: Path) -> None:
    archive = (tmp_path / "arch").as_posix()
    path = write_yaml(
        tmp_path,
        f"""
archive_root: '{archive}'
contact: ops@operator.test
cdx_per_minute: 12
per_answer_cap: 4
enable_hn: false
deny_hosts:
  - reddit.com
  - "*.example.org"
allow_hosts: []
pywb_url: http://pywb:8080/
""",
    )
    c = load_config(path, env={})
    assert c.archive_root == tmp_path / "arch"
    assert c.data_root == tmp_path / "arch" / "pastsearch"  # derived from the YAML root
    assert c.warc_root == tmp_path / "arch" / "warc"
    assert c.contact == "ops@operator.test"
    assert c.cdx_per_minute == 12.0 and isinstance(c.cdx_per_minute, float)
    assert c.per_answer_cap == 4
    assert c.enable_hn is False
    assert c.deny_hosts == ["reddit.com", "*.example.org"]
    assert c.allow_hosts == []
    assert c.pywb_url == "http://pywb:8080"
    assert c.daily_fetches == 50000  # untouched keys keep their defaults


def test_load_config_accepts_a_text_path(tmp_path: Path) -> None:
    path = write_yaml(tmp_path, "depth_limit: 1\n")
    assert load_config(str(path), env={}).depth_limit == 1


def test_yaml_can_clear_a_list(tmp_path: Path) -> None:
    path = write_yaml(tmp_path, "deny_hosts: []\nshallow_patterns:\n")
    c = load_config(path, env={})
    assert c.deny_hosts == []
    assert c.shallow_patterns == []


def test_yaml_named_by_pastsearch_config(tmp_path: Path) -> None:
    path = write_yaml(tmp_path, "depth_limit: 1\n")
    c = load_config(env={"PASTSEARCH_CONFIG": str(path)})
    assert c.depth_limit == 1


def test_explicit_path_beats_pastsearch_config(tmp_path: Path) -> None:
    named = write_yaml(tmp_path, "depth_limit: 1\n", "named.yaml")
    explicit = write_yaml(tmp_path, "depth_limit: 5\n", "explicit.yaml")
    c = load_config(explicit, env={"PASTSEARCH_CONFIG": str(named)})
    assert c.depth_limit == 5


def test_empty_yaml_file_gives_defaults(tmp_path: Path) -> None:
    path = write_yaml(tmp_path, "# nothing set yet\n")
    assert load_config(path, env={}) == Config()


def test_unknown_yaml_key_raises(tmp_path: Path) -> None:
    path = write_yaml(tmp_path, "cdx_per_minute: 12\ncdx_per_minuet: 12\n")
    with pytest.raises(ValueError, match="cdx_per_minuet"):
        load_config(path, env={})


@pytest.mark.parametrize(
    "text",
    [
        "- just\n- a list\n",
        "plain text\n",
        "cdx_per_minute: [1, 2\n",  # broken YAML
        "cdx_per_minute: fast\n",
        "per_answer_cap: 2.5\n",
        "per_answer_cap: true\n",
        "store_live: maybe\n",
        "deny_hosts: {a: 1}\n",
        "deny_hosts: [reddit.com, [nested]]\n",
        "archive_root: 12.5\n",
        "archive_root:\n",
        "timeout_seconds: .inf\n",
        "cdx_per_minute: 0\n",  # well-typed but invalid
    ],
)
def test_bad_yaml_values_raise_value_error(tmp_path: Path, text: str) -> None:
    path = write_yaml(tmp_path, text)
    with pytest.raises(ValueError):
        load_config(path, env={})


def test_missing_yaml_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "nope.yaml", env={})
    with pytest.raises(FileNotFoundError):
        load_config(env={"PASTSEARCH_CONFIG": str(tmp_path / "nope.yaml")})


def test_yaml_numbers_are_coerced_to_field_types(tmp_path: Path) -> None:
    path = write_yaml(
        tmp_path, "daily_fetches: 1000.0\ntimeout_seconds: 5\npywb_collection: 2009\n"
    )
    c = load_config(path, env={})
    assert c.daily_fetches == 1000 and isinstance(c.daily_fetches, int)
    assert c.timeout_seconds == 5.0 and isinstance(c.timeout_seconds, float)
    assert c.pywb_collection == "2009"


# --------------------------------------------------------------- env overrides


def test_env_beats_yaml(tmp_path: Path) -> None:
    path = write_yaml(tmp_path, "cdx_per_minute: 12\ndepth_limit: 1\n")
    c = load_config(path, env={"PASTSEARCH_CDX_PER_MINUTE": "6"})
    assert c.cdx_per_minute == 6.0
    assert c.depth_limit == 1  # YAML still applies where env is silent


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1", True),
        ("true", True),
        ("TRUE", True),
        ("yes", True),
        ("On", True),
        ("0", False),
        ("false", False),
        ("No", False),
        ("off", False),
        (" false ", False),
    ],
)
def test_env_bool_coercion(text: str, expected: bool) -> None:
    c = load_config(env={"PASTSEARCH_STORE_LIVE": text, "PASTSEARCH_ENABLE_HN": text})
    assert c.store_live is expected
    assert c.enable_hn is expected


def test_env_number_coercion() -> None:
    c = load_config(
        env={
            "PASTSEARCH_PER_ANSWER_CAP": "3",
            "PASTSEARCH_DAILY_CDX_ROWS": "10_000",
            "PASTSEARCH_TIMEOUT_SECONDS": "7.5",
            "PASTSEARCH_CDX_PER_MINUTE": "20",
            "PASTSEARCH_USEFUL_THRESHOLD": "0.5",
        }
    )
    assert c.per_answer_cap == 3 and isinstance(c.per_answer_cap, int)
    assert c.daily_cdx_rows == 10000
    assert c.timeout_seconds == 7.5
    assert c.cdx_per_minute == 20.0 and isinstance(c.cdx_per_minute, float)
    assert c.useful_threshold == 0.5


def test_env_list_coercion() -> None:
    c = load_config(
        env={
            "PASTSEARCH_DENY_HOSTS": " reddit.com, pinterest.* ,,example.org ",
            "PASTSEARCH_ALLOW_HOSTS": "geocities.com",
        }
    )
    assert c.deny_hosts == ["reddit.com", "pinterest.*", "example.org"]
    assert c.allow_hosts == ["geocities.com"]


def test_env_path_coercion_and_derived_paths(tmp_path: Path) -> None:
    c = load_config(
        env={
            "PASTSEARCH_ARCHIVE_ROOT": str(tmp_path / "a"),
            "PASTSEARCH_WARC_ROOT": str(tmp_path / "w"),
            "PASTSEARCH_MODELS_ROOT": str(tmp_path / "m"),
        }
    )
    assert c.archive_root == tmp_path / "a"
    assert c.models_root == tmp_path / "m"
    assert c.warc_root == tmp_path / "w"
    assert c.data_root == tmp_path / "a" / "pastsearch"
    assert c.wishlist_path == tmp_path / "a" / "pastsearch" / "wishlist.yaml"


def test_env_path_expands_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    c = load_config(env={"PASTSEARCH_ARCHIVE_ROOT": "~/offline"})
    assert c.archive_root == tmp_path / "offline"


def test_env_text_and_optional_text() -> None:
    c = load_config(
        env={
            "PASTSEARCH_CONTACT": " ops@operator.test ",
            "PASTSEARCH_SEARXNG_URL": "http://searxng:8080",
            "PASTSEARCH_PYWB_COLLECTION": "era",
        }
    )
    assert c.contact == "ops@operator.test"
    assert c.user_agent == f"pastsearch/{__version__} (+ops@operator.test)"
    assert c.searxng_url == "http://searxng:8080"
    assert c.pywb_collection == "era"


def test_blank_env_values_count_as_unset(tmp_path: Path) -> None:
    path = write_yaml(tmp_path, "depth_limit: 1\n")
    c = load_config(
        path,
        env={
            "PASTSEARCH_DENY_HOSTS": "",  # must never wipe the deny list
            "PASTSEARCH_DEPTH_LIMIT": "  ",
            "PASTSEARCH_CONTACT": "",
            "PASTSEARCH_CDX_PER_MINUTE": "",
        },
    )
    assert c.deny_hosts == list(DEFAULT_DENY_HOSTS)
    assert c.depth_limit == 1
    assert c.contact == CONTACT_PLACEHOLDER
    assert c.cdx_per_minute == 24.0


def test_blank_pastsearch_config_means_no_file() -> None:
    assert load_config(env={"PASTSEARCH_CONFIG": "  "}) == Config()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PASTSEARCH_STORE_LIVE", "maybe"),
        ("PASTSEARCH_PER_ANSWER_CAP", "six"),
        ("PASTSEARCH_PER_ANSWER_CAP", "2.5"),
        ("PASTSEARCH_CDX_PER_MINUTE", "fast"),
        ("PASTSEARCH_CDX_PER_MINUTE", "nan"),
        ("PASTSEARCH_TIMEOUT_SECONDS", "inf"),
        ("PASTSEARCH_CDX_PER_MINUTE", "-3"),  # well-typed but invalid
    ],
)
def test_bad_env_values_raise_value_error(name: str, value: str) -> None:
    with pytest.raises(ValueError, match=name if "-" not in value else "cdx_per_minute"):
        load_config(env={name: value})


def test_unrelated_env_vars_are_ignored() -> None:
    c = load_config(env={"PASTSEARCH_NOT_A_FIELD": "1", "OTHER": "x", "HOME": "/nowhere"})
    assert c == Config()


# ------------------------------------------------ the Archive's limits are ceilings


@pytest.mark.parametrize(
    "env, field",
    [
        ({"PASTSEARCH_CDX_PER_MINUTE": "600"}, "cdx_per_minute"),
        ({"PASTSEARCH_CDX_PER_MINUTE": "240"}, "cdx_per_minute"),  # a typo for 24
        ({"PASTSEARCH_TOOL_FETCH_PER_SECOND": "50"}, "tool_fetch_per_second"),
        ({"PASTSEARCH_WORKER_FETCH_PER_SECOND": "1.5"}, "worker_fetch_per_second"),
        ({"PASTSEARCH_PER_ANSWER_CAP": "500"}, "per_answer_cap"),
        ({"PASTSEARCH_PER_ANSWER_CAP": "7"}, "per_answer_cap"),
    ],
)
def test_rates_above_the_archives_limits_are_refused(env: dict[str, str], field: str) -> None:
    with pytest.raises(ValueError, match=field):
        load_config(env=env)


def test_rates_at_or_below_the_archives_limits_are_accepted() -> None:
    at = load_config(
        env={
            "PASTSEARCH_CDX_PER_MINUTE": "24",
            "PASTSEARCH_TOOL_FETCH_PER_SECOND": "2",
            "PASTSEARCH_WORKER_FETCH_PER_SECOND": "1",
            "PASTSEARCH_PER_ANSWER_CAP": "6",
        }
    )
    assert (at.cdx_per_minute, at.tool_fetch_per_second, at.per_answer_cap) == (24.0, 2.0, 6)
    slower = Config(cdx_per_minute=6.0, tool_fetch_per_second=0.5, worker_fetch_per_second=0.25)
    assert slower.cdx_per_minute == 6.0


def test_the_worker_may_not_outpace_the_tools() -> None:
    with pytest.raises(ValueError, match="worker_fetch_per_second must not exceed"):
        Config(tool_fetch_per_second=0.5, worker_fetch_per_second=1.0)


# ===================================================== deployment, budgets, quotes
# The settings added for M1 onwards: mode, bind address, daily Wayback budget,
# retention, external WARC roots, ledger and keys paths, sources, plans, quote
# limits, re-check age, the pace of the other archives.

ALL_FIELDS = (
    "archive_root",
    "models_root",
    "data_root",
    "warc_root",
    "delicious_root",
    "wishlist_path",
    "contact",
    "cdx_per_minute",
    "tool_fetch_per_second",
    "worker_fetch_per_second",
    "per_answer_cap",
    "daily_cdx_rows",
    "daily_fetches",
    "cdx_cache_ttl_days",
    "availability_cache_ttl_days",
    "timeout_seconds",
    "offline_after_failures",
    "offline_probe_seconds",
    "store_live",
    "check_dead_limit",
    "max_body_bytes",
    "deny_hosts",
    "allow_hosts",
    "shallow_patterns",
    "depth_limit",
    "per_host_daily_cap",
    "useful_threshold",
    "searxng_url",
    "pywb_url",
    "pywb_collection",
    "enable_arquivo",
    "enable_hn",
    "enable_commoncrawl",
    "mode",
    "bind_host",
    "bind_port",
    "require_token",
    "daily_wayback_requests",
    "worker_enabled",
    "asks_retention_days",
    "external_warc_roots",
    "ledger_path",
    "keys_db_path",
    "sources_path",
    "plans",
    "quote_max_words",
    "quote_max_fraction",
    "quotes_per_result",
    "quotes_per_voice",
    "recheck_days",
    "arquivo_per_second",
    "hn_per_second",
    "commoncrawl_per_second",
    "enable_delicious",
    "daily_lane_requests",  # Build 2
    "agent_model",  # Build 2
    "profiles_dir",  # the side modules (Track B)
    "default_profile_id",
    "verify_supported_threshold",
    "verify_partial_threshold",
    "evidence_root",
    "ai_agents_max_age_days",
    "recheck_max_age_hours",
    "recheck_live_per_host",
    "simhash_max_distance",
)

EXPECTED_PLANS = {
    "anonymous": {"per_minute": 30, "per_day": 2000},
    "free": {"per_minute": 60, "per_day": 10000},
    "research": {"per_minute": 120, "per_day": 50000},
    "commercial": {"per_minute": 300, "per_day": 200000},
    "operator": {"per_minute": 0, "per_day": 0},
}

SECRET_TOKEN = "tok-3f9a1c7e-not-a-real-token"
SECRET_LEDGER_KEY = "hmac-8b2d6e4f-not-a-real-key"


def test_field_names_are_the_contract() -> None:
    assert tuple(f.name for f in dataclasses.fields(Config)) == ALL_FIELDS


def test_new_defaults_match_the_assignment() -> None:
    c = Config()
    assert c.mode == "shared"
    assert MODES == ("shared", "local")
    assert c.bind_host == "127.0.0.1"
    assert c.bind_port == 8000
    assert c.require_token is False
    assert c.daily_wayback_requests == 1000
    assert c.worker_enabled is False
    assert c.asks_retention_days == 30
    assert c.external_warc_roots == []
    assert c.sources_path is None
    assert c.plans == EXPECTED_PLANS
    assert c.quote_max_words == 25
    assert c.quote_max_fraction == 0.10
    assert c.quotes_per_result == 1
    assert c.quotes_per_voice == 3
    assert c.recheck_days == 30
    assert c.arquivo_per_second == 1.0
    assert c.hn_per_second == 1.0
    assert c.commoncrawl_per_second == 1.0
    assert c.enable_delicious is True
    assert MAX_DAILY_WAYBACK_REQUESTS == 50000
    assert MAX_LANE_PER_SECOND == 5.0


def test_new_derived_paths_follow_data_root(tmp_path: Path) -> None:
    default = Config()
    assert default.ledger_path == Path("/archive/offline") / "pastsearch" / "ledger.db"
    assert default.keys_db_path == Path("/archive/offline") / "pastsearch" / "keys.db"
    by_root = Config(archive_root=tmp_path / "a")
    assert by_root.ledger_path == tmp_path / "a" / "pastsearch" / "ledger.db"
    assert by_root.keys_db_path == tmp_path / "a" / "pastsearch" / "keys.db"
    by_data = Config(archive_root=tmp_path / "a", data_root=tmp_path / "db")
    assert by_data.ledger_path == tmp_path / "db" / "ledger.db"
    assert by_data.keys_db_path == tmp_path / "db" / "keys.db"


def test_explicit_ledger_and_keys_paths_win(tmp_path: Path) -> None:
    c = Config(
        archive_root=tmp_path / "a",
        ledger_path=str(tmp_path / "l.db"),
        keys_db_path=tmp_path / "k.db",
    )
    assert c.ledger_path == tmp_path / "l.db" and isinstance(c.ledger_path, Path)
    assert c.keys_db_path == tmp_path / "k.db"


def test_replace_rederives_ledger_and_keys_only_when_reset(tmp_path: Path) -> None:
    c = Config(archive_root=tmp_path / "a")
    kept = dataclasses.replace(c, data_root=tmp_path / "b")
    assert kept.ledger_path == tmp_path / "a" / "pastsearch" / "ledger.db"
    fresh = dataclasses.replace(c, data_root=tmp_path / "b", ledger_path=None, keys_db_path=None)
    assert fresh.ledger_path == tmp_path / "b" / "ledger.db"
    assert fresh.keys_db_path == tmp_path / "b" / "keys.db"


def test_sources_path_none_means_the_packaged_registry(tmp_path: Path) -> None:
    c = Config()
    assert c.sources_path is None
    assert c.sources_file == PACKAGED_SOURCES_PATH
    assert PACKAGED_SOURCES_PATH.parts[-3:] == ("pastsearch", "data", "sources.json")
    own = Config(sources_path=str(tmp_path / "s.json"))
    assert own.sources_path == tmp_path / "s.json" and isinstance(own.sources_path, Path)
    assert own.sources_file == tmp_path / "s.json"


def test_plans_are_copies_not_shared() -> None:
    a, b = Config(), Config()
    a.plans["free"]["per_minute"] = 1
    a.plans["extra"] = {"per_minute": 1, "per_day": 1}
    assert b.plans == EXPECTED_PLANS
    assert DEFAULT_PLANS["free"]["per_minute"] == 60
    with pytest.raises(TypeError):
        DEFAULT_PLANS["free"]["per_minute"] = 1  # type: ignore[index]
    given = {
        "anonymous": {"per_minute": 1, "per_day": 2},
        "operator": {"per_minute": 0, "per_day": 0},
    }
    c = Config(plans=given)
    given["anonymous"]["per_minute"] = 99
    assert c.plans["anonymous"]["per_minute"] == 1


def test_external_warc_roots_become_paths(tmp_path: Path) -> None:
    given = [str(tmp_path / "one"), tmp_path / "two"]
    c = Config(external_warc_roots=given)
    assert c.external_warc_roots == [tmp_path / "one", tmp_path / "two"]
    assert all(isinstance(p, Path) for p in c.external_warc_roots)
    given.append("three")
    assert len(c.external_warc_roots) == 2  # a copy, not the caller's list
    assert Config(external_warc_roots=(str(tmp_path),)).external_warc_roots == [tmp_path]
    assert Config().external_warc_roots is not Config().external_warc_roots


def test_mode_and_bind_host_are_trimmed() -> None:
    assert Config(mode=" LOCAL ").mode == "local"
    assert Config(mode="Shared").mode == "shared"
    assert Config(bind_host=" 0.0.0.0 ").bind_host == "0.0.0.0"


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "127.8.9.10",
        "127.255.255.254",
        "::1",
        "[::1]",
        "0:0:0:0:0:0:0:1",
        "localhost",
        "LocalHost",
        "localhost.",
        " 127.0.0.1 ",
    ],
)
def test_bind_is_loopback_for_loopback_hosts(host: str) -> None:
    assert Config(bind_host=host).bind_is_loopback


@pytest.mark.parametrize(
    "host",
    [
        "0.0.0.0",
        "::",
        "128.0.0.1",
        "126.255.255.255",
        "192.0.2.10",
        "2001:db8::1",
        "::ffff:127.0.0.1",  # mapped: not on the list, so not loopback
        "example.com",
        "localhost.example.com",
        "app.localhost",
        "localhostx",
        "[127.0.0.1]",
    ],
)
def test_bind_is_loopback_false_for_others(host: str) -> None:
    assert not Config(bind_host=host).bind_is_loopback


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"mode": "remote"}, "mode"),
        ({"mode": ""}, "mode"),
        ({"mode": 1}, "mode"),
        ({"bind_host": ""}, "bind_host"),
        ({"bind_host": "   "}, "bind_host"),
        ({"bind_host": None}, "bind_host"),
        ({"bind_port": 0}, "bind_port"),
        ({"bind_port": -1}, "bind_port"),
        ({"bind_port": 65536}, "bind_port"),
        ({"bind_port": "8000"}, "bind_port"),
        ({"bind_port": 8000.0}, "bind_port"),
        ({"bind_port": True}, "bind_port"),
        ({"daily_wayback_requests": -1}, "daily_wayback_requests"),
        ({"daily_wayback_requests": 50001}, "daily_wayback_requests"),
        ({"asks_retention_days": -1}, "asks_retention_days"),
        ({"recheck_days": 0}, "recheck_days"),
        ({"quote_max_words": 0}, "quote_max_words"),
        ({"quotes_per_result": 0}, "quotes_per_result"),
        ({"quotes_per_voice": 0}, "quotes_per_voice"),
        ({"quote_max_fraction": 0}, "quote_max_fraction"),
        ({"quote_max_fraction": -0.1}, "quote_max_fraction"),
        ({"quote_max_fraction": 1.01}, "quote_max_fraction"),
        ({"quote_max_fraction": float("nan")}, "quote_max_fraction"),
        ({"quote_max_fraction": "0.1"}, "quote_max_fraction"),
        ({"arquivo_per_second": 0}, "arquivo_per_second"),
        ({"arquivo_per_second": 5.01}, "arquivo_per_second"),
        ({"hn_per_second": -1.0}, "hn_per_second"),
        ({"hn_per_second": 6}, "hn_per_second"),
        ({"commoncrawl_per_second": float("nan")}, "commoncrawl_per_second"),
        ({"commoncrawl_per_second": 50.0}, "commoncrawl_per_second"),
        ({"require_token": "yes"}, "require_token"),
        ({"worker_enabled": 1}, "worker_enabled"),
        ({"enable_delicious": None}, "enable_delicious"),
        ({"external_warc_roots": "/srv/warcs"}, "external_warc_roots"),
        ({"external_warc_roots": [""]}, "external_warc_roots"),
        ({"external_warc_roots": [1]}, "external_warc_roots"),
        ({"sources_path": 3}, "path"),
    ],
)
def test_new_invalid_values_are_rejected(kwargs: dict[str, object], field: str) -> None:
    with pytest.raises(ValueError, match=field):
        Config(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("plans", "words"),
    [
        (None, "mapping"),
        ([], "mapping"),
        ({}, "anonymous, operator must be present"),
        ({"anonymous": {"per_minute": 1, "per_day": 1}}, "operator must be present"),
        ({"operator": {"per_minute": 0, "per_day": 0}}, "anonymous must be present"),
        ({"anonymous": 5, "operator": {"per_minute": 0, "per_day": 0}}, "anonymous must be"),
        ({"anonymous": {"per_minute": 1}, "operator": {"per_minute": 0, "per_day": 0}}, "keys"),
        (
            {
                "anonymous": {"per_minute": 1, "per_day": 1, "per_hour": 1},
                "operator": {"per_minute": 0, "per_day": 0},
            },
            "per_hour",
        ),
        (
            {
                "anonymous": {"per_minute": -1, "per_day": 1},
                "operator": {"per_minute": 0, "per_day": 0},
            },
            "anonymous.per_minute",
        ),
        (
            {
                "anonymous": {"per_minute": 1, "per_day": 1.5},
                "operator": {"per_minute": 0, "per_day": 0},
            },
            "anonymous.per_day",
        ),
        (
            {
                "anonymous": {"per_minute": True, "per_day": 1},
                "operator": {"per_minute": 0, "per_day": 0},
            },
            "anonymous.per_minute",
        ),
        (
            {
                "anonymous": {"per_minute": "30", "per_day": 1},
                "operator": {"per_minute": 0, "per_day": 0},
            },
            "anonymous.per_minute",
        ),
        (
            {
                "": {"per_minute": 1, "per_day": 1},
                "anonymous": {"per_minute": 1, "per_day": 1},
                "operator": {"per_minute": 0, "per_day": 0},
            },
            "plan name",
        ),
    ],
)
def test_bad_plans_are_rejected(plans: object, words: str) -> None:
    with pytest.raises(ValueError, match=re.escape(words)) as info:
        Config(plans=plans)  # type: ignore[arg-type]
    assert "plans" in str(info.value)


def test_new_boundary_values_are_accepted() -> None:
    low = Config(
        bind_port=1,
        daily_wayback_requests=0,
        asks_retention_days=0,
        recheck_days=1,
        quote_max_words=1,
        quotes_per_result=1,
        quotes_per_voice=1,
        quote_max_fraction=0.001,
        arquivo_per_second=0.01,
        hn_per_second=0.01,
        commoncrawl_per_second=0.01,
        plans={
            "anonymous": {"per_minute": 0, "per_day": 0},
            "operator": {"per_minute": 0, "per_day": 0},
        },
    )
    assert low.daily_wayback_requests == 0 and low.asks_retention_days == 0
    high = Config(
        bind_port=65535,
        daily_wayback_requests=50000,
        quote_max_fraction=0.10,
        quote_max_words=25,
        recheck_days=365,
        arquivo_per_second=5.0,
        hn_per_second=5,
        commoncrawl_per_second=5.0,
    )
    assert high.bind_port == 65535 and high.daily_wayback_requests == 50000
    assert high.quote_max_fraction == 0.10 and high.hn_per_second == 5


# ------------------------------------------------------- new fields from YAML


def test_new_fields_from_yaml(tmp_path: Path) -> None:
    one, two = (tmp_path / "w1").as_posix(), (tmp_path / "w2").as_posix()
    path = write_yaml(
        tmp_path,
        f"""
mode: local
bind_host: "::1"
bind_port: 8443
require_token: yes
daily_wayback_requests: 250
worker_enabled: true
asks_retention_days: 0
external_warc_roots:
  - '{one}'
  - '{two}'
ledger_path: '{(tmp_path / "led.db").as_posix()}'
keys_db_path: '{(tmp_path / "keys.db").as_posix()}'
sources_path: '{(tmp_path / "src.json").as_posix()}'
plans:
  anonymous: {{per_minute: 5, per_day: 50}}
  operator: {{per_minute: 0, per_day: 0}}
  partner: {{per_minute: 90, per_day: 9000}}
quote_max_words: 20
quote_max_fraction: 0.05
quotes_per_result: 1
quotes_per_voice: 2
recheck_days: 14
arquivo_per_second: 0.5
hn_per_second: 2
commoncrawl_per_second: 0.25
enable_delicious: false
""",
    )
    c = load_config(path, env={})
    assert c.mode == "local"
    assert c.bind_host == "::1" and c.bind_is_loopback
    assert c.bind_port == 8443
    assert c.require_token is True
    assert c.daily_wayback_requests == 250
    assert c.worker_enabled is True
    assert c.asks_retention_days == 0
    assert c.external_warc_roots == [tmp_path / "w1", tmp_path / "w2"]
    assert c.ledger_path == tmp_path / "led.db"
    assert c.keys_db_path == tmp_path / "keys.db"
    assert c.sources_path == tmp_path / "src.json"
    assert c.plans == {  # the YAML mapping replaces the defaults as a whole
        "anonymous": {"per_minute": 5, "per_day": 50},
        "operator": {"per_minute": 0, "per_day": 0},
        "partner": {"per_minute": 90, "per_day": 9000},
    }
    assert c.quote_max_words == 20
    assert c.quote_max_fraction == 0.05
    assert c.quotes_per_result == 1
    assert c.quotes_per_voice == 2
    assert c.recheck_days == 14
    assert c.arquivo_per_second == 0.5
    assert c.hn_per_second == 2.0 and isinstance(c.hn_per_second, float)
    assert c.commoncrawl_per_second == 0.25
    assert c.enable_delicious is False


def test_yaml_external_warc_roots_as_separated_text_or_blank(tmp_path: Path) -> None:
    joined = os.pathsep.join([(tmp_path / "a").as_posix(), (tmp_path / "b").as_posix()])
    path = write_yaml(tmp_path, f"external_warc_roots: '{joined}'\n")
    assert load_config(path, env={}).external_warc_roots == [tmp_path / "a", tmp_path / "b"]
    blank = write_yaml(tmp_path, "external_warc_roots:\nsources_path:\n", "blank.yaml")
    c = load_config(blank, env={})
    assert c.external_warc_roots == []
    assert c.sources_path is None


def test_yaml_derived_paths_follow_yaml_data_root(tmp_path: Path) -> None:
    path = write_yaml(tmp_path, f"data_root: '{(tmp_path / 'd').as_posix()}'\n")
    c = load_config(path, env={})
    assert c.ledger_path == tmp_path / "d" / "ledger.db"
    assert c.keys_db_path == tmp_path / "d" / "keys.db"


@pytest.mark.parametrize(
    ("text", "field"),
    [
        ("mode: public\n", "mode"),
        ("mode:\n", "mode"),
        ("bind_port: 70000\n", "bind_port"),
        ("bind_port: http\n", "bind_port"),
        ("bind_host: ''\n", "bind_host"),
        ("daily_wayback_requests: 100000\n", "daily_wayback_requests"),
        ("daily_wayback_requests: -1\n", "daily_wayback_requests"),
        ("require_token: perhaps\n", "require_token"),
        ("asks_retention_days: -3\n", "asks_retention_days"),
        ("recheck_days: 0\n", "recheck_days"),
        ("quote_max_fraction: 2\n", "quote_max_fraction"),
        ("quote_max_words: 0\n", "quote_max_words"),
        ("hn_per_second: 10\n", "hn_per_second"),
        ("external_warc_roots: {a: 1}\n", "external_warc_roots"),
        ("external_warc_roots: [1, 2]\n", "external_warc_roots"),
        ("plans:\n", "plans"),
        ("plans: [anonymous]\n", "plans"),
        ("plans: {free: {per_minute: 1, per_day: 1}}\n", "plans"),
        (
            "plans: {anonymous: {per_minute: 1, per_day: -1}, operator: {per_minute: 0, per_day: 0}}\n",
            "plans",
        ),
    ],
)
def test_bad_yaml_new_values_raise_value_error(tmp_path: Path, text: str, field: str) -> None:
    path = write_yaml(tmp_path, text)
    with pytest.raises(ValueError, match=field):
        load_config(path, env={})


# -------------------------------------------------------- new fields from env


def test_new_fields_from_env(tmp_path: Path) -> None:
    roots = os.pathsep.join([str(tmp_path / "w1"), " ", str(tmp_path / "w2"), ""])
    c = load_config(
        env={
            "PASTSEARCH_MODE": "local",
            "PASTSEARCH_BIND_HOST": "localhost",
            "PASTSEARCH_BIND_PORT": "9000",
            "PASTSEARCH_REQUIRE_TOKEN": "on",
            "PASTSEARCH_DAILY_WAYBACK_REQUESTS": "0",
            "PASTSEARCH_WORKER_ENABLED": "1",
            "PASTSEARCH_ASKS_RETENTION_DAYS": "7",
            "PASTSEARCH_EXTERNAL_WARC_ROOTS": roots,
            "PASTSEARCH_LEDGER_PATH": str(tmp_path / "led.db"),
            "PASTSEARCH_KEYS_DB_PATH": str(tmp_path / "k.db"),
            "PASTSEARCH_SOURCES_PATH": str(tmp_path / "s.json"),
            "PASTSEARCH_QUOTE_MAX_WORDS": "15",
            "PASTSEARCH_QUOTE_MAX_FRACTION": "0.02",
            "PASTSEARCH_QUOTES_PER_RESULT": "1",
            "PASTSEARCH_QUOTES_PER_VOICE": "2",
            "PASTSEARCH_RECHECK_DAYS": "60",
            "PASTSEARCH_ARQUIVO_PER_SECOND": "0.5",
            "PASTSEARCH_HN_PER_SECOND": "5",
            "PASTSEARCH_COMMONCRAWL_PER_SECOND": "2.5",
            "PASTSEARCH_ENABLE_DELICIOUS": "no",
        }
    )
    assert c.mode == "local"
    assert c.bind_host == "localhost" and c.bind_is_loopback
    assert c.bind_port == 9000 and isinstance(c.bind_port, int)
    assert c.require_token is True
    assert c.daily_wayback_requests == 0
    assert c.worker_enabled is True
    assert c.asks_retention_days == 7
    assert c.external_warc_roots == [tmp_path / "w1", tmp_path / "w2"]  # blanks skipped
    assert c.ledger_path == tmp_path / "led.db"
    assert c.keys_db_path == tmp_path / "k.db"
    assert c.sources_path == tmp_path / "s.json"
    assert c.quote_max_words == 15
    assert c.quote_max_fraction == 0.02
    assert c.quotes_per_result == 1
    assert c.quotes_per_voice == 2
    assert c.recheck_days == 60
    assert c.arquivo_per_second == 0.5
    assert c.hn_per_second == 5.0
    assert c.commoncrawl_per_second == 2.5
    assert c.enable_delicious is False
    assert c.plans == EXPECTED_PLANS


def test_env_external_warc_roots_use_the_os_path_separator(tmp_path: Path) -> None:
    one = str(tmp_path / "one")
    # The other platform's separator is not a separator here.
    other = ";" if os.pathsep == ":" else ":"
    c = load_config(env={"PASTSEARCH_EXTERNAL_WARC_ROOTS": one})
    assert c.external_warc_roots == [tmp_path / "one"]
    c = load_config(env={"PASTSEARCH_EXTERNAL_WARC_ROOTS": os.pathsep.join([one, one + "2"])})
    assert c.external_warc_roots == [tmp_path / "one", tmp_path / "one2"]
    c = load_config(env={"PASTSEARCH_EXTERNAL_WARC_ROOTS": "rel" + other + "dir"})
    assert c.external_warc_roots == [Path("rel" + other + "dir")]


def test_env_blank_external_warc_roots_keeps_yaml(tmp_path: Path) -> None:
    path = write_yaml(tmp_path, f"external_warc_roots: ['{(tmp_path / 'w').as_posix()}']\n")
    c = load_config(path, env={"PASTSEARCH_EXTERNAL_WARC_ROOTS": "  "})
    assert c.external_warc_roots == [tmp_path / "w"]


def test_env_derived_paths_follow_env_data_root(tmp_path: Path) -> None:
    c = load_config(env={"PASTSEARCH_DATA_ROOT": str(tmp_path / "d")})
    assert c.ledger_path == tmp_path / "d" / "ledger.db"
    assert c.keys_db_path == tmp_path / "d" / "keys.db"


def test_plans_are_never_read_from_the_environment(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="PASTSEARCH_PLANS.*YAML"):
        load_config(env={"PASTSEARCH_PLANS": "free=1"})
    path = write_yaml(
        tmp_path,
        "plans: {anonymous: {per_minute: 1, per_day: 2}, operator: {per_minute: 0, per_day: 0}}\n",
    )
    c = load_config(path, env={"PASTSEARCH_PLANS": " "})  # blank counts as unset
    assert c.plans["anonymous"] == {"per_minute": 1, "per_day": 2}


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PASTSEARCH_MODE", "public"),
        ("PASTSEARCH_BIND_PORT", "0"),
        ("PASTSEARCH_BIND_PORT", "eighty"),
        ("PASTSEARCH_DAILY_WAYBACK_REQUESTS", "50001"),
        ("PASTSEARCH_DAILY_WAYBACK_REQUESTS", "-1"),
        ("PASTSEARCH_REQUIRE_TOKEN", "maybe"),
        ("PASTSEARCH_WORKER_ENABLED", "2"),
        ("PASTSEARCH_ASKS_RETENTION_DAYS", "-1"),
        ("PASTSEARCH_RECHECK_DAYS", "0"),
        ("PASTSEARCH_QUOTE_MAX_FRACTION", "0"),
        ("PASTSEARCH_QUOTES_PER_VOICE", "0"),
        ("PASTSEARCH_ARQUIVO_PER_SECOND", "5.5"),
        ("PASTSEARCH_HN_PER_SECOND", "nan"),
        ("PASTSEARCH_COMMONCRAWL_PER_SECOND", "0"),
    ],
)
def test_bad_env_new_values_raise_value_error(name: str, value: str) -> None:
    field = name.removeprefix("PASTSEARCH_").lower()
    with pytest.raises(ValueError, match=f"{name}|{field}"):
        load_config(env={name: value})


# ------------------------------------------------------------------- secrets


def test_secret_env_names() -> None:
    assert TOKEN_ENV == "PASTSEARCH_TOKEN"
    assert LEDGER_KEY_ENV == "PASTSEARCH_LEDGER_KEY"
    names = {f.name for f in dataclasses.fields(Config)}
    assert "token" not in names and "ledger_key" not in names


def _assert_no_secret(text: str) -> None:
    assert SECRET_TOKEN not in text
    assert SECRET_LEDGER_KEY not in text


def test_secret_env_vars_are_ignored_and_never_stored() -> None:
    env = {TOKEN_ENV: SECRET_TOKEN, LEDGER_KEY_ENV: SECRET_LEDGER_KEY}
    c = load_config(env=env)
    assert c == Config()
    _assert_no_secret(repr(c))
    _assert_no_secret(str(dataclasses.asdict(c)))
    _assert_no_secret(repr(vars(c)))


def test_secret_env_vars_in_the_process_env_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOKEN_ENV, SECRET_TOKEN)
    monkeypatch.setenv(LEDGER_KEY_ENV, SECRET_LEDGER_KEY)
    c = load_config()
    assert c == Config()
    _assert_no_secret(repr(c))


def test_errors_never_carry_secret_values(tmp_path: Path) -> None:
    env = {
        TOKEN_ENV: SECRET_TOKEN,
        LEDGER_KEY_ENV: SECRET_LEDGER_KEY,
        "PASTSEARCH_BIND_PORT": "0",
    }
    with pytest.raises(ValueError) as info:
        load_config(env=env)
    _assert_no_secret(str(info.value))
    path = write_yaml(tmp_path, "cdx_per_minuet: 1\n")
    with pytest.raises(ValueError) as info:
        load_config(path, env=env)
    _assert_no_secret(str(info.value))


@pytest.mark.parametrize(
    ("key", "value"), [("token", SECRET_TOKEN), ("ledger_key", SECRET_LEDGER_KEY)]
)
def test_secrets_in_yaml_are_refused_without_echoing_them(
    tmp_path: Path, key: str, value: str
) -> None:
    path = write_yaml(tmp_path, f"{key}: {value}\n")
    with pytest.raises(ValueError, match="secret") as info:
        load_config(path, env={})
    message = str(info.value)
    assert key in message
    assert "PASTSEARCH_TOKEN" in message and "PASTSEARCH_LEDGER_KEY" in message
    _assert_no_secret(message)


# ------------------------------------------------------- fixes from the M1a review


@pytest.mark.parametrize(
    "text",
    [
        'token: "Zq9secret-value-that-must-stay-hidden\n',  # the closing quote is missing
        "ledger_key: Zq9secret-value-that-must-stay-hidden: 0123\n",  # ": " inside the value
        "\ttoken: Zq9secret-value-that-must-stay-hidden\n",  # a tab before the key
        "depth_limit: 1\nledger_key: [Zq9secret-value-that-must-stay-hidden\n",
    ],
)
def test_a_yaml_syntax_error_never_quotes_the_file(tmp_path: Path, text: str) -> None:
    path = write_yaml(tmp_path, text)
    with pytest.raises(ValueError) as caught:
        load_config(path, env={})
    message = str(caught.value)
    assert "Zq9secret" not in message
    assert str(path) in message and "line" in message
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


# ------------------------------------------------- Build 2: daily lane requests

EXPECTED_DAILY_LANES = {"arquivo": 500, "hn": 500, "commoncrawl": 500, "ia_items": 100}


def test_daily_lane_requests_default_and_are_copies() -> None:
    assert DAILY_LANE_NAMES == ("arquivo", "hn", "commoncrawl", "ia_items")
    assert dict(DEFAULT_DAILY_LANE_REQUESTS) == EXPECTED_DAILY_LANES
    assert MAX_DAILY_LANE_REQUESTS == 100000
    first, second = Config(), Config()
    assert first.daily_lane_requests == EXPECTED_DAILY_LANES
    first.daily_lane_requests["hn"] = 1
    assert second.daily_lane_requests["hn"] == 500
    assert DEFAULT_DAILY_LANE_REQUESTS["hn"] == 500
    with pytest.raises(TypeError):
        DEFAULT_DAILY_LANE_REQUESTS["hn"] = 1  # type: ignore[index]


def test_a_partial_daily_lane_mapping_is_merged_over_the_default() -> None:
    given = {"hn": 0, "ia_items": MAX_DAILY_LANE_REQUESTS}
    c = Config(daily_lane_requests=given)
    assert c.daily_lane_requests == {
        "arquivo": 500,
        "hn": 0,  # zero: the lane sends nothing that day
        "commoncrawl": 500,
        "ia_items": 100000,
    }
    assert given == {"hn": 0, "ia_items": 100000}  # the caller's mapping is not changed
    assert c.daily_lane_requests is not given
    assert Config(daily_lane_requests={}).daily_lane_requests == EXPECTED_DAILY_LANES


@pytest.mark.parametrize(
    ("value", "words"),
    [
        ({"wayback": 10}, "unknown lane"),  # the Archive has daily_wayback_requests
        ({"arquivo": 1, "delicious": 1}, "unknown lane"),
        ({"hn": -1}, "hn"),
        ({"hn": MAX_DAILY_LANE_REQUESTS + 1}, "hn"),
        ({"hn": True}, "hn"),
        ({"hn": 1.5}, "hn"),
        ({"hn": 10.0}, "hn"),
        ({"hn": "5"}, "hn"),
        ({"hn": None}, "hn"),
        ([("hn", 5)], "mapping"),
        ("hn=5", "mapping"),
        (None, "mapping"),
    ],
)
def test_bad_daily_lane_requests_are_refused(value: object, words: str) -> None:
    with pytest.raises(ValueError, match="daily_lane_requests") as info:
        Config(daily_lane_requests=value)  # type: ignore[arg-type]
    assert words in str(info.value)


def test_daily_lane_requests_from_yaml_are_merged(tmp_path: Path) -> None:
    path = write_yaml(tmp_path, "daily_lane_requests:\n  arquivo: 0\n  commoncrawl: 25\n")
    c = load_config(path, env={})
    assert c.daily_lane_requests == {"arquivo": 0, "hn": 500, "commoncrawl": 25, "ia_items": 100}
    blank = write_yaml(tmp_path, "daily_lane_requests: {}\n", name="blank.yaml")
    assert load_config(blank, env={}).daily_lane_requests == EXPECTED_DAILY_LANES


@pytest.mark.parametrize(
    "text",
    [
        "daily_lane_requests: {wayback: 5}\n",
        "daily_lane_requests: {hn: -1}\n",
        "daily_lane_requests: {hn: 100001}\n",
        "daily_lane_requests: {hn: yes}\n",
        "daily_lane_requests: {hn: 2.5}\n",
        "daily_lane_requests: [hn, 5]\n",
        "daily_lane_requests: 500\n",
    ],
)
def test_bad_yaml_daily_lane_requests_raise_value_error(tmp_path: Path, text: str) -> None:
    path = write_yaml(tmp_path, text)
    with pytest.raises(ValueError, match="daily_lane_requests"):
        load_config(path, env={})


def test_daily_lane_requests_are_never_read_from_the_environment(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="PASTSEARCH_DAILY_LANE_REQUESTS.*YAML"):
        load_config(env={"PASTSEARCH_DAILY_LANE_REQUESTS": "hn=0"})
    path = write_yaml(tmp_path, "daily_lane_requests: {hn: 7}\n")
    c = load_config(path, env={"PASTSEARCH_DAILY_LANE_REQUESTS": "  "})  # blank counts as unset
    assert c.daily_lane_requests["hn"] == 7
    assert load_config(env={"PASTSEARCH_HN_DAILY": "1"}) == Config()


# ------------------------------------------------------- Build 2: agent model


def test_agent_model_is_empty_by_default_and_leaves_the_user_agent_alone() -> None:
    c = Config()
    assert c.agent_model == ""
    assert c.user_agent == f"pastsearch/{__version__} (+{CONTACT_PLACEHOLDER})"


def test_agent_model_is_named_in_the_user_agent() -> None:
    c = Config(agent_model="  example-model-2  ")
    assert c.agent_model == "example-model-2"  # trimmed
    assert c.user_agent == (
        f"pastsearch/{__version__} (+{CONTACT_PLACEHOLDER}; agent model example-model-2)"
    )
    real = Config(contact="mailto:operator@example.org", agent_model="tiny-lm v1.0")
    assert real.user_agent == (
        f"pastsearch/{__version__} (+mailto:operator@example.org; agent model tiny-lm v1.0)"
    )
    assert Config(agent_model="   ").user_agent == Config().user_agent  # blank means unset


def test_agent_model_comes_from_the_environment_or_yaml(tmp_path: Path) -> None:
    assert load_config(env={"PASTSEARCH_AGENT_MODEL": "model-a"}).agent_model == "model-a"
    path = write_yaml(tmp_path, "agent_model: model-b\n")
    assert load_config(path, env={}).agent_model == "model-b"
    assert load_config(path, env={"PASTSEARCH_AGENT_MODEL": "model-c"}).agent_model == "model-c"
    assert load_config(path, env={"PASTSEARCH_AGENT_MODEL": " "}).agent_model == "model-b"


@pytest.mark.parametrize(
    "value",
    [
        "m" * (MAX_AGENT_MODEL_CHARS + 1),
        "model (beta)",
        "model)",
        "model; evil",
        "modèle",
        "model\nX-Injected: 1",
        "model\tname",
        "model\x7f",
        42,
        None,
    ],
)
def test_bad_agent_models_are_refused_without_echoing_them(value: object) -> None:
    with pytest.raises(ValueError, match="agent_model") as info:
        Config(agent_model=value)  # type: ignore[arg-type]
    if isinstance(value, str):
        assert value.strip() not in str(info.value)


def test_agent_model_limits_are_inclusive() -> None:
    assert MAX_AGENT_MODEL_CHARS == 80
    longest = "m" * MAX_AGENT_MODEL_CHARS
    assert Config(agent_model=longest).agent_model == longest
    printable = "A-z 0~9 !\"#$%&'*+,./:<=>?@[\\]^_`{|}"
    assert Config(agent_model=printable).agent_model == printable


def test_a_bad_agent_model_from_the_environment_is_refused() -> None:
    with pytest.raises(ValueError, match="agent_model"):
        load_config(env={"PASTSEARCH_AGENT_MODEL": "model (beta)"})


# ------------------------------------------- quote ceilings (review finding gates-16)


@pytest.mark.parametrize(
    "changes",
    [
        {"quote_max_words": 26},
        {"quote_max_fraction": 0.11},
        {"quotes_per_result": 2},
        {"quotes_per_voice": 4},
        {"recheck_days": 10**9},
        {"recheck_days": 366},
    ],
)
def test_a_configuration_may_quote_less_never_more(changes: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        Config(**changes)


def test_the_quote_ceilings_are_the_defaults() -> None:
    c = Config()
    assert (c.quote_max_words, c.quote_max_fraction) == (MAX_QUOTE_WORDS, MAX_QUOTE_FRACTION)
    assert (c.quotes_per_result, c.quotes_per_voice) == (
        MAX_QUOTES_PER_RESULT,
        MAX_QUOTES_PER_VOICE,
    )
    assert Config(recheck_days=MAX_RECHECK_DAYS).recheck_days == 365
    with pytest.raises(ValueError, match="quote_max_words"):
        load_config(env={"PASTSEARCH_QUOTE_MAX_WORDS": "1000000"})


# ------------------------------------------------ the side modules' settings


def test_side_module_defaults(tmp_path: Path) -> None:
    c = Config(archive_root=tmp_path)
    assert c.profiles_dir is None and c.default_profile_id is None
    assert c.verify_supported_threshold == 0.5 and c.verify_partial_threshold == 0.25
    assert c.evidence_root == tmp_path / "pastsearch" / "evidence"
    assert c.ai_agents_max_age_days == 180
    assert c.recheck_max_age_hours == 24
    assert c.recheck_live_per_host == 3
    assert c.simhash_max_distance == MAX_SIMHASH_DISTANCE == 3
    moved = Config(archive_root=tmp_path, data_root=tmp_path / "d")
    assert moved.evidence_root == tmp_path / "d" / "evidence"
    assert Config(evidence_root=tmp_path / "e").evidence_root == tmp_path / "e"


def test_side_module_settings_from_yaml_and_env(tmp_path: Path) -> None:
    path = write_yaml(
        tmp_path,
        f"""
profiles_dir: '{(tmp_path / "profiles").as_posix()}'
default_profile_id: librarian
verify_supported_threshold: 0.7
verify_partial_threshold: 0.3
simhash_max_distance: 2
""",
    )
    c = load_config(path, env={})
    assert c.profiles_dir == tmp_path / "profiles"
    assert c.default_profile_id == "librarian"
    assert (c.verify_supported_threshold, c.verify_partial_threshold) == (0.7, 0.3)
    assert c.simhash_max_distance == 2
    c = load_config(
        env={
            "PASTSEARCH_EVIDENCE_ROOT": str(tmp_path / "ev"),
            "PASTSEARCH_DEFAULT_PROFILE_ID": " small ",
            "PASTSEARCH_AI_AGENTS_MAX_AGE_DAYS": "30",
            "PASTSEARCH_RECHECK_MAX_AGE_HOURS": "6",
            "PASTSEARCH_RECHECK_LIVE_PER_HOST": "0",
            "PASTSEARCH_VERIFY_SUPPORTED_THRESHOLD": "1",
            "PASTSEARCH_VERIFY_PARTIAL_THRESHOLD": "0",
        }
    )
    assert c.evidence_root == tmp_path / "ev"
    assert c.default_profile_id == "small"
    assert (c.ai_agents_max_age_days, c.recheck_max_age_hours) == (30, 6)
    assert c.recheck_live_per_host == 0
    assert (c.verify_supported_threshold, c.verify_partial_threshold) == (1.0, 0.0)


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"verify_partial_threshold": 0.6}, "verify_partial_threshold"),  # above supported
        ({"verify_supported_threshold": 0.2}, "verify_partial_threshold"),
        ({"verify_supported_threshold": 1.01}, "verify_supported_threshold"),
        ({"verify_partial_threshold": -0.01}, "verify_partial_threshold"),
        ({"verify_supported_threshold": float("nan")}, "verify_supported_threshold"),
        ({"verify_partial_threshold": "0.2"}, "verify_partial_threshold"),
        ({"verify_supported_threshold": True}, "verify_supported_threshold"),
        ({"simhash_max_distance": 4}, "simhash_max_distance"),
        ({"simhash_max_distance": -1}, "simhash_max_distance"),
        ({"simhash_max_distance": 2.0}, "simhash_max_distance"),
        ({"ai_agents_max_age_days": 0}, "ai_agents_max_age_days"),
        ({"recheck_max_age_hours": 0}, "recheck_max_age_hours"),
        ({"recheck_live_per_host": -1}, "recheck_live_per_host"),
        ({"default_profile_id": 3}, "default_profile_id"),
    ],
)
def test_bad_side_module_settings_are_refused(changes: dict[str, object], field: str) -> None:
    with pytest.raises(ValueError, match=field):
        Config(**changes)


def test_equal_thresholds_and_the_edges_are_accepted() -> None:
    c = Config(verify_supported_threshold=0.4, verify_partial_threshold=0.4)
    assert c.verify_supported_threshold == c.verify_partial_threshold == 0.4
    assert Config(verify_supported_threshold=1, verify_partial_threshold=0)
    assert Config(simhash_max_distance=0).simhash_max_distance == 0
