"""Helpers for the sources tests: a writer that collects rows, and the 20 evidence keys."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

# The 20 keys of an evidence row (contract 4.1), written out literally on purpose.
EVIDENCE_KEYS: tuple[str, ...] = (
    "url",
    "urlkey_guess",
    "urlkey",
    "capture_ts",
    "digest",
    "resolved",
    "canonicaliser",
    "evidence_date",
    "evidence_year",
    "evidence_basis",
    "label",
    "label_kind",
    "count",
    "title",
    "description",
    "source_id",
    "source_item",
    "licence",
    "input_sha256",
    "extractor_version",
)


class CollectingWriter:
    """A stand-in for the evidence writer: records each call and the rows it read."""

    def __init__(self, files: list[str] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.files = files if files is not None else ["evidence/stand-in.parquet"]

    def __call__(
        self, rows: Iterable[dict[str, Any]], data_root: Path, source_id: str, input_sha256: str
    ) -> list[str]:
        self.calls.append(
            {
                "rows": list(rows),
                "data_root": data_root,
                "source_id": source_id,
                "input_sha256": input_sha256,
            }
        )
        return list(self.files)

    @property
    def rows(self) -> list[dict[str, Any]]:
        """Rows of the only call; fails when the writer was called other than once."""
        assert len(self.calls) == 1, f"writer called {len(self.calls)} times"
        return self.calls[0]["rows"]


def never_excluded(url: str, ts: object) -> bool:
    """An is_excluded that excludes nothing."""
    return False


class NoSocket:
    """A socket.socket replacement whose constructor raises."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("a socket was opened")
