"""`repair_resolution` scoped to named securities (#3541).

The resolver is still built over the whole store; only the judged keys narrow,
so a scoped run reports and retracts exactly the scoped securities' share of
what the whole-store run would.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from test_repair import (
    DEAD,
    FILED,
    LIVE,
    REL,
    RUN,
    _bar,
    _build,
    _dividend,
    _listing,
    _rows,
)
from typer.testing import CliRunner

from tradepartner import cli
from tradepartner.calendar import session_close
from tradepartner.config import Settings
from tradepartner.repair import RepairRefused, repair_resolution
from tradepartner.store.db import insert_row, open_for_write

#: A second delisted security with one stale bar after its Form 25.
OTHER = "0000000005"
EX = date(2021, 6, 15)
CHILD = "0000000003"


def _add_other(settings: Settings) -> None:
    with open_for_write(settings) as conn:
        insert_row(conn, "listings", _listing(OTHER, "OTHR", date(2019, 1, 2)))
        insert_row(
            conn,
            "delistings",
            {
                "security_id": OTHER,
                "form": "25-NSE",
                "class_title": "Common Stock",
                "exchange": "NYSE",
                "filed_at": FILED,
                "effective_on": date(2021, 5, 31),
                "known_at": FILED,
                "ingested_at": RUN,
                "source": "edgar",
                "provenance": "filing",
            },
        )
        insert_row(conn, "prices_daily", _bar(OTHER, date(2021, 6, 1), close=7.0))


@pytest.fixture
def two(settings: Settings) -> Settings:
    """`test_repair`'s store (DEAD's stale bars received by HEIR) plus OTHER,
    whose post-delisting bar is an orphan of its own."""
    store = _build(settings, heir=True)
    _add_other(store)
    return store


def _keys(settings: Settings, sid: str) -> list[Any]:
    return _rows(
        settings, f"SELECT session FROM prices_daily WHERE security_id = '{sid}' ORDER BY 1"
    )


def test_scope_limits_judged_keys(two: Settings) -> None:
    whole = repair_resolution(two, clock=lambda: RUN, dry_run=True)
    assert set(whole.found.securities) == {DEAD, OTHER}
    scoped = repair_resolution(two, clock=lambda: RUN, dry_run=True, securities=(DEAD,))
    assert scoped.found.securities == (DEAD,)
    assert (scoped.bar_rows, scoped.action_rows) == (3, 1)
    assert dict(scoped.found.bars) == {k: n for k, n in whole.found.bars.items() if k[0] == DEAD}
    assert scoped.orphans == {}
    assert f"scope: {DEAD}" in scoped.summary()
    assert "scope: whole store" in whole.summary()


def test_scoped_apply_retracts_only_scoped_rows(two: Settings) -> None:
    other_before = _keys(two, OTHER)
    done = repair_resolution(two, clock=lambda: RUN, expect=(3, 1), release=REL, securities=(DEAD,))
    assert done.found.securities == (DEAD,)
    assert _keys(two, OTHER) == other_before  # OTHER's orphan bar stays
    [(message,)] = _rows(two, "SELECT message FROM ingestion_runs")
    assert f"scope: {DEAD}" in message
    rules = _rows(two, "SELECT DISTINCT reason FROM retracted_rows")
    assert rules and all(f"scope: {DEAD}" in reason for (reason,) in rules)


def test_unknown_security_refused_before_any_write(two: Settings) -> None:
    before = _rows(two, "SELECT count(*) FROM prices_daily")
    with pytest.raises(RepairRefused, match="0000009999"):
        repair_resolution(two, clock=lambda: RUN, dry_run=True, securities=(DEAD, "0000009999"))
    with pytest.raises(RepairRefused, match="0000009999"):
        repair_resolution(
            two, clock=lambda: RUN, expect=(3, 1), release=REL, securities=("0000009999",)
        )
    assert _rows(two, "SELECT count(*) FROM prices_daily") == before
    assert _rows(two, "SELECT count(*) FROM ingestion_runs") == [(0,)]


def test_spinoff_scope_matches_child_or_parent(two: Settings) -> None:
    with open_for_write(two) as conn:
        insert_row(conn, "listings", _listing(CHILD, "CHILD", EX))
        insert_row(
            conn,
            "corporate_actions",
            {
                **_dividend(CHILD, EX),
                "action_type": "spinoff",
                "source_action_id": DEAD,  # a parent the resolver does not hold
                "known_at": session_close(EX),
            },
        )
    by_parent = repair_resolution(two, clock=lambda: RUN, dry_run=True, securities=(DEAD,))
    by_child = repair_resolution(two, clock=lambda: RUN, dry_run=True, securities=(CHILD,))
    neither = repair_resolution(two, clock=lambda: RUN, dry_run=True, securities=(LIVE,))
    assert dict(by_parent.found.spinoffs) == {(CHILD, EX): 1}
    assert dict(by_child.found.spinoffs) == {(CHILD, EX): 1}
    assert dict(neither.found.spinoffs) == {}


def test_unscoped_run_unchanged(two: Settings) -> None:
    whole = repair_resolution(two, clock=lambda: RUN, dry_run=True)
    assert (whole.bar_rows, whole.action_rows) == (4, 1)
    assert (whole.bar_keys_checked, whole.action_keys_checked) == (5, 2)
    assert whole.orphan_keys == 1


def test_the_command_takes_a_repeatable_security(two: Settings) -> None:
    app = cli.make_app(settings=lambda: two, clock=lambda: RUN)
    runner = CliRunner()
    dry = runner.invoke(app, ["repair-resolution", "--dry-run", "--security", DEAD])
    assert dry.exit_code == 0, dry.output
    assert f"scope: {DEAD}" in dry.output
    assert OTHER not in dry.output
    done = runner.invoke(
        app,
        [
            "repair-resolution",
            *("--security", DEAD, "--expect-bar-rows", "3", "--expect-action-rows", "1"),
            *("--release", REL),
        ],
    )
    assert done.exit_code == 0, done.output
    assert _keys(two, OTHER) == [(date(2021, 6, 1),)]
    unknown = runner.invoke(app, ["repair-resolution", "--dry-run", "--security", "0000009999"])
    assert unknown.exit_code == 1
    assert "0000009999" in unknown.output


class _Refuses:
    """A resolver stub that assigns no bar to `sid`."""

    def __init__(self, sid: str) -> None:
        self.sid = sid

    def holds(self, sid: str, day: date, *, actions: bool = False) -> bool:
        return sid != self.sid


def test_an_unscoped_owners_misattributed_bar_is_not_held(two: Settings) -> None:
    """quant-auditor on #4128: a scoped run's `stale` lacks unscoped keys, so an
    owner's own misattributed bar must read as not held through the resolver,
    as the whole-store run reads it; else a moved key reads as an orphan."""
    import duckdb

    from tradepartner.repair import _holds_bar

    day = date(2021, 6, 1)
    with duckdb.connect(two.store.path, read_only=True) as conn:
        assert _holds_bar(conn, ["alpaca_sip"], {})(OTHER, day)
        scoped = _holds_bar(conn, ["alpaca_sip"], {}, _Refuses(OTHER))  # type: ignore[arg-type]
        whole = _holds_bar(conn, ["alpaca_sip"], {(OTHER, day): 1})
        assert scoped(OTHER, day) is whole(OTHER, day) is False
        assert _holds_bar(conn, ["alpaca_sip"], {}, _Refuses(OTHER))(LIVE, day)  # type: ignore[arg-type]
