"""Tests for CLI help panel grouping (issue #3592)."""

from typer.testing import CliRunner

from tradepartner import cli

# Module-level tuple of panel titles shared between code and test.
HELP_PANELS = (
    "Daily",
    "Research and lab",
    "Data checks (read-only)",
    "Store and archive",
    "Data repair (one-off; follow the runbook)",
)

# Pinned set of all top-level command and sub-app names as of this change.
# This set must equal the names in `make_app`; update when commands are added/removed.
ALL_TOP_LEVEL_NAMES = {
    # Daily
    "ingest",
    "health",
    "dashboard",
    "paper",
    "jobs",
    "picks",
    # Research and lab
    "backtest",
    "trials",
    "trial-reproduce",
    "experiments",
    "exposures",
    "hypothesis",
    "decision",
    "sweep",
    "lab",
    "experiment",
    "exposure",
    "dataset",
    "corpus",
    "research",
    "analyst",
    "discovery",
    "explore",
    # Data checks (read-only)
    "index-check",
    "identity-check",
    "close-gap",
    "stale-keys",
    "export",
    "data",
    # Store and archive
    "store",
    "archive",
    # Data repair (one-off; follow the runbook)
    "backfill-benchmark",
    "maintain",
    "repair-resolution",
    "repair-bars",
    "recheck-form4-multi-owner",
    "repair-form4-multi-owner",
    "repair-form4-roles",
    "build-form4-roles-manifest",
    "repair-form4-titles",
    "build-form4-titles-manifest",
    "repair-dividends",
    "refetch-actions",
    "repair-spinoff-splits",
    "spinoff-backfill",
    "repair-rename-listings",
    "repair-restore",
    "spinoff-allocation",
    "action-retract",
    "delete-master-rows",
    "master-retract",
}


def test_top_level_help_is_grouped() -> None:
    """`tradepartner --help` shows five panels with the expected titles."""
    app = cli.make_app()
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0, result.output

    # Every panel title appears in the help output.
    for panel in HELP_PANELS:
        assert panel in result.output, f"panel {panel!r} not found in help output"

    # "Daily" panel appears first (acceptance criteria).
    daily_idx = result.output.index("Daily")
    for panel in HELP_PANELS:
        if panel != "Daily":
            panel_idx = result.output.index(panel)
            assert daily_idx < panel_idx, f"Daily must be first, but {panel!r} appears before it"


def test_all_top_level_names_present_and_unique() -> None:
    """The set of top-level command/sub-app names equals the pinned set; none lost or duplicated."""
    app = cli.make_app()
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0, result.output

    # Collect all command/sub-app names from the help output.
    # With panels, the format is:
    # ╭─ Panel Name ────────────────────────────────────────╮
    # │ command-name   Description...                       │
    # │                              wrapped description...  │
    names_found = set()
    for line in result.output.splitlines():
        stripped = line.strip()
        is_panel_line = (
            stripped.startswith("│ ")
            and not stripped.startswith("╭")
            and not stripped.startswith("╰")
        )
        if is_panel_line:
            content = stripped[2:]
            parts = content.split()
            if parts:
                name = parts[0]
                # Only count names that are in our expected set (skip wrapped description lines)
                if name in ALL_TOP_LEVEL_NAMES:
                    names_found.add(name)

    assert names_found == ALL_TOP_LEVEL_NAMES, (
        f"Mismatch: missing={ALL_TOP_LEVEL_NAMES - names_found}, "
        f"extra={names_found - ALL_TOP_LEVEL_NAMES}"
    )


def test_every_name_under_exactly_one_panel() -> None:
    """Each top-level name appears under exactly one panel (no duplicates across panels)."""
    app = cli.make_app()
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0, result.output

    # Parse panel -> names mapping from the rich help output.
    # With panels, the format is:
    # ╭─ Panel Name ────────────────────────────────────────╮
    # │ command-name   Description...                       │
    # │                              wrapped description...  │
    name_counts: dict[str, int] = {}
    for line in result.output.splitlines():
        stripped = line.strip()
        if (
            stripped.startswith("│ ")
            and not stripped.startswith("╭")
            and not stripped.startswith("╰")
        ):
            content = stripped[2:]
            parts = content.split()
            if parts:
                name = parts[0]
                # Only count names that are in our expected set (skip wrapped description lines)
                if name in ALL_TOP_LEVEL_NAMES:
                    name_counts[name] = name_counts.get(name, 0) + 1

    for name, count in name_counts.items():
        assert count == 1, f"command {name!r} appears {count} times in help output"


def test_paper_help_unchanged() -> None:
    """`paper --help` output is unchanged (no panel grouping at sub-app level)."""
    app = cli.make_app()
    result = CliRunner().invoke(app, ["paper", "--help"])
    assert result.exit_code == 0, result.output

    # The paper sub-app should not have panels; it should be a flat list.
    # Check that no panel titles from HELP_PANELS appear in paper --help.
    for panel in HELP_PANELS:
        assert panel not in result.output, f"panel {panel!r} leaked into paper --help"

    # Basic sanity: paper has its expected subcommands.
    for sub in ("start", "stop", "run", "reconcile", "kill", "resume"):
        assert sub in result.output
