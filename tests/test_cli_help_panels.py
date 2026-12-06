"""Tests for the grouped top-level CLI help (#3592)."""

from typer.testing import CliRunner

from tradepartner import cli

#: Today's top-level command and sub-app names, pinned so none is lost or renamed.
PINNED_NAMES = {
    # Daily
    "ingest",
    "health",
    "dashboard",
    "paper",
    "jobs",
    "picks",
    "maintain",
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


def _registered() -> dict[str, str | None]:
    app = cli.make_app()
    out: dict[str, str | None] = {}
    for command in app.registered_commands:
        assert command.name or command.callback
        name = command.name or (command.callback.__name__ if command.callback else "")
        out[name] = command.rich_help_panel
    for group in app.registered_groups:
        assert group.name
        out[group.name] = group.rich_help_panel
    return out


def test_top_level_help_is_grouped() -> None:
    """`--help` prints every panel title, with Daily first."""
    result = CliRunner().invoke(cli.make_app(), ["--help"])
    assert result.exit_code == 0, result.output
    assert len(cli.HELP_PANELS) == 5
    positions = {title: result.output.index(title) for title in cli.HELP_PANELS}
    assert cli.HELP_PANELS[0] == "Daily"
    assert min(positions, key=lambda title: positions[title]) == "Daily"


def test_top_level_names_are_unchanged() -> None:
    """The set of top-level names equals the pinned list: nothing lost, renamed or added."""
    assert set(_registered()) == PINNED_NAMES


def test_every_name_sits_under_exactly_one_panel() -> None:
    """Each name has one panel from HELP_PANELS, and each panel holds at least one name."""
    panels = _registered()
    assert set(panels.values()) == set(cli.HELP_PANELS)
    assert set(cli.HELP_PANEL_BY_NAME) == PINNED_NAMES
    for name, panel in panels.items():
        assert panel == cli.HELP_PANEL_BY_NAME[name], name


def test_paper_help_has_no_panels() -> None:
    """`paper --help` stays a flat list: the top-level panel titles do not leak into it."""
    result = CliRunner().invoke(cli.make_app(), ["paper", "--help"])
    assert result.exit_code == 0, result.output
    for title in cli.HELP_PANELS:
        assert title not in result.output
    for sub in ("start", "stop", "run", "reconcile", "kill", "resume"):
        assert sub in result.output
