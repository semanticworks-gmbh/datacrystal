"""Fitness gate: every guarantee names its checks, and every named check exists.

``docs/design/GUARANTEES.md`` lists the checks of each guarantee; a test carries
``@pytest.mark.guarantee("<ID>")``. The two must match in both directions. The gate reads
the source, so a partial pytest run cannot make it pass or fail.
It cannot see whether a check is any good: the standard verified-guarantees asks for that.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENTRY = re.compile(r"^### (?P<id>[A-Z0-9]+-[A-Z]*\d+) · ", re.MULTILINE)
CHECK = re.compile(
    r"^- \*\*Check \((?:test|property|fitness|exhaustive|proof)\):\*\* `(\w+)`$", re.MULTILINE
)
CHECK_LINE = re.compile(r"^- \*\*Check", re.MULTILINE)
CRITICAL = re.compile(r"^- \*\*Critical:\*\* (?:yes|no)$", re.MULTILINE)


def _entries() -> dict[str, str]:
    """Map each guarantee ID to the text of its entry."""
    text = (ROOT / "docs" / "design" / "GUARANTEES.md").read_text(encoding="utf-8")
    _, *parts = ENTRY.split(text)
    return dict(zip(parts[::2], parts[1::2], strict=True))


def _named_checks() -> list[tuple[str, str]]:
    """Return an (ID, test name) pair per well-formed Check line."""
    return [(key, check) for key, entry in _entries().items() for check in CHECK.findall(entry)]


def _is_guarantee_marker(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and ast.unparse(node.func) == "pytest.mark.guarantee"


def _marked_checks() -> list[tuple[str, str]]:
    """Return an (ID, test name) pair per guarantee marker under tests/."""
    return [
        (ast.literal_eval(marker.args[0]), node.name)
        for path in sorted((ROOT / "tests").rglob("test_*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), str(path)))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        for marker in node.decorator_list
        if isinstance(marker, ast.Call) and _is_guarantee_marker(marker)
    ]


def test_named_checks_and_marked_tests_are_the_same() -> None:
    """Given the checks GUARANTEES.md names and the tests marked with a guarantee
    When the two lists of (ID, test) are compared
    Then they are equal, so no guarantee names a missing test and no marker is unlisted
    """
    named = _named_checks()

    assert sorted(named) == sorted(_marked_checks())


def test_every_guarantee_states_a_criticality_and_a_check() -> None:
    """Given the entries of GUARANTEES.md
    When each is searched for its Critical line and its Check lines
    Then every entry has one criticality and at least one check
    """
    entries = _entries()

    assert entries != {}
    assert [key for key, entry in entries.items() if len(CRITICAL.findall(entry)) != 1] == []
    assert [key for key, entry in entries.items() if not CHECK.search(entry)] == []


def test_every_check_line_has_a_known_kind() -> None:
    """Given the Check lines of GUARANTEES.md
    When each is read as a kind and one test name
    Then none is malformed, so the comparison above skips no line
    """
    entries = _entries()

    assert [
        key for key, entry in entries.items()
        if len(CHECK_LINE.findall(entry)) != len(CHECK.findall(entry))
    ] == []
