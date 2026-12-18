"""The deployment files under deploy/ (contract 14.2 and 14.3).

Docker is not available where this was written, so nothing here builds or runs
an image. The tests check that each file parses and that every path, setting
and environment name it mentions exists. Each check is a small function that
returns the problems it finds; every test runs it on the real file (no problem)
and on a copy broken on purpose (the problem is found), so each rule can fail.
"""

from __future__ import annotations

import dataclasses
import json
import re
import shlex
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from pastsearch import mode as modes
from pastsearch.config import (
    CONFIG_ENV,
    DAILY_LANE_NAMES,
    LEDGER_KEY_ENV,
    TOKEN_ENV,
    Config,
    load_config,
)

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
DOCKERFILE = DEPLOY / "Dockerfile"
COMPOSE = DEPLOY / "compose.yaml"
ENV_EXAMPLE = DEPLOY / ".env.example"
CONFIG_EXAMPLE = DEPLOY / "config.example.yaml"

CONFIG_FIELDS = frozenset(f.name for f in dataclasses.fields(Config))
ENV_NAMES = frozenset({TOKEN_ENV, LEDGER_KEY_ENV, CONFIG_ENV})
# The ten Config fields the Track C merge adds (contract section 17, item 3).
MERGE_FIELDS = frozenset(
    {
        "api_max_body_bytes",
        "api_deadline_seconds",
        "api_queue_max",
        "api_caller_concurrency",
        "api_caller_upstream_per_day",
        "api_connection_max",
        "cors_origins",
        "openai_extractive_modes",
        "openai_librarian_modes",
        "trusted_proxies",
    }
)
SERVE_CMD = ["python", "-m", "pastsearch.serve"]


def _known_env_name(name: str) -> bool:
    """True for PASTSEARCH_<FIELD> of a Config field, and for the three secret or file names."""
    if name in ENV_NAMES:
        return True
    return name.startswith("PASTSEARCH_") and name[len("PASTSEARCH_") :].lower() in CONFIG_FIELDS


# ------------------------------------------------------------------ Dockerfile


def _instructions(text: str) -> list[tuple[str, str]]:
    """(INSTRUCTION, arguments) pairs, with continuation lines joined and comments dropped."""
    out: list[tuple[str, str]] = []
    pending = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not pending and (not line or line.startswith("#")):
            continue
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        line = pending + line
        pending = ""
        word, _, rest = line.partition(" ")
        out.append((word.upper(), rest.strip()))
    if pending:
        out.append(("UNTERMINATED", pending))
    return out


