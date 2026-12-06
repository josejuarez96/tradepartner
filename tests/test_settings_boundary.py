"""Boundary test: no `get_settings()` calls below the CLI layer.

This test enforces that configuration flows downward from the CLI through
explicit `settings: Settings` parameters. Every call to `get_settings()` in
`src/tradepartner/` (except `cli.py`, `cli_record.py`, `dashboard/`, and
`config.py` which defines it) is counted and compared against a checked-in
baseline. A new call anywhere there fails the test; a removed call also fails
(exact equality) so the baseline is updated in the same PR.
"""

from __future__ import annotations

import ast
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
SRC_ROOT = _REPO / "src" / "tradepartner"
BASELINE_PATH = _REPO / "tests" / "fixtures" / "get_settings_baseline.txt"

EXCLUDE_FILES = {"cli.py", "cli_record.py", "config.py"}
EXCLUDE_PREFIXES = {"dashboard"}


def _is_get_settings_call(node: ast.AST) -> bool:
    """Check if an AST node is a call to `get_settings()`."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "get_settings"
    if isinstance(func, ast.Attribute):
        return func.attr == "get_settings"
    return False


def _scan() -> dict[str, int]:
    """Return a mapping of relative path -> call count for all .py files under
    SRC_ROOT, excluding the CLI entry points and dashboard/."""
    counts: dict[str, int] = {}
    for py_file in SRC_ROOT.rglob("*.py"):
        rel = py_file.relative_to(SRC_ROOT)
        if len(rel.parts) == 1 and rel.name in EXCLUDE_FILES:
            continue
        if rel.parts[0] in EXCLUDE_PREFIXES:
            continue
        content = py_file.read_text()
        tree = ast.parse(content)
        count = sum(1 for node in ast.walk(tree) if _is_get_settings_call(node))
        if count:
            counts[str(rel)] = count
    return counts


def _load_baseline() -> dict[str, int]:
    """Load the baseline as {path: count}."""
    baseline: dict[str, int] = {}
    for line in BASELINE_PATH.read_text().strip().splitlines():
        line = line.strip()
        if not line:
            continue
        count_str, path = line.split(" ", 1)
        baseline[path] = int(count_str)
    return baseline


def test_no_module_below_the_cli_gains_a_get_settings_call() -> None:
    """Every file below the CLI must have <= its baseline count.

    A file not listed in the baseline must have zero calls. If this fails,
    take `settings: Settings` as a parameter and let the CLI pass it.
    """
    current = _scan()
    baseline = _load_baseline()

    # Check every file in baseline
    for path, base_count in baseline.items():
        cur_count = current.get(path, 0)
        assert cur_count <= base_count, (
            f"{path}: {cur_count} get_settings() calls > baseline {base_count}. "
            "Take `settings: Settings` as a parameter and let the CLI pass it."
        )

    # Check files not in baseline have zero
    for path, cur_count in current.items():
        if path not in baseline:
            assert cur_count == 0, (
                f"{path}: {cur_count} get_settings() calls but not in baseline. "
                "Take `settings: Settings` as a parameter and let the CLI pass it."
            )


def test_the_baseline_is_not_stale() -> None:
    """Exact equality: the current counts must match the baseline exactly.

    A removed call lowers the number in the same PR, so the baseline must be
    updated together with the change.
    """
    current = _scan()
    baseline = _load_baseline()

    assert current == baseline, (
        "Baseline is stale. Regenerate with:\n"
        '  python -c "\n'
        "import ast\n"
        "from pathlib import Path\n"
        "SRC_ROOT = Path('src/tradepartner')\n"
        "EXCLUDE_FILES = {'cli.py', 'cli_record.py', 'config.py'}\n"
        "EXCLUDE_PREFIXES = {'dashboard'}\n"
        "results = []\n"
        "for py_file in SRC_ROOT.rglob('*.py'):\n"
        "    rel = py_file.relative_to(SRC_ROOT)\n"
        "    if len(rel.parts) == 1 and rel.name in EXCLUDE_FILES: continue\n"
        "    if rel.parts[0] in EXCLUDE_PREFIXES: continue\n"
        "    tree = ast.parse(py_file.read_text())\n"
        "    count = sum(1 for n in ast.walk(tree) if _is_get_settings_call(n))\n"
        "    if count: results.append((count, str(rel)))\n"
        "results.sort(key=lambda x: x[1])\n"
        "print('\\n'.join(f'{c} {p}' for c, p in results))\n"
        '" > tests/fixtures/get_settings_baseline.txt'
    )


def test_the_counter_on_planted_sources() -> None:
    """The AST counter sees exactly what we intend.

    - `get_settings()` -> 1
    - `config.get_settings()` -> 1
    - `settings or get_settings()` -> 1
    - `\"get_settings()\"` in a docstring -> 0
    - `get_settings` passed uncalled -> 0
    """
    source = '''
def foo():
    get_settings()
    config.get_settings()
    settings or get_settings()
    """get_settings()"""
    bar(get_settings)
'''
    tree = ast.parse(source)
    count = sum(1 for node in ast.walk(tree) if _is_get_settings_call(node))
    assert count == 3, f"Expected 3 calls, got {count}"


def test_the_scan_sees_the_tree() -> None:
    """Sanity: the scan reaches the known-heavy files."""
    current = _scan()
    # adapters/edgar_raw.py has at least 20 calls (it has 27 currently)
    assert current.get("adapters/edgar_raw.py", 0) >= 20
