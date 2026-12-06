"""Read-only store connections pin the session to UTC (#4159).

A `duckdb.connect(..., read_only=True)` that skips `configure_connection` takes the
shell's time zone, so TIMESTAMPTZ values come back in local time: a reader that turns one
into a UTC polars literal raises (the #4140 crash), and others quietly read local-time
datetimes. Every such connection to a store file must open through
`tradepartner.store.db.open_read_only`, or call `configure_connection` right after the
connect. This guard fails on any new one that does neither.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "tradepartner"

# file -> why its own `duckdb.connect(..., read_only=True)` is safe
SAFE = {
    # the one read-only connection in the store module; configure_connection follows it
    "store/db.py": "open_read_only's own connect; configure_connection right after",
    # converts its one TIMESTAMPTZ read with astimezone(UTC)
    "picks/archive.py": "store_stamp converts the known_at read with astimezone(UTC)",
    # calls configure_connection right after the connect
    "store/registry.py": "the --backup open calls configure_connection right after",
}

# open PR #4160 already switches these to open_read_only; allowed until it lands so this
# guard (#4159) can run on its own. Drop each once #4160 merges.
PENDING_4160 = frozenset(
    {
        "picks/journal_cmd.py",
        "picks/journal_exec_cmd.py",
        "picks/ledger_cmd.py",
        "picks/pack_cmd.py",
        "picks/shadow_cmd.py",
    }
)


def _is_read_only_true(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _read_only_connects(tree: ast.AST) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "connect"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "duckdb"
        ):
            continue
        keyword = next((k for k in node.keywords if k.arg == "read_only"), None)
        if keyword is not None and _is_read_only_true(keyword.value):
            lines.append(node.lineno)
        elif keyword is None and "read_only" not in [ast.unparse(a) for a in node.args]:
            if not node.args:
                continue
            # a positional read_only=True (duckdb.connect(path, True, True))
            if len(node.args) >= 3 and _is_read_only_true(node.args[2]):
                lines.append(node.lineno)
    return lines


def _calls_configure(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "configure_connection"
        for node in ast.walk(tree)
    )


def test_every_read_only_store_connection_pins_utc() -> None:
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        tree = ast.parse(path.read_text(), filename=str(path))
        lines = _read_only_connects(tree)
        if not lines:
            continue
        if rel in SAFE or rel in PENDING_4160:
            continue
        if _calls_configure(tree):
            continue
        offenders.append(f"{rel}:{','.join(map(str, lines))}")
    assert not offenders, (
        "read-only duckdb connections that skip the UTC session time zone (#4159); open "
        "through store.db.open_read_only or call configure_connection right after the "
        f"connect, or justify it in this test's SAFE map: {offenders}"
    )


def test_the_safe_allowlist_names_files_that_still_exist() -> None:
    missing = [rel for rel in SAFE if not (SRC / rel).is_file()]
    assert not missing, f"SAFE names files that are gone: {missing}"
