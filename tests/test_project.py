"""Project-wide guards: the deployment target is Python 3.12, wherever the tests run."""

from __future__ import annotations

import ast
import importlib
import tomllib
from pathlib import Path

import pytest

import pastsearch

ROOT = Path(__file__).resolve().parent.parent
SOURCES = sorted((ROOT / "pastsearch").glob("*.py")) + sorted((ROOT / "tests").rglob("*.py"))


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_every_file_parses_with_the_python_312_grammar(path: Path) -> None:
    # Catches syntax newer than the target (PEP 758 bare except lists, t-strings, ...).
    ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=(3, 12))


@pytest.mark.parametrize(
    "module", sorted(p.stem for p in (ROOT / "pastsearch").glob("*.py") if p.stem != "__init__")
)
def test_every_module_imports(module: str) -> None:
    importlib.import_module(f"pastsearch.{module}")


def test_pyproject_targets_python_312_and_reads_the_package_version() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["requires-python"] == ">=3.12"
    assert project["tool"]["ruff"]["target-version"] == "py312"
    assert project["tool"]["setuptools"]["dynamic"]["version"] == {"attr": "pastsearch.__version__"}
    assert project["project"]["scripts"]["pastsearch"] == "pastsearch.cli:main"
    assert pastsearch.__version__
