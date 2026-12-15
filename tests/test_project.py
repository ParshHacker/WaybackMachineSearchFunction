"""Project-wide guards: the deployment target is Python 3.12, wherever the tests run."""

from __future__ import annotations

import ast
import fnmatch
import importlib
import importlib.util
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import pastsearch

ROOT = Path(__file__).resolve().parent.parent
SOURCES = sorted((ROOT / "pastsearch").glob("*.py")) + sorted((ROOT / "tests").rglob("*.py"))


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_every_file_parses_with_the_python_312_grammar(path: Path) -> None:
    # Best effort only: feature_version rejects some newer syntax (PEP 758 bare
    # except lists, t-strings) but accepts other 3.15 forms such as ``lazy import``.
    # The ruff check below is the real guard.
    ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=(3, 12))


def _py312_syntax_errors(*paths: Path) -> list[str]:
    """ruff's invalid-syntax findings for Python 3.12 (ruff knows every newer grammar)."""
    done = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--no-cache", "--isolated",
         "--target-version", "py312", "--select", "E9", "--output-format", "concise",
         *map(str, paths)],
        capture_output=True, text=True, encoding="utf-8", check=False,
    )  # fmt: skip
    return [line for line in done.stdout.splitlines() if "invalid-syntax" in line]


needs_ruff = pytest.mark.skipif(
    importlib.util.find_spec("ruff") is None, reason="ruff is not installed"
)


@needs_ruff
def test_the_py312_guard_catches_syntax_the_ast_check_lets_through(tmp_path: Path) -> None:
    newer = tmp_path / "newer.py"
    newer.write_text("lazy import json\nflat = [*xs for xs in [[1], [2]]]\n", encoding="utf-8")
    ast.parse(newer.read_text(encoding="utf-8"), feature_version=(3, 12))  # accepted here...
    assert len(_py312_syntax_errors(newer)) == 2  # ...refused by the real guard


@needs_ruff
def test_no_file_uses_syntax_newer_than_python_312() -> None:
    assert _py312_syntax_errors(ROOT / "pastsearch", ROOT / "tests") == []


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


def _built_package_files() -> list[Path]:
    """The files a built wheel holds, by pyproject's own rules.

    Every ``.py`` file of each package that ``packages.find`` includes, plus the
    files its ``package-data`` globs name. This mirrors setuptools offline,
    because the dev venv has no build backend installed.
    """
    setuptools = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"][
        "setuptools"
    ]
    include = setuptools["packages"]["find"]["include"]
    package_data = setuptools.get("package-data", {})
    files: list[Path] = []
    for init in sorted((ROOT / "pastsearch").rglob("__init__.py")):
        folder = init.parent
        name = ".".join(folder.relative_to(ROOT).parts)
        if not any(fnmatch.fnmatchcase(name, pattern) for pattern in include):
            continue
        files.extend(sorted(folder.glob("*.py")))
        for pattern in [*package_data.get(name, []), *package_data.get("*", [])]:
            files.extend(sorted(folder.glob(pattern)))
    return files


def test_every_data_file_in_the_package_is_declared_package_data() -> None:
    built = set(_built_package_files())
    shipped = {
        path
        for path in (ROOT / "pastsearch").rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    assert ROOT / "pastsearch" / "data" / "sources.json" in shipped
    assert shipped - built == set()


def test_the_packaged_manifest_loads_from_an_installed_copy(tmp_path: Path) -> None:
    site = tmp_path / "site"
    for path in _built_package_files():
        target = site / path.relative_to(ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    code = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from importlib import resources\n"
        "import pastsearch.licences as licences\n"
        "assert licences.__file__.startswith(sys.argv[1]), licences.__file__\n"
        "data = resources.files('pastsearch.data').joinpath('sources.json')\n"
        "assert str(data).startswith(sys.argv[1]), str(data)\n"
        "print(sorted(licences.load_sources()))\n"
    )
    # -I: no current folder, PYTHONPATH or user site, so only the copy can be imported.
    done = subprocess.run(
        [sys.executable, "-I", "-c", code, str(site)],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", check=False,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    from pastsearch.licences import load_sources

    assert done.stdout.strip() == str(sorted(load_sources()))


# Top-level import name -> distribution name, where they differ.
_DISTRIBUTION_OF = {"yaml": "pyyaml"}


def _third_party_imports() -> set[str]:
    names: set[str] = set()
    for path in sorted((ROOT / "pastsearch").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
    return {
        name for name in names
        if name != "pastsearch" and name not in sys.stdlib_module_names
    }  # fmt: skip


def test_every_third_party_import_is_a_declared_dependency() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared = {
        re.split(r"[<>=!~\[; ]", requirement, maxsplit=1)[0].lower()
        for requirement in project["project"]["dependencies"]
    }
    imported = {_DISTRIBUTION_OF.get(name, name).lower() for name in _third_party_imports()}
    assert {"lxml", "idna", "httpx"} <= imported
    assert imported - declared == set()
