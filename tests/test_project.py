"""Project-wide guards.

The deployment target is Python 3.12, wherever the tests run. Every request to
an outside service goes through the one ``pastsearch.net.Net`` that ``App``
builds: no module but net.py passes ``uncapped``, builds a second ``Net`` or
brings in a second HTTP stack. Each guard scans ``pastsearch/**/*.py`` and is
shown to fail on a planted file.
"""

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
from collections.abc import Iterator
from pathlib import Path

import pytest

import pastsearch

ROOT = Path(__file__).resolve().parent.parent
SOURCES = sorted((ROOT / "pastsearch").rglob("*.py")) + sorted((ROOT / "tests").rglob("*.py"))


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


def _module_name(path: Path) -> str:
    """``pastsearch/lanes/local.py`` -> ``pastsearch.lanes.local``; a package's ``__init__`` -> its name."""
    parts = path.relative_to(ROOT).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


MODULES = sorted(_module_name(path) for path in (ROOT / "pastsearch").rglob("*.py"))


def test_the_module_list_covers_subpackages() -> None:
    assert _module_name(ROOT / "pastsearch" / "__init__.py") == "pastsearch"
    assert _module_name(ROOT / "pastsearch" / "lanes" / "local.py") == "pastsearch.lanes.local"
    assert "pastsearch.net" in MODULES and "pastsearch" in MODULES
    # Every module of every subpackage is on the list (pastsearch.<sub>.<module>).
    for sub in ("ai", "eval", "lanes", "openexport", "sources", "topicindex"):
        assert f"pastsearch.{sub}" in MODULES
        for path in (ROOT / "pastsearch" / sub).glob("*.py"):
            if path.name != "__init__.py":
                assert f"pastsearch.{sub}.{path.stem}" in MODULES
    for name in ("pastsearch.ai.verify", "pastsearch.eval.run", "pastsearch.topicindex.export"):
        assert name in MODULES


@pytest.mark.parametrize("module", MODULES)
def test_every_module_imports(module: str) -> None:
    importlib.import_module(module)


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


# Optional libraries (an extra other than "dev") may be imported by these functions only,
# inside the function, so that importing pastsearch never needs them:
# (file, enclosing function, top-level import name).
OPTIONAL_IMPORTS_ALLOWED = frozenset(
    {
        ("pastsearch/ai/verify.py", "_load", "torch"),
        ("pastsearch/ai/verify.py", "_load", "transformers"),
    }
)


def _third_party_import_sites(root: Path) -> set[tuple[str, str | None, str]]:
    """(file, innermost enclosing function or None, top-level name) of each third-party import.

    Walks ``root/pastsearch/**/*.py``, every subpackage included.
    """
    sites: set[tuple[str, str | None, str]] = set()

    def visit(node: ast.AST, name: str, function: str | None) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        found: list[str] = []
        if isinstance(node, ast.Import):
            found = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found = [node.module.split(".")[0]]
        for top in found:
            if top != "pastsearch" and top not in sys.stdlib_module_names:
                sites.add((name, function, top))
        for child in ast.iter_child_nodes(node):
            visit(child, name, function)

    for name, tree in _package_trees(root):
        visit(tree, name, None)
    return sites


def _third_party_imports() -> set[str]:
    return {top for _, _, top in _third_party_import_sites(ROOT)}


def _requirement_names(requirements: list[str]) -> set[str]:
    return {re.split(r"[<>=!~\[; ]", item, maxsplit=1)[0].lower() for item in requirements}


def _undeclared_imports(root: Path, declared: set[str], optional: set[str]) -> list[str]:
    """Each import of a library that is not a dependency, and each optional one out of place."""
    found: list[str] = []
    for name, function, top in sorted(
        _third_party_import_sites(root), key=lambda site: (site[0], site[1] or "", site[2])
    ):
        distribution = _DISTRIBUTION_OF.get(top, top).lower()
        if distribution in declared:
            continue
        if distribution in optional and (name, function, top) in OPTIONAL_IMPORTS_ALLOWED:
            continue
        found.append(f"{name}: imports {top}" + (f" in {function}" if function else ""))
    return found


