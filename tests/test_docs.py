"""Checks of the repository's documents: README.md, CONTRIBUTING.md, LICENSE, NOTICE and docs/.

The documents must stay truthful to the code: every ``pastsearch/...py`` path
they name exists, is a Track B module that arrives with this branch, or sits
on a line that marks it "being built" or "planned". They must hold no em or
en dash, LICENSE must be the unmodified Apache License 2.0 text, NOTICE must
carry its two fixed lines, and README must link to every page under docs/.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

from pastsearch import coverage

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"

DOC_PAGES: tuple[str, ...] = (
    "architecture.md",
    "adding-a-lane.md",
    "open-webui.md",
    "policy-prompt.md",
)
OWNED_FILES: tuple[str, ...] = (
    "README.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "NOTICE",
    *(f"docs/{name}" for name in DOC_PAGES),
)

# The Apache License 2.0 text as shipped by the opentelemetry-api wheel, after
# "\r\n" -> "\n" (the apache.org copy only adds one leading blank line).
LICENSE_SHA256 = "c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4"
LICENSE_LINES = 201

NOTICE_LINES: tuple[str, ...] = ("pastsearch", "Copyright 2026 The pastsearch authors")

# Built in code so that this file itself holds neither character.
FORBIDDEN_DASHES: tuple[str, ...] = (chr(0x2014), chr(0x2013))

# The Track B modules (design: TRACKB_CONTRACT section 17). Other owners build
# them in parallel, so a document may name one before its file exists here.
TRACKB_PATHS: frozenset[str] = frozenset(
    {
        "pastsearch/ai/__init__.py",
        "pastsearch/ai/profile.py",
        "pastsearch/ai/llm.py",
        "pastsearch/ai/packer.py",
        "pastsearch/ai/verify.py",
        "pastsearch/eval/__init__.py",
        "pastsearch/eval/gold.py",
        "pastsearch/eval/checks.py",
        "pastsearch/eval/metrics.py",
        "pastsearch/eval/cassette.py",
        "pastsearch/eval/run.py",
        "pastsearch/eval/report.py",
        "pastsearch/topicindex/__init__.py",
        "pastsearch/topicindex/schema.py",
        "pastsearch/topicindex/export.py",
        "pastsearch/topicindex/cdxj.py",
        "pastsearch/topicindex/census.py",
        "pastsearch/topicindex/extract_job.py",
        "pastsearch/sources/__init__.py",
        "pastsearch/sources/_common.py",
        "pastsearch/sources/dmoz.py",
        "pastsearch/sources/wikipedia.py",
        "pastsearch/quality.py",
        "pastsearch/priority.py",
        "pastsearch/linkout.py",
        "pastsearch/cite.py",
        "pastsearch/compare.py",
        "pastsearch/trailfile.py",
        "pastsearch/openexport/__init__.py",
        "pastsearch/openexport/detect.py",
        "pastsearch/openexport/signals.py",
        "pastsearch/openexport/cluster.py",
        "pastsearch/media_extract.py",
    }
)
STATUS_WORDS: tuple[str, ...] = ("being built", "planned")

_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])pastsearch/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+\.py\b")
_LINK_RE = re.compile(r"\]\(([^)\s]+)\)")


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def module_paths(text: str) -> list[tuple[int, str, str]]:
    """Every ``pastsearch/...py`` path in ``text`` as (line number, path, line)."""
    found: list[tuple[int, str, str]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        for match in _PATH_RE.finditer(line):
            found.append((number, match.group(0), line))
    return found


def path_problem(path: str, line: str, root: Path = ROOT) -> str | None:
    """None when ``path`` passes one of the three tests, else why it fails."""
    if (root / path).is_file():
        return None
    if path in TRACKB_PATHS:
        return None
    lowered = line.lower()
    if any(word in lowered for word in STATUS_WORDS):
        return None
    return f"{path} does not exist and its line is not marked being built or planned"


def markdown_docs() -> list[str]:
    """README.md and every page under docs/, as repository-relative names."""
    return ["README.md", *(f"docs/{p.name}" for p in sorted(DOCS.glob("*.md")))]


# ------------------------------------------------------------------ the files


@pytest.mark.parametrize("name", OWNED_FILES)
def test_every_document_exists_and_is_not_empty(name: str) -> None:
    path = ROOT / name
    assert path.is_file(), name
    assert path.read_text(encoding="utf-8").strip(), name


def test_docs_folder_holds_exactly_the_four_pages() -> None:
    assert sorted(p.name for p in DOCS.glob("*.md")) == sorted(DOC_PAGES)


@pytest.mark.parametrize("name", OWNED_FILES)
def test_no_document_holds_an_em_or_en_dash(name: str) -> None:
    text = _read(name)
    for dash in FORBIDDEN_DASHES:
        assert dash not in text, f"{name} holds U+{ord(dash):04X}"


def test_the_dash_check_catches_both_characters() -> None:
    sample = f"one {chr(0x2014)} two {chr(0x2013)} three"
    assert [dash for dash in FORBIDDEN_DASHES if dash in sample] == list(FORBIDDEN_DASHES)


# ------------------------------------------------------------------ LICENSE


def test_licence_is_the_apache_2_text_after_normalisation() -> None:
    raw = (ROOT / "LICENSE").read_bytes()
    normalised = raw.replace(b"\r\n", b"\n")
    assert hashlib.sha256(normalised).hexdigest() == LICENSE_SHA256
    assert normalised.count(b"\n") == LICENSE_LINES
    assert b"Apache License" in normalised and b"Version 2.0, January 2004" in normalised


def test_a_changed_licence_would_fail_the_hash() -> None:
    normalised = (ROOT / "LICENSE").read_bytes().replace(b"\r\n", b"\n")
    changed = normalised.replace(b"Version 2.0", b"Version 2.1", 1)
    assert hashlib.sha256(changed).hexdigest() != LICENSE_SHA256


# ------------------------------------------------------------------ NOTICE


def test_notice_holds_the_two_fixed_lines() -> None:
    lines = [line.strip() for line in _read("NOTICE").splitlines()]
    assert lines[: len(NOTICE_LINES)] == list(NOTICE_LINES)


def test_notice_points_to_the_licence_manifest() -> None:
    text = _read("NOTICE")
    assert "pastsearch/data/sources.json" in text
    assert (ROOT / "pastsearch" / "data" / "sources.json").is_file()
    assert "licence" in text.lower()


# ------------------------------------------------------------------ module paths


def test_documents_name_module_paths_at_all() -> None:
    names = {path for name in markdown_docs() for _, path, _ in module_paths(_read(name))}
    assert "pastsearch/net.py" in names
    assert "pastsearch/ai/packer.py" in names


@pytest.mark.parametrize("name", ["README.md", *(f"docs/{n}" for n in DOC_PAGES)])
def test_every_module_path_exists_is_track_b_or_is_marked(name: str) -> None:
    problems = [
        f"line {number}: {problem}"
        for number, path, line in module_paths(_read(name))
        if (problem := path_problem(path, line)) is not None
    ]
    assert problems == [], f"{name}: {problems}"


def test_the_path_check_fails_for_an_unmarked_missing_module(tmp_path: Path) -> None:
    text = "The wayback client is in pastsearch/wayback_nowhere.py and works.\n"
    [(number, path, line)] = module_paths(text)
    assert (number, path) == (1, "pastsearch/wayback_nowhere.py")
    assert path_problem(path, line, root=tmp_path) is not None


def test_the_path_check_accepts_each_of_its_three_routes(tmp_path: Path) -> None:
    (tmp_path / "pastsearch").mkdir()
    (tmp_path / "pastsearch" / "here.py").write_text("", encoding="utf-8")
    assert path_problem("pastsearch/here.py", "plain line", root=tmp_path) is None
    assert path_problem("pastsearch/ai/verify.py", "plain line", root=tmp_path) is None
    assert path_problem("pastsearch/later.py", "later.py: being built", root=tmp_path) is None
    assert path_problem("pastsearch/later.py", "later.py is Planned", root=tmp_path) is None
    assert path_problem("pastsearch/later.py", "later.py is built", root=tmp_path) is not None


def test_the_path_pattern_finds_nested_paths_and_ignores_other_files() -> None:
    text = "see pastsearch/topicindex/sql/x.py, tests/test_docs.py and pastsearch/data/sources.json"
    assert [path for _, path, _ in module_paths(text)] == ["pastsearch/topicindex/sql/x.py"]


# ------------------------------------------------------------------ links


@pytest.mark.parametrize("page", DOC_PAGES)
def test_readme_links_to_every_docs_page(page: str) -> None:
    targets = set(_LINK_RE.findall(_read("README.md")))
    assert f"docs/{page}" in targets


def test_readme_links_to_contributing() -> None:
    assert "CONTRIBUTING.md" in set(_LINK_RE.findall(_read("README.md")))


@pytest.mark.parametrize(
    "name", ["README.md", "CONTRIBUTING.md", *(f"docs/{n}" for n in DOC_PAGES)]
)
def test_every_relative_link_resolves(name: str) -> None:
    base = (ROOT / name).parent
    broken = [
        target
        for target in _LINK_RE.findall(_read(name))
        if "://" not in target
        and not target.startswith("#")
        and not (base / target.split("#", 1)[0]).exists()
    ]
    assert broken == [], f"{name}: {broken}"


# ------------------------------------------------------------------ content


def test_readme_quotes_the_absence_sentence_exactly() -> None:
    assert coverage.ABSENCE_SENTENCE in _read("README.md")


def test_readme_covers_install_tests_modes_licences_and_manners() -> None:
    text = _read("README.md")
    for needle in (
        "Python 3.12",
        "pip install -e",
        "python -m pytest -q",
        "ruff check",
        "## Manners toward the Internet Archive",
        "## Modes: shared and local",
        "## Licences of data",
        "evidence date",
        "capture time",
        "dateline",
        "PASTSEARCH_CONTACT",
    ):
        assert needle in text, needle


def test_readme_statuses_use_only_the_three_fixed_words() -> None:
    rows = [
        line for line in _read("README.md").splitlines() if line.startswith("| ") and ".py" in line
    ]
    assert rows
    statuses = {row.rstrip(" |").rsplit("|", 1)[1].strip() for row in rows}
    assert statuses == {"built", "being built", "planned"}


def test_status_pages_carry_their_status_at_the_top() -> None:
    assert "Status: **being built.**" in _read("docs/adding-a-lane.md").splitlines()[2]
    assert "Status: **planned.**" in _read("docs/open-webui.md").splitlines()[2]


def test_policy_page_points_to_the_constant_and_quotes_no_prompt() -> None:
    text = _read("docs/policy-prompt.md")
    assert "SYSTEM_PREFIX" in text and "pastsearch/ai/packer.py" in text
    assert "You are the pastsearch librarian" not in text
    assert "```" not in text


def reserved_only(text: str) -> list[str]:
    """Every e-mail address in ``text`` whose domain is not a reserved test name."""
    found = re.findall(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+[A-Za-z0-9])", text)
    reserved = (".invalid", "example.com", "example.org", "example.net")
    return [domain for domain in found if not domain.lower().endswith(reserved)]


def test_documents_hold_no_real_e_mail_address() -> None:
    for name in [*markdown_docs(), "CONTRIBUTING.md", "NOTICE"]:
        assert reserved_only(_read(name)) == [], name


def test_the_address_check_flags_a_real_domain() -> None:
    assert reserved_only("write to someone@university.edu") == ["university.edu"]
    assert reserved_only("contact-not-set@example.invalid or a@example.org") == []
