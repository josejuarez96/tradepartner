"""Package layering checks.

This test enforces a one-way dependency graph across top-level packages under
``src/tradepartner/``. The layer map (lowest first) defines the allowed direction:
a package may only import from strictly lower layers.

Layer map
---------
| Layer | Modules |
|-------|---------|
| 0     | ``config*``, ``calendar``, ``timeutil``, ``errors``, ``ingest_status`` |
| 1     | ``adapters`` |
| 2     | ``store``, ``universe``, ``gap`` |
| 3     | ``backtest`` |
| 4     | ``research``, ``corpus`` |
| 5     | ``execution`` |
| 6     | ``dashboard`` |
| 7     | orchestrators: ``cli``, ``cli_record``, ``ingest``, ``backfill``,
|       | ``health``, ``repair*``, ``retract``, ``action_retract``,
|       | ``close_gap``, ``heartbeat``, ``diskfloor`` |

An import is a **violation** when it points to the same or a higher layer of a
*different* package. Imports within the same package are allowed. Imports from
unlisted packages (e.g. ``discovery``, ``picks``) are ignored.

Baseline
--------
``tests/layering_baseline.txt`` holds the known violations as of the PR that
introduced this check. Each line is ``importer -> imported`` (package names),
sorted, one pair per line.

Regenerating the baseline
-------------------------
Run the test with the environment variable ``REGEN_LAYERING_BASELINE=1`` to
overwrite ``tests/layering_baseline.txt`` with the current violations:

    REGEN_LAYERING_BASELINE=1 uv run pytest tests/test_layering.py -q

This is intended for the *initial* PR and for subsequent PRs that deliberately
remove violations (the baseline must shrink when a violation is fixed).
"""

from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import Final

SRC_ROOT: Final = Path("src/tradepartner")
BASELINE_PATH: Final = Path("tests/layering_baseline.txt")

# Layer map from the issue (lowest first)
_LAYER_MAP: Final[dict[int, set[str]]] = {
    0: {"config", "calendar", "timeutil", "errors", "ingest_status"},
    1: {"adapters"},
    2: {"store", "universe", "gap"},
    3: {"backtest"},
    4: {"research", "corpus"},
    5: {"execution"},
    6: {"dashboard"},
    7: {
        "cli",
        "cli_record",
        "ingest",
        "backfill",
        "health",
        "repair",
        "retract",
        "action_retract",
        "close_gap",
        "heartbeat",
        "diskfloor",
    },
}

# Build module -> layer mapping
_MODULE_TO_LAYER: Final[dict[str, int]] = {}
for _layer, _modules in _LAYER_MAP.items():
    for _mod in _modules:
        _MODULE_TO_LAYER[_mod] = _layer

# config* prefix -> layer 0
for _f in SRC_ROOT.glob("config*.py"):
    _MODULE_TO_LAYER[_f.stem] = 0

# repair* prefix -> layer 7
for _f in SRC_ROOT.glob("repair*.py"):
    _MODULE_TO_LAYER[_f.stem] = 7


def _get_module_name(filepath: Path) -> str:
    """Return the fully qualified module name under tradepartner."""
    rel = filepath.relative_to(SRC_ROOT.parent)
    parts = rel.with_suffix("").parts
    return ".".join(parts)


def _get_top_level_package(module: str) -> str:
    """Return the top-level package under tradepartner (e.g. 'store', 'adapters')."""
    if module.startswith("tradepartner."):
        parts = module.split(".")
        if len(parts) >= 2:
            return parts[1]
    return module.split(".")[0]


def _resolve_import(importer_module: str, node: ast.Import | ast.ImportFrom) -> list[str]:
    """Resolve an import node to a list of fully qualified module names."""
    results: list[str] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            results.append(alias.name)
    elif isinstance(node, ast.ImportFrom):
        if node.level > 0:
            # Relative import
            importer_parts = importer_module.split(".")
            base_parts = importer_parts[: -node.level]
            if node.module:
                base_parts.append(node.module)
            module_prefix = ".".join(base_parts)
            for alias in node.names:
                results.append(f"{module_prefix}.{alias.name}")
        else:
            # Absolute import
            for alias in node.names:
                if node.module:
                    results.append(f"{node.module}.{alias.name}")
                else:
                    results.append(alias.name)
    return results