def test_every_third_party_import_is_a_declared_dependency() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared = _requirement_names(project["project"]["dependencies"])
    # Libraries behind an optional extra may be imported too, but only lazily and only
    # by the functions in OPTIONAL_IMPORTS_ALLOWED.
    optional = set().union(
        *(
            _requirement_names(requirements)
            for extra, requirements in project["project"]["optional-dependencies"].items()
            if extra != "dev"
        )
    )
    imported = {_DISTRIBUTION_OF.get(name, name).lower() for name in _third_party_imports()}
    assert {"lxml", "idna", "httpx", "duckdb", "yaml"} <= _third_party_imports()
    assert imported - declared - optional == set()
    assert not optional & declared
    assert _undeclared_imports(ROOT, declared, optional) == []
    # The scan reaches every subpackage, and the allow-list names real imports only.
    files = {name for name, _, _ in _third_party_import_sites(ROOT)}
    for sub in ("ai", "eval", "topicindex", "sources", "openexport", "lanes"):
        assert any(name.startswith(f"pastsearch/{sub}/") for name in files), sub
    assert OPTIONAL_IMPORTS_ALLOWED <= _third_party_import_sites(ROOT)
    assert {top for _, _, top in OPTIONAL_IMPORTS_ALLOWED} <= optional


@pytest.mark.parametrize(
    ("planted", "problem"),
    [
        (
            {"pastsearch/eval/planted.py": "import numpy\n"},
            "pastsearch/eval/planted.py: imports numpy",
        ),
        (
            {"pastsearch/topicindex/planted.py": "def f():\n    import pandas\n"},
            "pastsearch/topicindex/planted.py: imports pandas in f",
        ),
        # An optional library at module level, or in a function that is not on the list.
        ({"pastsearch/ai/verify.py": "import torch\n"}, "pastsearch/ai/verify.py: imports torch"),
        (
            {"pastsearch/ai/packer.py": "def _load():\n    import transformers\n"},
            "pastsearch/ai/packer.py: imports transformers in _load",
        ),
        (
            {"pastsearch/ai/verify.py": "def other():\n    from torch import nn\n"},
            "pastsearch/ai/verify.py: imports torch in other",
        ),
    ],
)
def test_the_import_guard_catches_a_planted_file(
    tmp_path: Path, planted: dict[str, str], problem: str
) -> None:
    root = _plant(tmp_path, planted)
    assert _undeclared_imports(root, {"httpx"}, {"torch", "transformers"}) == [problem]


def test_the_import_guard_lets_through_what_is_allowed(tmp_path: Path) -> None:
    root = _plant(
        tmp_path,
        {
            "pastsearch/ai/verify.py": (
                "import httpx\nimport json\nfrom pastsearch import util\nfrom . import llm\n"
                "class B:\n    def _load(self):\n        import torch\n"
                "        from transformers import AutoTokenizer\n"
            ),
        },
    )
    assert _undeclared_imports(root, {"httpx"}, {"torch", "transformers"}) == []


def test_pyproject_declares_the_readme_the_licence_and_the_packaged_data() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["readme"] == "README.md"
    assert project["project"]["license"] == "Apache-2.0"
    assert project["project"]["license-files"] == ["LICENSE", "NOTICE"]
    for name in ("README.md", "LICENSE", "NOTICE"):
        assert (ROOT / name).is_file(), name
    # License expressions and license-files need setuptools 77 or later.
    (requirement,) = project["build-system"]["requires"]
    assert requirement.startswith("setuptools>=")
    assert int(requirement.removeprefix("setuptools>=").split(".")[0]) >= 77
    package_data = project["tool"]["setuptools"]["package-data"]
    assert package_data["pastsearch.ai"] == ["profiles/*.yaml"]
    assert package_data["pastsearch.topicindex"] == ["sql/*.sql"]
    built = {path.relative_to(ROOT).as_posix() for path in _built_package_files()}
    assert any(fnmatch.fnmatchcase(name, "pastsearch/ai/profiles/*.yaml") for name in built)
    assert any(fnmatch.fnmatchcase(name, "pastsearch/topicindex/sql/*.sql") for name in built)


