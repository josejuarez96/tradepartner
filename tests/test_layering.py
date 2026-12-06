"""Package layering ratchet (issue #3597).

Every ``src/tradepartner`` module is parsed with ``ast``; imports (top-level and
function-level, ``TYPE_CHECKING`` blocks skipped) are resolved to the module they
name. The layer map below (lowest first) says which top-level packages may import
which: an import is a *violation* when it points to the same or a higher layer of a
*different* top-level package. Top-level names not in the map (``picks``,
``discovery`` ...) are ignored.

``tests/layering_baseline.txt`` holds today's violations, one sorted
``importer -> imported`` pair of dotted module names per line. New violations fail
``test_no_new_layering_violation``; fixing one fails
``test_baseline_has_no_stale_entry`` until the baseline shrinks.

Regenerate the baseline (on the final main, after fixes land)::

    uv run python tests/test_layering.py --regen
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
SRC = _ROOT / "src"
PKG = SRC / "tradepartner"
BASELINE = Path(__file__).resolve().parent / "layering_baseline.txt"

LAYERS: dict[int, tuple[str, ...]] = {
    0: ("config*", "calendar", "timeutil", "errors", "ingest_status"),
    1: ("adapters",),
    2: ("store", "universe", "gap"),
    3: ("backtest",),
    4: ("research", "corpus"),
    5: ("execution",),
    6: ("dashboard",),
    7: (
        "cli",
        "cli_record",
        "ingest",
        "backfill",
        "health",
        "repair*",
        "retract",
        "action_retract",
        "close_gap",
        "heartbeat",
        "diskfloor",
    ),
}


def layer_of(top: str) -> int | None:
    """Layer of a top-level package or module name, or None when unmapped."""
    for layer, names in LAYERS.items():
        for name in names:
            if name == top or (name.endswith("*") and top.startswith(name[:-1])):
                return layer
    return None


def _module_name(path: Path) -> tuple[str, bool]:
    parts = list(path.relative_to(SRC).with_suffix("").parts)
    is_package = parts[-1] == "__init__"
    if is_package:
        parts.pop()
    return ".".join(parts), is_package


def _type_checking_lines(tree: ast.AST) -> set[int]:
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            test = node.test
            name = test.id if isinstance(test, ast.Name) else getattr(test, "attr", "")
            if name == "TYPE_CHECKING":
                for child in node.body:
                    lines.update(range(child.lineno, (child.end_lineno or child.lineno) + 1))
    return lines


def _exists(module: str) -> bool:
    base = SRC.joinpath(*module.split("."))
    return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file()


def scan_source(module: str, source: str, *, is_package: bool = False) -> set[str]:
    """Violating ``importer -> imported`` pairs found in one module's source."""
    tree = ast.parse(source)
    skip = _type_checking_lines(tree)
    importer_top = module.split(".")[1] if module.count(".") else module
    importer_layer = layer_of(importer_top)
    if importer_layer is None:
        return set()
    package = module if is_package else module.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Import | ast.ImportFrom) or node.lineno in skip:
            continue
        targets: list[str] = []
        if isinstance(node, ast.Import):
            targets = [a.name for a in node.names]
        else:
            if node.level:
                anchor = package.split(".")
                anchor = anchor[: len(anchor) - (node.level - 1)]
                base = ".".join([*anchor, *([node.module] if node.module else [])])
            else:
                base = node.module or ""
            for alias in node.names:
                sub = f"{base}.{alias.name}"
                targets.append(sub if _exists(sub) else base)
        for target in targets:
            parts = target.split(".")
            if parts[0] != "tradepartner" or len(parts) < 2:
                continue
            top = parts[1]
            layer = layer_of(top)
            if layer is None or top == importer_top:
                continue
            if layer >= importer_layer:
                found.add(f"{module} -> {target}")
    return found


def scan_violations() -> set[str]:
    """Every layering violation under ``src/tradepartner``."""
    found: set[str] = set()
    for path in sorted(PKG.rglob("*.py")):
        module, is_package = _module_name(path)
        if module == "tradepartner":
            continue
        found |= scan_source(module, path.read_text(encoding="utf-8"), is_package=is_package)
    return found


def load_baseline() -> set[str]:
    """The committed baseline pairs."""
    return {ln.strip() for ln in BASELINE.read_text(encoding="utf-8").splitlines() if ln.strip()}


def regen_baseline() -> int:
    """Rewrite the baseline from the current tree; returns the line count."""
    found = sorted(scan_violations())
    BASELINE.write_text("".join(f"{p}\n" for p in found), encoding="utf-8")
    return len(found)


def test_no_new_layering_violation() -> None:
    """The found set minus the baseline is empty."""
    new = scan_violations() - load_baseline()
    assert not new, "new layering violations (fix the import, do not grow the baseline):\n" + (
        "\n".join(sorted(new))
    )


def test_baseline_has_no_stale_entry() -> None:
    """Fixing an edge forces the baseline to shrink."""
    stale = load_baseline() - scan_violations()
    assert not stale, "baseline lists fixed edges; regenerate it:\n" + "\n".join(sorted(stale))


def test_scanner_catches_a_planted_upward_import() -> None:
    """The real scanner flags an upward import in an in-memory source string."""
    source = (
        "import tradepartner.execution\n"
        "from tradepartner.backtest import metrics\n"
        "from tradepartner import adapters\n"
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from tradepartner.dashboard import header\n"
        "def f():\n"
        "    from .registry import x\n"
    )
    assert scan_source("tradepartner.store.fake", source) == {
        "tradepartner.store.fake -> tradepartner.execution",
        "tradepartner.store.fake -> tradepartner.backtest.metrics",
    }


if __name__ == "__main__":
    if "--regen" not in sys.argv:
        raise SystemExit("usage: uv run python tests/test_layering.py --regen")
    print(f"{regen_baseline()} violations written to {BASELINE}")