def _env_pairs(arguments: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for item in shlex.split(arguments):
        name, sep, value = item.partition("=")
        if not sep:
            raise ValueError(f"ENV item without '=': {item}")
        pairs[name] = value
    return pairs


def dockerfile_problems(text: str, root: Path = ROOT) -> list[str]:
    """Every rule of contract 14.3 that the Dockerfile ``text`` breaks."""
    problems: list[str] = []
    steps = _instructions(text)
    names = [word for word, _ in steps]
    if "UNTERMINATED" in names:
        problems.append("a continuation line is not terminated")
    froms = [args for word, args in steps if word == "FROM"]
    if not froms or froms[0].split()[0] != "python:3.12-slim":
        problems.append("the first FROM is not python:3.12-slim")
    if "CMD" not in names:
        problems.append("no CMD")
    cmd_at = names.index("CMD") if "CMD" in names else len(names)
    users = [(i, args) for i, (word, args) in enumerate(steps) if word == "USER" and i < cmd_at]
    if not users or users[-1][1].split(":")[0] in ("root", "0", ""):
        problems.append("no non-root USER before CMD")
    elif not any(
        word == "RUN" and "useradd" in args and users[-1][1] in args.split() for word, args in steps
    ):
        problems.append("the USER is never created")
    for word, args in steps:
        if word == "COPY":
            parts = [p for p in shlex.split(args) if not p.startswith("--")]
            for source in parts[:-1]:
                if not (root / source).exists():
                    problems.append(f"COPY source {source} does not exist")
        if word == "ENV":
            for name in _env_pairs(args):
                if name.startswith("PASTSEARCH_") and not _known_env_name(name):
                    problems.append(f"ENV {name} is not a Config field")
    cmds = [args for word, args in steps if word == "CMD"]
    if cmds:
        try:
            cmd = json.loads(cmds[-1])
        except ValueError:
            cmd = None
        if cmd != SERVE_CMD:
            problems.append("CMD is not python -m pastsearch.serve")
    serve_text = (root / "pastsearch" / "serve.py").read_text(encoding="utf-8")
    if not re.search(
        r'^if __name__ == "__main__":\n    raise SystemExit\(main\(\)\)', serve_text, re.M
    ):
        problems.append("pastsearch/serve.py has no __main__ guard")
    exposed = [args for word, args in steps if word == "EXPOSE"]
    if exposed != [str(Config().bind_port)]:
        problems.append("EXPOSE is not Config().bind_port")
    health = [args for word, args in steps if word == "HEALTHCHECK"]
    if len(health) != 1 or "/healthz" not in health[0]:
        problems.append("the HEALTHCHECK does not name /healthz")
    elif f"127.0.0.1:{Config().bind_port}/healthz" not in health[0]:
        problems.append("the HEALTHCHECK does not call the served port")
    return problems


def test_the_dockerfile_follows_every_rule() -> None:
    assert dockerfile_problems(DOCKERFILE.read_text(encoding="utf-8")) == []


def test_the_dockerfile_env_lines_give_the_container_settings() -> None:
    env: dict[str, str] = {}
    for word, args in _instructions(DOCKERFILE.read_text(encoding="utf-8")):
        if word == "ENV":
            env.update(_env_pairs(args))
    assert env["PASTSEARCH_MODE"] == "shared"
    assert env["PASTSEARCH_BIND_HOST"] == "0.0.0.0"
    assert env["PASTSEARCH_BIND_PORT"] == str(Config().bind_port)
    cfg = load_config(env={k: v for k, v in env.items() if k.startswith("PASTSEARCH_")})
    assert cfg.mode == "shared"
    assert not cfg.bind_is_loopback  # so the container refuses to start without a token
    assert modes.check_startup(cfg, False) == [modes.PUBLIC_BIND_PROBLEM]
    assert modes.check_startup(cfg, True) == []


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        (
            "FROM python:3.12-slim",
            "FROM python:3.13-slim",
            "the first FROM is not python:3.12-slim",
        ),
        ("USER pastsearch\n", "", "no non-root USER before CMD"),
        ("USER pastsearch\n", "USER root\n", "no non-root USER before CMD"),
        ("USER pastsearch\n", "USER someone\n", "the USER is never created"),
        ("COPY pastsearch ./pastsearch", "COPY no_such_dir ./x", "COPY source no_such_dir"),
        ("PASTSEARCH_MODE=shared", "PASTSEARCH_NO_SUCH=1", "ENV PASTSEARCH_NO_SUCH is not"),
        ('"pastsearch.serve"]', '"pastsearch.cli"]', "CMD is not python -m pastsearch.serve"),
        ("EXPOSE 8000", "EXPOSE 8080", "EXPOSE is not Config().bind_port"),
        ("/healthz", "/v1/coverage", "the HEALTHCHECK does not name /healthz"),
    ],
)
def test_each_dockerfile_rule_catches_a_broken_copy(old: str, new: str, problem: str) -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert old in text
    problems = dockerfile_problems(text.replace(old, new, 1))
    assert any(p.startswith(problem) for p in problems), problems


def _copied_sources(dockerfile_text: str) -> set[str]:
    sources: set[str] = set()
    for word, args in _instructions(dockerfile_text):
        if word == "COPY":
            parts = [p for p in shlex.split(args) if not p.startswith("--")]
            sources.update(part.rstrip("/") for part in parts[:-1])
    return sources


