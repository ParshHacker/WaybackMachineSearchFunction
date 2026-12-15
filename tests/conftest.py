"""Shared fixtures. Every test runs offline and writes only under pytest's tmp_path.

The plain classes these fixtures use (FakeClock, FakeServer) are in tests/helpers.py.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from pastsearch.config import Config
from pastsearch.net import Net
from pastsearch.store import Store
from tests.helpers import FakeClock, FakeServer, Responder

MakeNet = Callable[..., tuple[Net, FakeServer]]


_PROXY_VARIABLES = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"})


@pytest.fixture(autouse=True)
def _no_pastsearch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the operator's own PASTSEARCH_* and proxy variables out of every test."""
    for name in list(os.environ):
        if name.upper().startswith("PASTSEARCH_") or name.upper() in _PROXY_VARIABLES:
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    """A default configuration whose every path lies under this test's tmp_path."""
    return Config(archive_root=tmp_path / "archive", models_root=tmp_path / "models")


@pytest.fixture
def clock() -> FakeClock:
    """A fake clock starting at helpers.T0; ``sleep`` moves it, nothing really sleeps."""
    return FakeClock()


@pytest.fixture
def store(cfg: Config, clock: FakeClock) -> Iterator[Store]:
    """A Store under tmp_path whose day (WARC files, budgets, cache ages) follows ``clock``."""
    s = Store(cfg, clock=clock)
    yield s
    s.close()


@pytest.fixture
def make_net(cfg: Config, clock: FakeClock) -> Iterator[MakeNet]:
    """A factory: ``make_net(respond=None, **config_overrides) -> (Net, FakeServer)``.

    The Net sends to an httpx.MockTransport around a FakeServer that calls
    ``respond`` (default: 200 "ok"), and uses the fake ``clock`` for its buckets,
    holds and uplink probes. Every Net made is closed after the test.
    """
    nets: list[Net] = []

    def make(respond: Responder | None = None, **overrides: object) -> tuple[Net, FakeServer]:
        server = FakeServer(clock, respond)
        config = replace(cfg, **overrides) if overrides else cfg  # type: ignore[arg-type]
        net = Net(config, transport=httpx.MockTransport(server), clock=clock, sleep=clock.sleep)
        nets.append(net)
        return net, server

    yield make
    for net in nets:
        net.close()
