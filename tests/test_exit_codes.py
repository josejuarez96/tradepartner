"""#3651: the CLI's exit codes are named in two `IntEnum`s, values unchanged.

The launchd jobs, the runbooks and `dashboard/book_actions.py` read the
numbers, so the tables below are pinned: a renumbering or a merge of the two
enums fails here. `cli.py` keeps its old constant names (the tests and the
dashboard import them), and no bare integer reaches an exit status.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from tradepartner import cli
from tradepartner.cli_exit_codes import ExitCode, LotsReconcileExit
from tradepartner.execution import wrapper

_CLI = Path(__file__).resolve().parents[1] / "src" / "tradepartner" / "cli.py"


def _exit_code_argument(func: ast.expr) -> int | None:
    """Which positional argument of a call to `func` is its exit status: the
    first of `typer.Exit(...)` or `typer.exit(...)`, the second of `_fail(...)`."""
    if isinstance(func, ast.Attribute) and func.attr in {"Exit", "exit"}:
        if isinstance(func.value, ast.Name) and func.value.id == "typer":
            return 0
        return None
    if isinstance(func, ast.Name) and func.id == "_fail":
        return 1
    return None


def _exit_statuses(tree: ast.AST) -> list[ast.expr]:
    """The expressions that become an exit status: the first argument of
    `typer.Exit(...)` or `typer.exit(...)`, the second of `_fail(...)` (a
    module-level function, so a bare name), and the value of a `code=` keyword."""
    found: list[ast.expr] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        wanted = _exit_code_argument(func)
        if wanted is None:
            continue
        for keyword in node.keywords:
            if keyword.arg == "code":
                found.append(keyword.value)
        if len(node.args) > wanted:
            found.append(node.args[wanted])
    return found


def _bare_ints(node: ast.expr) -> list[ast.Constant]:
    """The `int` constants in `node`, both branches of a conditional included."""
    if isinstance(node, ast.IfExp):
        return [*_bare_ints(node.body), *_bare_ints(node.orelse)]
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return [node]
    return []


def test_cli_passes_no_bare_integer_as_an_exit_code() -> None:
    """Run `uv run python tests/test_exit_codes.py` to list the sites to fix."""
    lines = []
    for node in _exit_statuses(ast.parse(_CLI.read_text(encoding="utf-8"))):
        lines.extend(literal.lineno for literal in _bare_ints(node))
    lines.sort()
    assert lines == [], f"bare integers as exit codes at cli.py lines {lines}"


@pytest.mark.parametrize(
    ("source", "count"),
    [
        ("raise typer.Exit(1)", 1),
        ("raise typer.Exit(code=0)", 1),
        ("raise _fail('m', 1)", 1),
        ("raise _fail('m', code=2)", 1),
        ("raise typer.Exit(0 if ok else 1)", 2),
        ("raise typer.Exit(INTERRUPTED if stop else 1)", 1),
        ("raise typer.exit(0)", 1),
        ("raise typer.Exit(ExitCode.FAILED if bad else ExitCode.OK)", 0),
        ("raise typer.Exit(result.exit_code)", 0),
        ("raise typer.Exit(1 if a(b) else 0)", 2),
        ("raise typer.Exit(code_of(1, 2))", 0),
        ("raise _fail(f'a {b} c', 1)", 1),
    ],
)
def test_the_walker_sees_every_form(source: str, count: int) -> None:
    lines = [
        literal.lineno for node in _exit_statuses(ast.parse(source)) for literal in _bare_ints(node)
    ]
    assert len(lines) == count


def test_write_failed_is_pinned() -> None:
    assert ExitCode.WRITE_FAILED == wrapper.WRITE_FAILED_EXIT_CODE == 3


def test_the_old_names_keep_their_values() -> None:
    assert cli.USAGE_ERROR == 2
    assert cli.INTERRUPTED_EXIT == 130
    assert dict(cli.PAPER_REFUSAL_EXIT) == {"refused": 4, "locked": 5, "no_window": 6}
    assert cli.LOTS_RECONCILE_DIFFERENCE_EXIT == 3
    assert dict(cli.LOTS_RECONCILE_REFUSAL_EXIT) == {
        "unknown_export_format": 4,
        "no_disposals": 5,
        "locked": 6,
        "no_window": 7,
        "no_store": 8,
        "schema_version": 9,
    }
    assert dict(cli.STATUS_EXIT) == {
        "ok": 0,
        "failed": 1,
        "refused_window": 2,
        "refused_holdout": 2,
        "refused_gap": 2,
        "refused_variant": 2,
    }
    assert wrapper.CRASH_EXIT_CODE == ExitCode.FAILED
    assert wrapper.WRITE_FAILED_EXIT_CODE == ExitCode.WRITE_FAILED


def test_the_exit_codes_are_pinned() -> None:
    assert ExitCode.__members__["NON_TRADING_DAY"] == ExitCode.WRITE_FAILED
    assert {member.name: member.value for member in ExitCode} == {
        "OK": 0,
        "FAILED": 1,
        "USAGE": 2,
        "WRITE_FAILED": 3,
        "REFUSED": 4,
        "LOCKED": 5,
        "NO_WINDOW": 6,
        "INTERRUPTED": 130,
    }
    assert LotsReconcileExit.__members__ == {
        "DIFFERENCE": 3,
        "UNKNOWN_EXPORT_FORMAT": 4,
        "NO_DISPOSALS": 5,
        "LOCKED": 6,
        "NO_WINDOW": 7,
        "NO_STORE": 8,
        "SCHEMA_VERSION": 9,
    }


def test_a_member_leaves_the_process_as_its_integer() -> None:
    app = typer.Typer()

    @app.command()
    def refuse() -> None:
        raise typer.Exit(ExitCode.REFUSED)

    result = CliRunner().invoke(app, [])
    assert result.exit_code == ExitCode.REFUSED
    assert result.exit_code == 4