def pyproject_copy_problems(dockerfile_text: str, pyproject_text: str) -> list[str]:
    """Files ``pyproject.toml`` makes ``pip install .`` read that the Dockerfile does not COPY.

    Merge item 13 (contract 17): once the project declares a readme or licence files, the image
    must copy them before ``pip install .``, or the build fails.
    """
    project = tomllib.loads(pyproject_text).get("project", {})
    named: list[str] = []
    readme = project.get("readme")
    if isinstance(readme, str):
        named.append(readme)
    elif isinstance(readme, dict) and isinstance(readme.get("file"), str):
        named.append(readme["file"])
    licence = project.get("license")
    if isinstance(licence, dict) and isinstance(licence.get("file"), str):
        named.append(licence["file"])
    named.extend(str(item) for item in project.get("license-files") or [])
    copied = _copied_sources(dockerfile_text)
    return [f"{name} is not copied before pip install" for name in named if name not in copied]


def test_the_dockerfile_copies_every_file_the_project_metadata_names() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert pyproject_copy_problems(DOCKERFILE.read_text(encoding="utf-8"), pyproject) == []
    declared = pyproject.replace(
        'name = "pastsearch"',
        'name = "pastsearch"\nreadme = "README.md"\nlicense-files = ["NOTICE"]',
    )
    assert pyproject_copy_problems(DOCKERFILE.read_text(encoding="utf-8"), declared) == [
        "README.md is not copied before pip install",
        "NOTICE is not copied before pip install",
    ]


def test_the_main_guard_rule_catches_a_serve_module_without_one(tmp_path: Path) -> None:
    (tmp_path / "pastsearch").mkdir()
    (tmp_path / "pastsearch" / "serve.py").write_text("def main():\n    return 0\n", "utf-8")
    (tmp_path / "pyproject.toml").write_text("", "utf-8")
    problems = dockerfile_problems(DOCKERFILE.read_text(encoding="utf-8"), tmp_path)
    assert "pastsearch/serve.py has no __main__ guard" in problems


# --------------------------------------------------------------- compose.yaml


def _volume_target(entry: Any) -> tuple[str, str]:
    """(source, target) of a short-form volume entry "source:target[:mode]"."""
    parts = str(entry).split(":")
    return parts[0], parts[1] if len(parts) > 1 else ""


def compose_problems(text: str, deploy: Path = DEPLOY) -> list[str]:
    """Every rule of contract 14.3 that the compose file ``text`` breaks."""
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return ["not valid YAML"]
    if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict):
        return ["no services mapping"]
    problems: list[str] = []
    services = doc["services"]
    if len(services) != 1:
        problems.append("not exactly one service")
    named = set(doc.get("volumes") or {})
    for service in services.values():
        for port in service.get("ports") or []:
            if not str(port).startswith("127.0.0.1:"):
                problems.append("a port is published beyond 127.0.0.1")
        environment = service.get("environment") or {}
        if environment.get("PASTSEARCH_MODE") != "shared":
            problems.append("PASTSEARCH_MODE is not shared")
        if environment.get("PASTSEARCH_WORKER_ENABLED") != "false":
            problems.append('PASTSEARCH_WORKER_ENABLED is not "false"')
        for name in environment:
            if not _known_env_name(name):
                problems.append(f"environment {name} is not a Config field")
        targets = {}
        for entry in service.get("volumes") or []:
            source, target = _volume_target(entry)
            targets[target] = source
            if source.startswith((".", "/")) and not (deploy / source).exists():
                problems.append(f"the bind-mounted {source} does not exist")
        for target in ("/data", "/ledger"):
            if targets.get(target) not in named:
                problems.append(f"{target} is not a named volume")
        build = service.get("build") or {}
        context = deploy / str(build.get("context", "."))
        if not (context / str(build.get("dockerfile", "Dockerfile"))).is_file():
            problems.append("build.dockerfile does not exist relative to build.context")
        if service.get("read_only") is not True:
            problems.append("read_only is not true")
        if service.get("privileged"):
            problems.append("the service is privileged")
        for env_file in service.get("env_file") or []:
            if str(env_file) != ".env":
                problems.append(f"unexpected env_file {env_file}")
    return problems


