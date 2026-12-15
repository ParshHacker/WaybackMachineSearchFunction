"""Tests for the M0 command line: --version and config."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pastsearch import __version__
from pastsearch.cli import main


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


def test_a_bad_configuration_is_reported_not_raised(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("no_such_setting: 1\n", encoding="utf-8")
    assert main(["--config", str(path), "config"]) == 2
    assert "no_such_setting" in capsys.readouterr().err
    assert main(["--config", str(tmp_path / "missing.yaml"), "config"]) == 2
    assert "configuration error" in capsys.readouterr().err
