from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import pytest

from pastsearch import __version__
from pastsearch.config import (
    CONTACT_PLACEHOLDER,
    DEFAULT_DENY_HOSTS,
    DEFAULT_SHALLOW_PATTERNS,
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
    ):
        assert path.is_relative_to(tmp_path)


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