def test_the_compose_file_follows_every_rule() -> None:
    assert compose_problems(COMPOSE.read_text(encoding="utf-8")) == []


def test_the_compose_settings_load_and_refuse_to_start_without_a_token() -> None:
    doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    (service,) = doc["services"].values()
    env = {str(k): str(v) for k, v in service["environment"].items()}
    env[CONFIG_ENV] = str(CONFIG_EXAMPLE)  # the file the compose file mounts at that path
    cfg = load_config(env=env)
    assert cfg.mode == "shared"
    assert cfg.worker_enabled is False
    assert cfg.asks_retention_days == 0
    assert cfg.bind_port == 8000
    assert cfg.ledger_path.as_posix() == "/ledger/ledger.db"
    assert modes.check_startup(cfg, False) == [modes.PUBLIC_BIND_PROBLEM]
    assert modes.check_startup(cfg, True) == []


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        ("name: pastsearch\nservices:", "name: [unclosed\nservices:", "not valid YAML"),
        ('"127.0.0.1:8000:8000"', '"8000:8000"', "a port is published beyond 127.0.0.1"),
        ("PASTSEARCH_MODE: shared", "PASTSEARCH_MODE: local", "PASTSEARCH_MODE is not shared"),
        ('WORKER_ENABLED: "false"', 'WORKER_ENABLED: "true"', "PASTSEARCH_WORKER_ENABLED is not"),
        (
            "PASTSEARCH_LEDGER_PATH:",
            "PASTSEARCH_LEDGER_FILE:",
            "environment PASTSEARCH_LEDGER_FILE",
        ),
        ("- pastsearch-data:/data", "- ./data:/data", "/data is not a named volume"),
        ("- pastsearch-ledger:/ledger", "- /srv/ledger:/ledger", "/ledger is not a named volume"),
        ("dockerfile: deploy/Dockerfile", "dockerfile: Dockerfile", "build.dockerfile does not"),
        ("./config.example.yaml:", "./missing.yaml:", "the bind-mounted ./missing.yaml"),
        ("read_only: true", "read_only: false", "read_only is not true"),
        ("read_only: true", "read_only: true\n    privileged: true", "the service is privileged"),
        (
            "volumes:\n  pastsearch-data:",
            "  other:\n    image: x\nvolumes:\n  pastsearch-data:",
            "not exactly one service",
        ),
    ],
)
def test_each_compose_rule_catches_a_broken_copy(old: str, new: str, problem: str) -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    assert old in text
    problems = compose_problems(text.replace(old, new, 1))
    assert any(p.startswith(problem) for p in problems), problems


# ---------------------------------------------------------------- .env.example


def env_example_problems(text: str) -> list[str]:
    """Lines of the example environment file that are not ``NAME=`` with an allowed name."""
    allowed = {TOKEN_ENV, LEDGER_KEY_ENV, "PASTSEARCH_CONTACT"}
    problems: list[str] = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, sep, value = line.partition("=")
        if not sep or value != "":
            problems.append(f"{name.strip()} is not empty")
        elif name not in allowed:
            problems.append(f"{name} is not an allowed name")
    return problems


def test_the_env_example_has_only_empty_allowed_names() -> None:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert env_example_problems(text) == []
    names = {line.split("=")[0] for line in text.splitlines() if line and not line.startswith("#")}
    assert names == {TOKEN_ENV, "PASTSEARCH_CONTACT", LEDGER_KEY_ENV}
    assert _known_env_name("PASTSEARCH_CONTACT")


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        (
            "PASTSEARCH_TOKEN=\n",
            "PASTSEARCH_TOKEN=" + "x" * 40 + "\n",
            "PASTSEARCH_TOKEN is not empty",
        ),
        ("PASTSEARCH_CONTACT=\n", "PASTSEARCH_MODE=\n", "PASTSEARCH_MODE is not an allowed"),
    ],
)
def test_each_env_example_rule_catches_a_broken_copy(old: str, new: str, problem: str) -> None:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert old in text
    assert problem in " ".join(env_example_problems(text.replace(old, new, 1)))


