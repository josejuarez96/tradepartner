"""The first store-layering slice: only `store/raw_rederive.py` may import
`tradepartner.ingest` or `tradepartner.repair` (or `from tradepartner import ingest, repair`).

This is the gate for the `identity_check` move (#3642). The baseline in #3597
will later name the one remaining exception; this test pins it by name so the
slice can land before the baseline exists.
"""

from __future__ import annotations

import ast
from pathlib import Path


def _scan_store_for_ingest_repair_imports() -> set[str]:
    """Return the set of `store/*.py` files that import `ingest` or `repair`."""
    src = Path(__file__).resolve().parents[1] / "src" / "tradepartner" / "store"
    offenders: set[str] = set()

    for path in sorted(src.glob("*.py")):
        text = path.read_text("utf-8")
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                mod = node.module
                if mod in {"tradepartner.ingest", "tradepartner.repair"}:
                    offenders.add(path.relative_to(src).as_posix())
                elif mod == "tradepartner":
                    names = {alias.name for alias in node.names}
                    if "ingest" in names or "repair" in names:
                        offenders.add(path.relative_to(src).as_posix())
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in {"tradepartner.ingest", "tradepartner.repair"}:
                        offenders.add(path.relative_to(src).as_posix())

    return offenders


def test_store_does_not_import_ingest_or_repair_except_the_known_module() -> None:
    """Only `raw_rederive.py` under `store/` may import `ingest` or `repair`."""
    offenders = _scan_store_for_ingest_repair_imports()
    assert offenders == {"raw_rederive.py"}, (
        f"store/ modules importing ingest or repair: {sorted(offenders)}; "
        "only raw_rederive.py is allowed"
    )