def test_the_wayback_package_is_not_a_dependency() -> None:
    # BUILD2_NOTES decision 1: the EDGI ``wayback`` package sends through
    # ``requests``, outside Net; pastsearch talks to the Archive itself.
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared = {
        re.split(r"[<>=!~\[; ]", requirement, maxsplit=1)[0].lower()
        for requirement in project["project"]["dependencies"]
    }
    assert "wayback" not in declared
    assert "requests" not in declared


# ------------------------------------------------- one Net, one HTTP stack

NET_MODULE = "pastsearch/net.py"
NET_BUILDERS = frozenset({"pastsearch/net.py", "pastsearch/app.py"})
# eval/cassette.py only subclasses httpx.BaseTransport to record and replay a model server's
# answers for the evaluation harness; it builds no client and sends nothing by itself.
HTTPX_ALLOWED = frozenset(
    {
        "pastsearch/net.py",
        "pastsearch/app.py",
        "pastsearch/ai/llm.py",
        "pastsearch/eval/cassette.py",
    }
)
SECOND_STACKS = ("requests", "urllib.request", "http.client", "urllib3", "aiohttp", "wayback")


def _package_trees(root: Path) -> Iterator[tuple[str, ast.Module]]:
    """(path relative to ``root`` as posix text, parsed module) for ``root/pastsearch/**/*.py``."""
    for path in sorted((root / "pastsearch").rglob("*.py")):
        yield path.relative_to(root).as_posix(), ast.parse(path.read_text(encoding="utf-8"))


def _uncapped_uses(root: Path) -> list[str]:
    """Each place outside net.py that passes ``uncapped``: a keyword (any value) or the text."""
    found: list[str] = []
    for name, tree in _package_trees(root):
        if name == NET_MODULE:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "uncapped":
                found.append(f"{name}:{node.lineno}: uncapped= keyword")
            elif isinstance(node, ast.Constant) and node.value == "uncapped":
                found.append(f"{name}:{node.lineno}: the text 'uncapped'")
    return found


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _imports(tree: ast.Module) -> Iterator[tuple[ast.stmt, tuple[str, ...], bool]]:
    """(node, dotted names it brings in, whether it sits under ``if TYPE_CHECKING:``).

    ``from urllib import request`` brings in ``urllib`` and ``urllib.request``;
    relative imports (inside pastsearch) are left out.
    """

    def visit(node: ast.AST, typing_only: bool) -> Iterator[tuple[ast.stmt, tuple[str, ...], bool]]:
        if isinstance(node, ast.Import):
            yield node, tuple(alias.name for alias in node.names), typing_only
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = (node.module, *(f"{node.module}.{alias.name}" for alias in node.names))
            yield node, names, typing_only
        elif isinstance(node, ast.If) and _is_type_checking(node.test):
            for child in node.body:
                yield from visit(child, True)
            for child in node.orelse:
                yield from visit(child, typing_only)
        else:
            for child in ast.iter_child_nodes(node):
                yield from visit(child, typing_only)

    yield from visit(tree, False)


def _brings_in(names: tuple[str, ...], package: str) -> bool:
    return any(name == package or name.startswith(package + ".") for name in names)


def _second_http_stacks(root: Path) -> list[str]:
    """Each import of another HTTP client, and each ``httpx`` import outside the allow-list."""
    found: list[str] = []
    for name, tree in _package_trees(root):
        for node, names, typing_only in _imports(tree):
            for stack in SECOND_STACKS:
                if _brings_in(names, stack):
                    found.append(f"{name}:{node.lineno}: imports {stack}")
            if _brings_in(names, "httpx") and name not in HTTPX_ALLOWED and not typing_only:
                found.append(f"{name}:{node.lineno}: imports httpx")
    return found