# ---------------------------------------------------------- config.example.yaml

_COMMENTED_KEY = re.compile(r"^#\s*([a-z_][a-z0-9_]*):(\s|$)")


def config_example_problems(text: str, tmp_path: Path) -> list[str]:
    """What is wrong with an example configuration ``text`` (written under ``tmp_path``)."""
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    problems: list[str] = []
    try:
        cfg = load_config(path, env={})
    except ValueError as exc:
        return [f"does not load: {exc}"]
    if cfg.mode != "shared":
        problems.append("mode is not shared")
    if cfg.worker_enabled:
        problems.append("the worker is on")
    if cfg.asks_retention_days != 0:
        problems.append("asks_retention_days is not 0")
    for lane, switch in (
        ("arquivo", "enable_arquivo"),
        ("hn", "enable_hn"),
        ("commoncrawl", "enable_commoncrawl"),
    ):
        if not getattr(cfg, switch) and cfg.daily_lane_requests[lane] != 0:
            problems.append(f"the {lane} lane is off but has a daily allowance")
    for line in text.splitlines():
        match = _COMMENTED_KEY.match(line.strip())
        if match and match.group(1) not in MERGE_FIELDS:
            problems.append(f"commented key {match.group(1)} is not a merge field")
    return problems


def test_the_config_example_loads_with_shared_mode_no_worker_and_no_kept_questions(
    tmp_path: Path,
) -> None:
    text = CONFIG_EXAMPLE.read_text(encoding="utf-8")
    assert config_example_problems(text, tmp_path) == []
    commented = {
        m.group(1) for line in text.splitlines() if (m := _COMMENTED_KEY.match(line.strip()))
    }
    assert commented == MERGE_FIELDS  # all ten, ready for the merge to uncomment
    cfg = load_config(CONFIG_EXAMPLE, env={})
    assert set(cfg.daily_lane_requests) == set(DAILY_LANE_NAMES)  # every lane named, none unknown
    assert cfg.daily_lane_requests["hn"] == 0 and cfg.enable_hn is False


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        ("mode: shared", "mode: local", "mode is not shared"),
        ("hn: 0,", "hn: 500,", "the hn lane is off but has a daily allowance"),
        ("ia_items: 100}", "ia_items: 100, delicious: 5}", "does not load"),
        ("worker_enabled: false", "worker_enabled: true", "the worker is on"),
        ("asks_retention_days: 0", "asks_retention_days: 30", "asks_retention_days is not 0"),
        ("# api_queue_max: 32", "# api_queue_size: 32", "commented key api_queue_size"),
        ("per_answer_cap: 6", "per_answer_cap: 6\nno_such_key: 1", "does not load"),
    ],
)
def test_each_config_example_rule_catches_a_broken_copy(
    tmp_path: Path, old: str, new: str, problem: str
) -> None:
    text = CONFIG_EXAMPLE.read_text(encoding="utf-8")
    assert old in text
    problems = config_example_problems(text.replace(old, new, 1), tmp_path)
    assert any(p.startswith(problem) for p in problems), problems


def test_no_deploy_file_holds_a_secret_value_or_a_personal_detail() -> None:
    for path in (DOCKERFILE, COMPOSE, ENV_EXAMPLE, CONFIG_EXAMPLE):
        text = path.read_text(encoding="utf-8")
        assert "—" not in text  # plain prose: no em dash
        for line in text.splitlines():
            if line.startswith((TOKEN_ENV, LEDGER_KEY_ENV)):
                assert line.endswith("=")
        for match in re.finditer(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", text):
            assert match.group(0).endswith((".invalid", "example.com", "example.org"))
