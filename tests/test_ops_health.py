"""`health --check`'s operations rules (#3940): open alerts, the last nightly, pick switches."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import pytest
from typer.testing import CliRunner

from tradepartner import cli, ops_health
from tradepartner.config import Settings
from tradepartner.discovery import nightly as nt
from tradepartner.execution.alerts import Alerter
from tradepartner.picks import guard
from tradepartner.store import registry
from tradepartner.store.schema import init_schema

NOW = datetime(2026, 12, 4, 23, 30, tzinfo=UTC)
SESSION = date(2026, 12, 4)


@pytest.fixture(autouse=True)
def _no_notification(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Alerter, "_macos", lambda self, kind, message: None)


def _settings(tmp_path: Path, **health: object) -> Settings:
    s = Settings(
        _env_file=None,
        store={"path": str(tmp_path / "store.duckdb"), "lock_retry_seconds": 0},
        health=health,
    )
    with duckdb.connect(s.store.path) as conn:
        init_schema(conn)
    return s


def _alert(s: Settings, kind: str, at: datetime, run_id: int | None = None) -> int:
    with duckdb.connect(s.store.path) as conn:
        return Alerter(s, conn, lambda: at).write(
            kind, run_id, at.date(), f"{kind} happened", book_id="picksfast"
        )


def _check(s: Settings, t: datetime = NOW) -> ops_health.OpsHealth:
    with duckdb.connect(s.store.path, read_only=True) as conn:
        return ops_health.ops_health(conn, t, s)


def _state(tmp_path: Path, body: object) -> None:
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / nt.STATE_NAME).write_text(json.dumps(body))


def test_a_clean_store_passes_and_a_nightly_that_never_ran_is_only_a_line(tmp_path: Path) -> None:
    result = _check(_settings(tmp_path))
    assert result.failures == ()
    assert "discovery nightly: never ran" in result.lines
    assert "pick book slow: switch open" in result.lines


def test_an_unacknowledged_alert_fails_until_noted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The note is stamped with the wall clock; pin it inside the test's clock, or the
    # check at NOW sees a note made in its future once the real date passes NOW (#4006).
    monkeypatch.setattr(registry, "utc_now", lambda: NOW - timedelta(hours=1))
    s = _settings(tmp_path)
    alert_id = _alert(s, "pick_guard", NOW - timedelta(hours=2))
    result = _check(s)
    assert result.failures == (ops_health.OPEN_ALERTS,)
    assert any(f"alert {alert_id} pick_guard [picksfast]" in line for line in result.lines)
    with duckdb.connect(s.store.path) as conn:
        registry.record_decision(
            conn, kind="shakedown_note", reason="seen", values={"alert_id": alert_id}
        )
    assert _check(s).failures == ()


def test_alerts_outside_the_window_ignored_kinds_and_later_known_do_not_count(
    tmp_path: Path,
) -> None:
    s = _settings(tmp_path, open_alert_days=2)
    _alert(s, "pick_guard", NOW - timedelta(days=3))  # too old
    _alert(s, "skipped", NOW - timedelta(hours=1), run_id=7)  # routine, ignored by default
    _alert(s, "pick_guard", NOW + timedelta(hours=1))  # not yet known at NOW
    assert _check(s).failures == ()
    assert _check(s, NOW + timedelta(hours=2)).failures == (ops_health.OPEN_ALERTS,)


def test_zero_days_turns_the_alert_rule_off(tmp_path: Path) -> None:
    s = _settings(tmp_path, open_alert_days=0)
    _alert(s, "pick_guard", NOW - timedelta(hours=1))
    assert _check(s).failures == ()


def test_bad_config_values_are_refused_at_load(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        _settings(tmp_path, open_alert_days=-1)
    with pytest.raises(ValueError):
        _settings(tmp_path, open_alert_ignore_kinds=["Not A Kind"])


@pytest.mark.parametrize(
    ("body", "word"),
    [
        ({"session": "2026-12-04", "failed": ["journal fast"], "attention": []}, "FAILED"),
        ({"session": "2026-12-04", "failed": [], "attention": ["guard fast"]}, "ATTENTION"),
        ({"session": "2026-11-20", "failed": []}, "days old"),
        (["not", "a", "state"], "unreadable"),
    ],
)
def test_a_nightly_that_is_not_ok_fails(tmp_path: Path, body: object, word: str) -> None:
    s = _settings(tmp_path)
    _state(tmp_path, body)
    result = _check(s)
    assert result.failures == (ops_health.NIGHTLY_NOT_OK,)
    assert any(word in line for line in result.lines), result.lines


def test_a_clean_nightly_passes(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    _state(tmp_path, {"session": "2026-12-04", "failed": [], "attention": []})
    assert _check(s).failures == ()


def test_an_engaged_or_unverifiable_switch_fails(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    fast = tmp_path / "data" / "picks" / "fast"
    guard.append(fast, "fast", "run_start", NOW, run_id="r1")  # a crashed run
    result = _check(s)
    assert result.failures == (ops_health.PICK_SWITCH_ENGAGED,)
    assert any("pick book fast: kill switch ENGAGED (run_crashed)" in x for x in result.lines)
    (fast / guard.GUARD).write_text((fast / guard.GUARD).read_text().replace("r1", "r2"))
    result = _check(s)
    assert result.failures == (ops_health.PICK_SWITCH_ENGAGED,)
    assert any("guard unreadable" in line for line in result.lines)


def test_health_check_exits_1_naming_the_operations_rules(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    _state(tmp_path, {"session": "2026-12-04", "failed": ["journal fast"], "attention": []})
    guard.append(tmp_path / "data" / "picks", "slow", "stop", NOW, reason="drill")
    _alert(s, "pick_guard", NOW - timedelta(hours=1))
    app = cli.make_app(settings=lambda: s, clock=lambda: NOW)
    result = CliRunner().invoke(app, ["health", "--check"])
    assert result.exit_code == 1
    assert "open_alerts, nightly_not_ok, pick_switch_engaged" in result.output, result.output
    assert "pick book slow: kill switch ENGAGED (manual)" in result.output


def test_an_alert_known_only_after_t_is_not_open_at_t(tmp_path: Path) -> None:
    from tradepartner.store import journal
    from tradepartner.store.journal import AlertRow

    s = _settings(tmp_path)
    at = NOW - timedelta(hours=1)
    with duckdb.connect(s.store.path) as conn:
        journal.append(
            conn,
            AlertRow(
                run_id=None,
                session=SESSION,
                kind="pick_guard",
                message="late",
                at=at,
                book_id="picksfast",
                known_at=NOW + timedelta(minutes=5),
                ingested_at=NOW + timedelta(minutes=5),
            ),
        )
    assert _check(s).failures == ()
    assert _check(s, NOW + timedelta(minutes=10)).failures == (ops_health.OPEN_ALERTS,)


def test_data_only_keeps_the_operations_rules_out_of_the_exit_code(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    _alert(s, "pick_guard", NOW - timedelta(hours=1))
    app = cli.make_app(settings=lambda: s, clock=lambda: NOW)
    result = CliRunner().invoke(app, ["health", "--check", "--data-only"])
    assert "open_alerts" not in result.output.split("health check failed:")[-1].splitlines()[0]
    assert "open alerts: 1" in result.output
