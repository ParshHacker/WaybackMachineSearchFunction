"""App.profiles, App.profile, App.llm and App.verifier: the model side of the container.

No model server is ever asked: building a client sends nothing, and the App's
own transport records that the archive side sent nothing either.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from pastsearch.ai.llm import LLM, ProfileRefused
from pastsearch.ai.profile import PACKAGED_PROFILES, Profile
from pastsearch.ai.verify import LLMJudgeBackend, MiniCheckBackend, Verifier
from pastsearch.app import App
from pastsearch.config import Config
from tests.ai_profile_helpers import edited, librarian_data
from tests.helpers import FakeClock, FakeServer

LIBRARIAN = "local-16gb-qwen3.5-9b"
VERIFIER = "verifier-minicheck"


def open_app(cfg: Config, clock: FakeClock) -> tuple[App, FakeServer]:
    server = FakeServer(clock)
    app = App(cfg, httpx.MockTransport(server), clock=clock, sleep=clock.sleep, wall_clock=clock)
    return app, server


def write_profiles(folder: Path, *profiles: dict[str, Any]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for data in profiles:
        text = yaml.safe_dump(data, sort_keys=False)
        (folder / f"{data['profile_id']}.yaml").write_text(text, encoding="utf-8")
    return folder


def test_profiles_are_the_packaged_examples_read_once(cfg: Config, clock: FakeClock) -> None:
    app, server = open_app(cfg, clock)
    with app:
        profiles = app.profiles()
        assert sorted(profiles) == sorted(path.stem for path in PACKAGED_PROFILES.glob("*.yaml"))
        assert all(isinstance(profile, Profile) for profile in profiles.values())
        assert app.profiles() is profiles  # kept, not read again
        with pytest.raises(TypeError):
            profiles["another"] = profiles[LIBRARIAN]  # type: ignore[index]
    assert server.calls == 0


def test_profiles_come_from_the_configured_folder(
    cfg: Config, clock: FakeClock, tmp_path: Path
) -> None:
    folder = write_profiles(tmp_path / "profiles", librarian_data())
    app, _ = open_app(replace(cfg, profiles_dir=folder), clock)
    with app:
        assert list(app.profiles()) == ["test-librarian"]
        assert app.profile().profile_id == "test-librarian"  # the only one needs no name
        assert app.verifier() is None  # it names no verifier profile


def test_a_refused_profile_folder_is_read_again_next_time(
    cfg: Config, clock: FakeClock, tmp_path: Path
) -> None:
    folder = tmp_path / "profiles"
    app, _ = open_app(replace(cfg, profiles_dir=folder), clock)
    with app:
        with pytest.raises(ValueError, match="does not exist"):
            app.profiles()
        write_profiles(folder, librarian_data())
        assert list(app.profiles()) == ["test-librarian"]


def test_profile_picks_the_named_the_default_or_the_only_one(cfg: Config, clock: FakeClock) -> None:
    app, _ = open_app(cfg, clock)
    with app:
        assert app.profile(LIBRARIAN).profile_id == LIBRARIAN
        with pytest.raises(ValueError, match="no profile was named") as refused:
            app.profile()  # four packaged profiles and no default
        assert LIBRARIAN in str(refused.value)
        for bad in ("no-such-profile", "", 7):
            with pytest.raises(ValueError, match="unknown profile"):
                app.profile(bad)  # type: ignore[arg-type]
    app, _ = open_app(replace(cfg, default_profile_id=LIBRARIAN), clock)
    with app:
        assert app.profile().profile_id == LIBRARIAN
        assert app.profile(VERIFIER).profile_id == VERIFIER  # a name wins over the default
    app, _ = open_app(replace(cfg, default_profile_id="no-such-profile"), clock)
    with app, pytest.raises(ValueError, match="unknown profile"):
        app.profile()


def test_llm_is_one_client_per_profile_closed_with_the_app(cfg: Config, clock: FakeClock) -> None:
    app, server = open_app(replace(cfg, default_profile_id=LIBRARIAN), clock)
    with app:
        client = app.llm()
        assert isinstance(client, LLM) and client._profile.profile_id == LIBRARIAN
        assert app.llm(LIBRARIAN) is client
        other = app.llm("local-24gb-qwen3.8-27b")
        assert other is not client
        assert not client._client.is_closed
    assert client._client.is_closed and other._client.is_closed
    assert server.calls == 0  # building a client sends nothing
    with pytest.raises(RuntimeError, match="closed"):
        app.llm()


def test_llm_refuses_a_profile_that_does_not_fit_the_mode(cfg: Config, clock: FakeClock) -> None:
    app, _ = open_app(cfg, clock)
    with app:
        with pytest.raises(ProfileRefused) as refused:
            app.llm("remote-example")
        assert "remote_in_shared_mode" in [problem.code for problem in refused.value.problems]
        with pytest.raises(ValueError, match="base_url"):
            app.llm(VERIFIER)  # a MiniCheck profile has no model server
        with pytest.raises(ValueError, match="unknown profile"):
            app.llm("no-such-profile")
        assert app._llms == {}  # nothing was built, so nothing is left to close


def test_llm_uses_the_configured_mode(
    cfg: Config, clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A remote profile with every opt-in set fits local mode and is refused in shared mode.
    from tests.ai_profile_helpers import remote_data

    monkeypatch.setenv(remote_data()["endpoint"]["api_key_env"], "test-value-not-a-real-key")
    folder = write_profiles(tmp_path / "profiles", remote_data())
    shared, _ = open_app(replace(cfg, profiles_dir=folder), clock)
    with shared, pytest.raises(ProfileRefused):
        shared.llm()
    local, _ = open_app(replace(cfg, profiles_dir=folder, mode="local"), clock)
    with local:
        assert local.llm()._profile.profile_id == "test-remote"


def test_verifier_is_the_one_the_librarian_profile_names(cfg: Config, clock: FakeClock) -> None:
    app, server = open_app(
        replace(
            cfg,
            default_profile_id=LIBRARIAN,
            verify_supported_threshold=0.8,
            verify_partial_threshold=0.4,
        ),
        clock,
    )
    with app:
        verifier = app.verifier()
        assert isinstance(verifier, Verifier) and isinstance(verifier.backend, MiniCheckBackend)
        assert (verifier.supported, verifier.partial) == (0.8, 0.4)
        assert verifier.backend.model_name == app.profile(VERIFIER).weights.repo
        assert verifier.backend._loaded is None  # no model was loaded
        assert app.verifier(VERIFIER) is None  # the verifier profile names no verifier
        assert app._llms == {}  # MiniCheck needs no model server, and nothing was loaded
    assert server.calls == 0


def test_a_model_endpoint_verifier_gets_its_client_from_the_app(
    cfg: Config, clock: FakeClock, tmp_path: Path
) -> None:
    judge = edited(librarian_data(), {"profile_id": "test-judge", "role": "verifier"})
    librarian = edited(librarian_data(), {"citation.verifier_profile_id": "test-judge"})
    folder = write_profiles(tmp_path / "profiles", judge, librarian)
    app, server = open_app(replace(cfg, profiles_dir=folder), clock)
    with app:
        verifier = app.verifier("test-librarian")
        assert isinstance(verifier, Verifier) and isinstance(verifier.backend, LLMJudgeBackend)
        client = app.llm("test-judge")
        assert verifier.backend.llm is client  # the App's own client, closed with the App
    assert client._client.is_closed and server.calls == 0
