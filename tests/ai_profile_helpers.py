"""Builders for the ai-profile-llm tests: small valid profile mappings and dotted-path edits of them."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from pastsearch.ai.profile import Profile, parse_profile

DELETE = object()
"""A value for ``edited`` that removes the key instead of setting it."""


def librarian_data() -> dict[str, Any]:
    """A valid local librarian, as YAML-shaped data, with no check_fit problem in either mode.

    Its window (32768) leaves 4576 tokens over evidence (20000), reasoning
    (4096), output (2048) and the prefix reserve (2048).
    """
    return {
        "profile_version": 1,
        "profile_id": "test-librarian",
        "family": "example",
        "served_model_name": "example/model-small",
        "location": "local",
        "endpoint": {"base_url": "http://localhost:8000/v1"},
        "context": {
            "window_configured": 32768,
            "evidence_budget_tokens": 20000,
            "max_output_tokens": 2048,
            "reasoning_reserve_tokens": 4096,
        },
    }


def remote_data() -> dict[str, Any]:
    """A remote librarian with every opt-in set: no problem in local mode, one in shared mode."""
    data = librarian_data()
    data["profile_id"] = "test-remote"
    data["location"] = "remote"
    data["endpoint"] = {
        "base_url": "https://api.example.com/v1",
        "api_key_env": "PASTSEARCH_TEST_REMOTE_KEY",
    }
    data["remote"] = {
        "allow_remote_evidence": True,
        "provider": "example provider",
        "provider_terms_checked_on": "2026-12-01",
        "provider_no_retention": True,
    }
    return data


def edited(data: Mapping[str, Any], changes: Mapping[str, Any]) -> dict[str, Any]:
    """A deep copy of ``data`` with each dotted path in ``changes`` set (or removed with DELETE)."""
    out = copy.deepcopy(dict(data))
    for path, value in changes.items():
        *parents, last = path.split(".")
        node = out
        for name in parents:
            node = node.setdefault(name, {})
        if value is DELETE:
            node.pop(last, None)
        else:
            node[last] = copy.deepcopy(value)
    return out


def make(
    changes: Mapping[str, Any] | None = None, base: Mapping[str, Any] | None = None
) -> Profile:
    """``parse_profile`` of ``base`` (default: ``librarian_data()``) after ``changes``."""
    return parse_profile(edited(base if base is not None else librarian_data(), changes or {}))