def _in_type_checking_block(tree: ast.AST, target_node: ast.AST) -> bool:
    """Check if target_node is inside an 'if TYPE_CHECKING:' block."""
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            test = node.test
            if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
                # Check if target_node is in this if block
                for child in ast.walk(node):
                    if child is target_node:
                        return True
    return False


def _scan_violations() -> set[str]:
    """Scan all Python files and return violating package pairs as 'importer -> imported'."""
    violations: set[str] = set()

    py_files = list(SRC_ROOT.rglob("*.py"))

    for py_file in py_files:
        if py_file.name == "__init__.py":
            continue
        try:
            content = py_file.read_text(encoding="utf-8")
            tree = ast.parse(content)
        except Exception:
            continue

        importer_module = _get_module_name(py_file)
        importer_pkg = _get_top_level_package(importer_module)
        importer_layer = _MODULE_TO_LAYER.get(importer_pkg)

        if importer_layer is None:
            # Importer not in layer map -> skip
            continue

        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue

            # Skip TYPE_CHECKING blocks
            if _in_type_checking_block(tree, node):
                continue

            imported_modules = _resolve_import(importer_module, node)
            for imported in imported_modules:
                imported_pkg = _get_top_level_package(imported)
                imported_layer = _MODULE_TO_LAYER.get(imported_pkg)

                if imported_layer is None:
                    # Imported package not in layer map -> skip
                    continue

                if imported_pkg == importer_pkg:
                    # Same package -> allowed
                    continue

                # Violation: imported layer >= importer layer (same or higher)
                if imported_layer >= importer_layer:
                    violations.add(f"{importer_pkg} -> {imported_pkg}")

    return violations


def _load_baseline() -> set[str]:
    """Load the baseline violations from the baseline file."""
    if not BASELINE_PATH.exists():
        return set()
    content = BASELINE_PATH.read_text(encoding="utf-8").strip()
    if not content:
        return set()
    return set(line.strip() for line in content.splitlines() if line.strip())


def _save_baseline(violations: set[str]) -> None:
    """Save violations as the new baseline (sorted, one per line)."""
    lines = sorted(violations)
    BASELINE_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---- Tests ----


def test_no_new_layering_violation() -> None:
    """No violations beyond the committed baseline."""
    found = _scan_violations()
    baseline = _load_baseline()
    new_violations = found - baseline
    assert not new_violations, "New layering violations detected:\n" + "\n".join(
        f"  {v}" for v in sorted(new_violations)
    )


def test_baseline_has_no_stale_entry() -> None:
    """Baseline contains no entries that are no longer violations (forces shrink on fix)."""
    found = _scan_violations()
    baseline = _load_baseline()
    stale = baseline - found
    assert not stale, "Baseline has stale entries (violations that no longer exist):\n" + "\n".join(
        f"  {v}" for v in sorted(stale)
    )


def test_scanner_catches_a_planted_upward_import() -> None:
    """Meta-test: the scanner detects an upward import in an in-memory source string."""
    # Construct a fake module at layer 2 (store) importing layer 3 (backtest)
    source = """
# fake store module
import tradepartner.backtest.run
from tradepartner.backtest import metrics
"""
    tree = ast.parse(source)
    # We simulate the importer as 'store' (layer 2)
    importer_module = "tradepartner.store.fake"
    importer_pkg = "store"
    importer_layer = _MODULE_TO_LAYER[importer_pkg]

    violations: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imported_modules = _resolve_import(importer_module, node)
            for imported in imported_modules:
                imported_pkg = _get_top_level_package(imported)
                imported_layer = _MODULE_TO_LAYER.get(imported_pkg)
                if (
                    imported_layer is not None
                    and imported_pkg != importer_pkg
                    and imported_layer >= importer_layer
                ):
                    violations.add(f"{importer_pkg} -> {imported_pkg}")

    assert "store -> backtest" in violations


# ---- Baseline regeneration helper ----

if __name__ == "__main__" and os.environ.get("REGEN_LAYERING_BASELINE") == "1":
    violations = _scan_violations()
    _save_baseline(violations)
    print(f"Regenerated baseline with {len(violations)} violations:")
    for v in sorted(violations):
        print(f"  {v}")
