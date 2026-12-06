"""Baseline test for private status literals in execution modules (#3643).

This test scans src/tradepartner/execution/*.py for module-level
`NAME = "<value>"` where the value is a member of one of the three enums:
OrderEventStatus, DecisionKind, DecisionEventStatus.

The BASELINE set holds today's entries. The test fails if:
- A new entry appears (not in BASELINE)
- A removed entry is still in BASELINE (the baseline only shrinks)

This pattern mirrors #3597's layering baseline.
"""

import ast
from pathlib import Path

# The three enum value sets
_ORDER_EVENT_STATUSES = {
    "pending",
    "accepted",
    "replay",
    "cancel_requested",
    "cancel_noop",
    "cancel_failed",
    "filled",
    "expired",
    "rejected",
    "cancelled",
    "pending_unresolved",
}

_DECISION_KINDS = {
    "trade",
    "skip_below_minimum",
    "skip_untradable",
    "skip_below_one_share",
    "skip_delisted",
    "skip_zero",
    "dust",
    "override",
    "forced_exit",
    "skip_not_borrowable",
    "skip_short_price",
    "skip_restricted",
}

_DECISION_EVENT_STATUSES = {"skipped", "written_off"}

_ALL_STATUS_VALUES = _ORDER_EVENT_STATUSES | _DECISION_KINDS | _DECISION_EVENT_STATUSES


# Baseline computed on main (0c4d7f9f) before the StrEnum refactor.
# Format: (relative_path_from_execution, CONSTANT_NAME)
# This set only shrinks as private constants are replaced by enum members.
BASELINE: set[tuple[str, str]] = {
    ("check.py", "_FILLED"),
    ("collect.py", "_PENDING"),
    ("collect.py", "_REJECTED"),
    ("collect.py", "_WRITTEN_OFF"),
    ("exits.py", "_FORCED_EXIT"),
    ("exits.py", "_SKIPPED"),
    ("exits.py", "_DUST"),
    ("phases.py", "_FORCED_EXIT"),
    ("phases.py", "_DUST"),
    ("phases.py", "_SKIP_UNTRADABLE"),
    ("phases.py", "_SKIP_BELOW_ONE_SHARE"),
    ("phases.py", "_SKIP_BELOW_MINIMUM"),
    ("phases.py", "_SKIP_DELISTED"),
    ("phases.py", "_SKIP_NOT_BORROWABLE"),
    ("phases.py", "_SKIP_SHORT_PRICE"),
    ("plan.py", "_OVERRIDE"),
    ("plan.py", "_WRITTEN_OFF"),
    ("plan.py", "_DUST"),
    ("plan.py", "_TRADE"),
    ("plan.py", "_CANCELLED"),
    ("plan.py", "_SKIPPED"),
    ("plan.py", "_SKIP_DELISTED"),
    ("plan.py", "_SKIP_BELOW_MINIMUM"),
    ("plan.py", "_SKIP_ZERO"),
    ("plan.py", "_SKIP_NOT_BORROWABLE"),
    ("plan.py", "_SKIP_RESTRICTED"),
    ("plan.py", "_SKIP_SHORT_PRICE"),
    ("plan.py", "_SKIP_BELOW_ONE_SHARE"),
    ("plan.py", "_FILLED_STATUS"),
    ("planning.py", "_FORCED_EXIT"),
    ("report.py", "_OVERRIDE"),
    ("resume.py", "_ACCEPTED"),
    ("resume.py", "_CANCELLED"),
    ("risk.py", "_FORCED_EXIT"),
    ("run.py", "_FORCED_EXIT"),
    ("window.py", "_DUST"),
    ("window.py", "_FILLED"),
    ("window.py", "_CANCELLED"),
    ("window.py", "_PENDING"),
    ("wrapper.py", "_CANCEL_REQUESTED"),
    ("wrapper.py", "_CANCEL_NOOP"),
    ("wrapper.py", "_CANCEL_FAILED"),
    ("wrapper.py", "_REPLAY"),
    ("wrapper.py", "_PENDING_UNRESOLVED"),
    ("wrapper.py", "_FORCED_EXIT"),
    ("wrapper.py", "_PENDING"),
    ("wrapper.py", "_ACCEPTED"),
    ("wrapper.py", "_SKIPPED"),
    ("wrapper.py", "_WRITTEN_OFF"),
    ("wrapper.py", "_SKIP_RESTRICTED"),
}


def _scan_execution_status_literals() -> set[tuple[str, str]]:
    """Scan execution/*.py for module-level NAME = "<status_value>" constants.

    Only matches uppercase names starting with underscore, assigned to a string
    literal that is a member of one of the three status enums.
    """
    found: set[tuple[str, str]] = set()
    src = Path(__file__).resolve().parents[1] / "src" / "tradepartner" / "execution"
    for py_file in sorted(src.rglob("*.py")):
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        name = target.id
                        # Module-level private constant: uppercase, starts with _
                        if (
                            name.isupper()
                            and name.startswith("_")
                            and isinstance(node.value, ast.Constant)
                            and isinstance(node.value.value, str)
                            and node.value.value in _ALL_STATUS_VALUES
                        ):
                            rel = py_file.relative_to(src).as_posix()
                            found.add((rel, name))
    return found


def test_no_new_private_copy_of_a_status_value() -> None:
    """No new private status literal in execution/; baseline only shrinks."""
    found = _scan_execution_status_literals()

    # New entries not in baseline
    new_entries = found - BASELINE
    assert not new_entries, (
        "New private status literals found in execution/ (add to enum instead):\n  "
        + "\n  ".join(f"{path}: {name}" for path, name in sorted(new_entries))
    )

    # Baseline entries that no longer exist in the code (stale baseline)
    stale_entries = BASELINE - found
    assert not stale_entries, (
        "Baseline entries no longer present in execution/ (remove from BASELINE):\n  "
        + "\n  ".join(f"{path}: {name}" for path, name in sorted(stale_entries))
    )


def test_the_scan_sees_the_tree() -> None:
    """Sanity check: the scan finds entries in the expected files."""
    found = _scan_execution_status_literals()
    # At least these files should have entries
    expected_files = {
        "check.py",
        "collect.py",
        "exits.py",
        "phases.py",
        "plan.py",
        "planning.py",
        "report.py",
        "resume.py",
        "risk.py",
        "run.py",
        "window.py",
        "wrapper.py",
    }
    found_files = {path for path, _ in found}
    assert expected_files.issubset(found_files), f"missing files: {expected_files - found_files}"


if __name__ == "__main__":
    # Regenerate baseline
    found = _scan_execution_status_literals()
    lines = [f'    ("{path}", "{name}"),' for path, name in sorted(found)]
    print("BASELINE: set[tuple[str, str]] = {")
    print("\n".join(lines))
    print("}")
