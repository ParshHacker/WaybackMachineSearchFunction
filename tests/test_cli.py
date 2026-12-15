"""Tests for the M0 command line: --version and config."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from pastsearch import __version__
from pastsearch.cli import main
from pastsearch.config import DEFAULT_PLANS, PACKAGED_SOURCES_PATH


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        main(["--version"])
    assert stop.value.code == 0
    assert capsys.readouterr().out.strip() == f"pastsearch {__version__}"


def test_no_command_prints_help_and_fails(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    assert "config" in capsys.readouterr().err


def test_config_prints_the_effective_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "offline"
    path = tmp_path / "pastsearch.yaml"
    path.write_text(f"archive_root: {root.as_posix()}\ncdx_per_minute: 12\n", encoding="utf-8")
    monkeypatch.setenv("PASTSEARCH_TOOL_FETCH_PER_SECOND", "1.5")
    assert main(["--config", str(path), "config"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["archive_root"] == root.as_posix()
    assert data["warc_root"] == (root / "warc").as_posix()
    assert data["db_path"] == (root / "pastsearch" / "pastsearch.db").as_posix()
    assert data["cdx_per_minute"] == 12.0  # from the file
    assert data["tool_fetch_per_second"] == 1.5  # the environment wins over the file
    assert data["per_answer_cap"] == 6  # the default
    assert data["contact_is_placeholder"] is True
    assert data["user_agent"] == f"pastsearch/{__version__} (+contact-not-set@example.invalid)"
    assert "pinterest.*" in data["deny_hosts"]
    assert not root.exists()  # printing the configuration creates nothing


def test_config_prints_paths_in_lists_and_the_new_derived_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first, second = tmp_path / "bulk one", tmp_path / "bulk-two"
    monkeypatch.setenv("PASTSEARCH_ARCHIVE_ROOT", str(tmp_path / "offline"))
    monkeypatch.setenv("PASTSEARCH_EXTERNAL_WARC_ROOTS", os.pathsep.join(map(str, (first, second))))
    monkeypatch.setenv("PASTSEARCH_TOKEN", "t" * 40)
    monkeypatch.setenv("PASTSEARCH_LEDGER_KEY", "k" * 40)
    assert main(["config"]) == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["external_warc_roots"] == [first.as_posix(), second.as_posix()]
    assert data["ledger_path"] == (tmp_path / "offline" / "pastsearch" / "ledger.db").as_posix()
    assert data["keys_db_path"] == (tmp_path / "offline" / "pastsearch" / "keys.db").as_posix()
    assert data["sources_path"] is None
    assert data["sources_file"] == PACKAGED_SOURCES_PATH.as_posix()
    assert data["bind_is_loopback"] is True and data["mode"] == "shared"
    assert data["plans"]["anonymous"] == dict(DEFAULT_PLANS["anonymous"])
    assert "t" * 40 not in out and "k" * 40 not in out  # secrets never reach the output


def test_a_bad_configuration_is_reported_not_raised(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("no_such_setting: 1\n", encoding="utf-8")
    assert main(["--config", str(path), "config"]) == 2
    assert "no_such_setting" in capsys.readouterr().err
    assert main(["--config", str(tmp_path / "missing.yaml"), "config"]) == 2
    assert "configuration error" in capsys.readouterr().err