def _net_builders(root: Path) -> list[str]:
    """Each call of ``Net(...)`` or ``<anything>.Net(...)`` outside net.py and app.py."""
    found: list[str] = []
    for name, tree in _package_trees(root):
        if name in NET_BUILDERS:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and (
                (isinstance(node.func, ast.Name) and node.func.id == "Net")
                or (isinstance(node.func, ast.Attribute) and node.func.attr == "Net")
            ):
                found.append(f"{name}:{node.lineno}: builds a Net")
    return found


def _plant(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def test_only_net_py_passes_uncapped() -> None:
    assert _uncapped_uses(ROOT) == []


@pytest.mark.parametrize(
    ("planted", "form"),
    [
        ("net.get(url, kind='cdx', uncapped=True)\n", "uncapped= keyword"),
        ("net.get(url, kind='cdx', uncapped=flag)\n", "uncapped= keyword"),
        ("net.get(url, kind='cdx', **{'uncapped': True})\n", "the text 'uncapped'"),
    ],
)
def test_the_uncapped_guard_catches_a_planted_file(tmp_path: Path, planted: str, form: str) -> None:
    root = _plant(
        tmp_path,
        {
            "pastsearch/net.py": (
                "def get(url, *, uncapped=False):\n    return get(url, uncapped=True)\n"
            ),
            "pastsearch/lanes/planted.py": planted,
        },
    )
    assert _uncapped_uses(root) == [f"pastsearch/lanes/planted.py:1: {form}"]


def test_no_module_brings_in_a_second_http_stack() -> None:
    assert _second_http_stacks(ROOT) == []


@pytest.mark.parametrize(
    "planted",
    [
        "import requests\n",
        "from requests.adapters import HTTPAdapter\n",
        "import urllib.request\n",
        "from urllib import request\n",
        "from urllib.request import urlopen\n",
        "import http.client\n",
        "from http import client\n",
        "import urllib3\n",
        "import aiohttp\n",
        "import wayback\n",
        "from wayback import WaybackClient\n",
        "import httpx\n",
        "from httpx import Client\n",
        "def f():\n    import httpx\n",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    pass\nelse:\n    import httpx\n",
    ],
)
def test_the_http_stack_guard_catches_a_planted_file(tmp_path: Path, planted: str) -> None:
    root = _plant(tmp_path, {"pastsearch/lanes/planted.py": planted})
    assert len(_second_http_stacks(root)) == 1


def test_the_http_stack_guard_lets_through_what_is_allowed(tmp_path: Path) -> None:
    root = _plant(
        tmp_path,
        {
            "pastsearch/net.py": "import httpx\n",
            "pastsearch/app.py": "from httpx import BaseTransport\n",
            "pastsearch/ai/llm.py": "import httpx\n",
            "pastsearch/lanes/typed.py": (
                "from typing import TYPE_CHECKING\n"
                "import typing\n"
                "if TYPE_CHECKING:\n    import httpx\n"
                "if typing.TYPE_CHECKING:\n    from httpx import Response\n"
            ),
            "pastsearch/parse.py": (
                "import urllib.parse\nfrom urllib.parse import urlsplit\n"
                "from http import HTTPStatus\nimport http.cookies\n"
                "from pastsearch import wayback\nfrom . import requests\n"
            ),
        },
    )
    assert _second_http_stacks(root) == []


def test_only_app_builds_a_net() -> None:
    assert _net_builders(ROOT) == []


@pytest.mark.parametrize(
    "planted",
    [
        "from pastsearch.net import Net\nnet = Net(cfg)\n",
        "import pastsearch.net as n\nnet = n.Net(cfg, transport=None)\n",
    ],
)
def test_the_one_net_guard_catches_a_planted_file(tmp_path: Path, planted: str) -> None:
    root = _plant(
        tmp_path,
        {
            "pastsearch/net.py": "class Net: ...\ndefault = Net()\n",
            "pastsearch/app.py": "from pastsearch.net import Net\nnet = Net(cfg)\n",
            "pastsearch/planted.py": planted,
            "pastsearch/typed.py": "from pastsearch.net import Net\ndef f(net: Net) -> Net: ...\n",
        },
    )
    assert _net_builders(root) == ["pastsearch/planted.py:2: builds a Net"]
