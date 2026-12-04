"""`discovery nightly|status|ping` (#3809): isolated steps, deduplicated alerts, heartbeat."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pytest
from typer.testing import CliRunner

from tradepartner import cli, heartbeat
from tradepartner.config import Settings
from tradepartner.discovery import nightly as nt
from tradepartner.execution.alerts import Alerter
from tradepartner.store.journal import alerts_for
from tradepartner.store.schema import init_schema

NOW = datetime(2026, 12, 4, 23, 30, tzinfo=UTC)  # 18:30 ET Friday
SESSION = date(2026, 12, 4)
URL = "https://hc-ping.example.com/discovery-secret"


def _store(s: Settings) -> None:
    with duckdb.connect(s.store.path) as conn:
        init_schema(conn)


def _alert_count(s: Settings, step: str) -> int:
    with duckdb.connect(s.store.path, read_only=True) as conn:
        return len(
            alerts_for(conn, kind="run_failed", session=SESSION, book_id=nt._alert_token(step))
        )


@pytest.fixture(autouse=True)
def _no_notification(monkeypatch: pytest.MonkeyPatch) -> None:
    """No real macOS notification from a test."""
    monkeypatch.setattr(Alerter, "_macos", lambda self, kind, message: None)


@pytest.fixture
def pings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def fake(url: str, timeout: float) -> httpx.Response:
        calls.append(url)
        return httpx.Response(200, request=httpx.Request("GET", url))

    monkeypatch.setattr(heartbeat, "_get", fake)
    return calls


def _hb(tmp_path: Path, **kw: Any) -> Settings:
    return Settings(
        _env_file=None,
        store={"path": str(tmp_path / "store.duckdb"), "lock_retry_seconds": 0},
        alerts={"channels": ["store", "macos"]},
        **kw,
    )


def _boom() -> str:
    raise RuntimeError("ledger chain broken")


def test_one_failing_step_alerts_and_the_rest_still_run(tmp_path: Path, pings: list[str]) -> None:
    s = _hb(tmp_path, alert_heartbeat_url_discovery=URL)
    _store(s)
    ran: list[str] = []
    steps = [
        ("first", lambda: ran.append("first") or "fine"),
        ("resolve slow", _boom),
        ("last", lambda: ran.append("last") or "fine"),
    ]
    out: list[str] = []
    res = nt.nightly(s, lambda: NOW, out.append, steps=steps)
    assert [r.ok for r in res] == [True, False, True] and ran == ["first", "last"]
    assert _alert_count(s, "resolve slow") == 1
    assert pings == [URL + "/fail"]


def test_a_rerun_writes_nothing_new_and_alerts_once(tmp_path: Path, pings: list[str]) -> None:
    s = _hb(tmp_path)
    _store(s)
    steps = [("resolve slow", _boom)]
    nt.nightly(s, lambda: NOW, lambda _: None, steps=steps)
    state = tmp_path / "data" / nt.STATE_NAME
    before = state.stat().st_mtime_ns
    nt.nightly(s, lambda: NOW.replace(hour=23, minute=45), lambda _: None, steps=steps)
    assert _alert_count(s, "resolve slow") == 1
    assert state.stat().st_mtime_ns == before


def test_all_steps_ok_pings_the_plain_url(tmp_path: Path, pings: list[str]) -> None:
    s = _hb(tmp_path, alert_heartbeat_url_discovery=URL)
    nt.nightly(s, lambda: NOW, lambda _: None, steps=[("a", lambda: "ok")])
    assert pings == [URL]


def test_an_unwritable_alert_does_not_stop_the_run(tmp_path: Path, pings: list[str]) -> None:
    s = _hb(tmp_path)  # no store file with a journal: the alert cannot be journaled
    ran: list[str] = []
    steps = [("x", _boom), ("y", lambda: ran.append("y") or "ok")]
    out: list[str] = []
    res = nt.nightly(s, lambda: NOW, out.append, steps=steps)
    assert ran == ["y"] and not res[0].ok
    assert any("could not be written" in line for line in out)


def test_the_default_steps_run_on_an_empty_store_and_back_up(tmp_path: Path) -> None:
    s = _hb(tmp_path)
    _store(s)
    (tmp_path / "data" / "picks").mkdir(parents=True)
    (tmp_path / "data" / "picks" / "ledger.jsonl").write_text('{"a":1}\n')
    out: list[str] = []
    res = nt.nightly(s, lambda: NOW, out.append)
    assert all(r.ok for r in res), out
    names = [r.name for r in res]
    assert names[:2] == ["resolve slow", "resolve fast"] and "screens" in names
    assert (tmp_path / "backups/records/files/data/picks/ledger.jsonl").is_file()
    again = nt.nightly(s, lambda: NOW, lambda _: None)
    assert all(r.ok for r in again)


def test_status_line_is_ok_after_a_clean_nightly_and_attention_otherwise(tmp_path: Path) -> None:
    s = _hb(tmp_path)
    _store(s)
    healthy, line = nt.status_line(s, lambda: NOW)
    assert not healthy and "nightly never ran" in line and line.startswith("discovery ATTENTION")
    (tmp_path / "data" / "picks").mkdir(parents=True)
    (tmp_path / "data" / "picks" / "ledger.jsonl").write_text('{"a":1}\n')
    nt.nightly(s, lambda: NOW, lambda _: None)
    healthy, line = nt.status_line(s, lambda: NOW)
    assert healthy and line.startswith("discovery OK") and "records backup 1 file(s)" in line
    stale, text = nt.status_line(s, lambda: datetime(2026, 12, 20, 23, 0, tzinfo=UTC))
    assert not stale and "days old" in text
    nt.nightly(s, lambda: NOW, lambda _: None, steps=[("resolve slow", _boom)])
    failed, text = nt.status_line(s, lambda: NOW)
    assert not failed and "FAILED (resolve slow)" in text
    assert json.loads((tmp_path / "data" / nt.STATE_NAME).read_text())["failed"] == ["resolve slow"]


def test_heartbeat_jobs_desk_and_note_use_their_own_urls(tmp_path: Path, pings: list[str]) -> None:
    s = _hb(
        tmp_path,
        alert_heartbeat_url_desk="https://hc.example/desk",
        alert_heartbeat_url_note="https://hc.example/note",
    )
    assert heartbeat.ping(s, "desk", ok=True) and heartbeat.ping(s, "note", ok=False)
    assert heartbeat.ping(s, "discovery", ok=True) is False  # unset: no request
    assert pings == ["https://hc.example/desk", "https://hc.example/note/fail"]


def test_cli_ping_and_status_and_nightly(tmp_path: Path, pings: list[str]) -> None:
    s = _hb(tmp_path, alert_heartbeat_url_note="https://hc.example/note")
    _store(s)
    app = cli.make_app(settings=lambda: s, clock=lambda: NOW)
    runner = CliRunner()
    assert runner.invoke(app, ["discovery", "ping", "note", "--fail"]).exit_code == 0
    assert pings == ["https://hc.example/note/fail"]
    assert runner.invoke(app, ["discovery", "ping", "paper"]).exit_code == 2
    assert runner.invoke(app, ["discovery", "status"]).exit_code == 1  # never ran
    assert runner.invoke(app, ["discovery", "nightly"]).exit_code == 0
    assert runner.invoke(app, ["discovery", "status"]).exit_code == 1  # backup empty: nothing held


def test_a_failure_line_is_scrubbed_of_secrets(tmp_path: Path, pings: list[str]) -> None:
    s = _hb(tmp_path, alert_heartbeat_url_discovery=URL)
    _store(s)

    def leak() -> str:
        raise RuntimeError(f"bad call to {URL}")

    out: list[str] = []
    nt.nightly(s, lambda: NOW, out.append, steps=[("resolve slow", leak)])
    assert out and all("discovery-secret" not in line for line in out)


def test_a_corrupt_state_file_never_stops_the_ping_or_status(
    tmp_path: Path, pings: list[str]
) -> None:
    s = _hb(tmp_path, alert_heartbeat_url_discovery=URL)
    _store(s)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / nt.STATE_NAME).write_text("{not json")
    healthy, line = nt.status_line(s, lambda: NOW)
    assert not healthy and "unreadable" in line
    nt.nightly(s, lambda: NOW, lambda _: None, steps=[("a", lambda: "ok")])
    assert pings == [URL]
    assert _alert_count(s, "state file") == 1
    nt.nightly(s, lambda: NOW, lambda _: None, steps=[("a", lambda: "ok")])
    assert _alert_count(s, "state file") == 1  # the state was rewritten; no second alert


def test_trading_day_command_exits_0_on_a_session_and_3_on_a_holiday(tmp_path: Path) -> None:
    s = _hb(tmp_path)
    runner = CliRunner()
    for now, code in (
        (NOW, 0),  # Friday 2026-12-04
        (datetime(2026, 12, 25, 23, 30, tzinfo=UTC), 3),  # Christmas
        (datetime(2026, 12, 5, 23, 30, tzinfo=UTC), 3),  # Saturday
    ):
        app = cli.make_app(settings=lambda: s, clock=lambda now=now: now)
        assert runner.invoke(app, ["discovery", "trading-day"]).exit_code == code


def test_an_unreadable_backup_manifest_gives_the_attention_line(tmp_path: Path) -> None:
    s = _hb(tmp_path)
    _store(s)
    nt.nightly(s, lambda: NOW, lambda _: None, steps=[("a", lambda: "ok")])
    manifest = tmp_path / "backups" / "records" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("{torn")
    healthy, line = nt.status_line(s, lambda: NOW)
    assert not healthy and line.startswith("discovery ATTENTION") and "manifest" in line


def test_a_failed_state_write_is_a_failed_result_an_alert_and_a_fail_ping(
    tmp_path: Path, pings: list[str]
) -> None:
    s = _hb(tmp_path, alert_heartbeat_url_discovery=URL)
    _store(s)
    (tmp_path / "data").write_text("a file where the state folder should be")
    out: list[str] = []
    res = nt.nightly(s, lambda: NOW, out.append, steps=[("a", lambda: "ok")])
    assert [r.name for r in res if not r.ok] == ["record outcome"]
    assert _alert_count(s, "record outcome") == 1
    assert pings == [URL + "/fail"]


# --- the nightly tells the truth (#3940) ---------------------------------------


def _stop_fast(tmp_path: Path) -> None:
    from tradepartner.picks import guard

    guard.append(tmp_path / "data" / "picks" / "fast", "fast", "stop", NOW, reason="drill")


def test_an_engaged_switch_makes_the_guard_step_attention_and_the_nightly_not_ok(
    tmp_path: Path, pings: list[str]
) -> None:
    s = _hb(tmp_path, alert_heartbeat_url_discovery=URL)
    _store(s)
    _stop_fast(tmp_path)
    out: list[str] = []
    res = nt.nightly(s, lambda: NOW, out.append)
    by_name = {r.name: r for r in res}
    fast = by_name["guard fast"]
    assert fast.attention and not fast.ok and "ENGAGED (manual)" in fast.detail
    assert by_name["guard slow"].ok and not by_name["guard slow"].attention
    assert any(line.startswith("ATTN guard fast:") for line in out)
    state = json.loads((tmp_path / "data" / nt.STATE_NAME).read_text())
    assert state["attention"] == ["guard fast"] and state["failed"] == []
    assert pings == [URL + "/fail"]
    assert _alert_count(s, "guard fast") == 0  # the stop alerted when it was written
    healthy, line = nt.status_line(s, lambda: NOW)
    assert not healthy and line.startswith("discovery ATTENTION")
    assert "ATTENTION (guard fast)" in line and "ATTENTION fast: kill switch ENGAGED" in line


def test_the_nightly_command_exits_1_on_an_engaged_switch(tmp_path: Path, pings: list[str]) -> None:
    s = _hb(tmp_path)
    _store(s)
    _stop_fast(tmp_path)
    app = cli.make_app(settings=lambda: s, clock=lambda: NOW)
    result = CliRunner().invoke(app, ["discovery", "nightly"])
    assert result.exit_code == 1 and "ATTN guard fast" in result.output


def test_a_step_whose_records_failed_is_failed_not_ok(tmp_path: Path, pings: list[str]) -> None:
    s = _hb(tmp_path)
    _store(s)

    def swallowed() -> str:
        raise RuntimeError("fast: snapshot written; execution rows not recorded (IOException)")

    res = nt.nightly(s, lambda: NOW, lambda _: None, steps=[("journal fast", swallowed)])
    assert not res[0].ok and not res[0].attention
    healthy, line = nt.status_line(s, lambda: NOW)
    assert not healthy and "FAILED (journal fast)" in line


def test_desk_alert_command_writes_one_run_failed_alert_per_day(
    tmp_path: Path, pings: list[str]
) -> None:
    s = _hb(tmp_path)
    _store(s)
    app = cli.make_app(settings=lambda: s, clock=lambda: NOW)
    runner = CliRunner()
    args = ["discovery", "alert", "desk", "--book", "fast", "--message", "exited 1"]
    first = runner.invoke(app, args)
    assert first.exit_code == 0 and "alert: stored" in first.output, first.output
    assert runner.invoke(app, args).exit_code == 0
    with duckdb.connect(s.store.path, read_only=True) as conn:
        rows = alerts_for(conn, kind="run_failed", session=SESSION, book_id="deskfast")
    assert len(rows) == 1 and rows[0].message == "desk run failed (book fast): exited 1"
    assert runner.invoke(app, ["discovery", "alert", "paper", "--message", "x"]).exit_code == 2


def test_desk_alert_without_a_store_still_delivers(tmp_path: Path, pings: list[str]) -> None:
    s = _hb(tmp_path)  # no store file
    app = cli.make_app(settings=lambda: s, clock=lambda: NOW)
    result = CliRunner().invoke(app, ["discovery", "alert", "desk", "--message", "x"])
    assert result.exit_code == 0 and "delivered without the store" in result.output
    assert not Path(s.store.path).exists()


def test_the_backup_covers_both_pick_locations(tmp_path: Path) -> None:
    s = _hb(tmp_path)
    _store(s)
    code = tmp_path / "data" / "picks" / "fast"
    desk = tmp_path / "picks" / "fast"
    code.mkdir(parents=True)
    (desk / "archive" / "run-1").mkdir(parents=True)
    (desk / "files").mkdir()
    (desk / "journal").mkdir()
    (code / "sent.jsonl").write_text('{"a":1}\n')
    (desk / "archive" / "run-1" / "manifest.json").write_text('{"sealed": true}')
    (desk / "files" / "2026-12-03.run-1.csv").write_text("ticker,weight\nAAA,0.05\n")
    (desk / "journal" / "2026-12-03.run-1.md").write_text("journal\n")
    res = nt.nightly(s, lambda: NOW, lambda _: None)
    assert all(r.ok for r in res)
    held = tmp_path / "backups/records/files"
    assert (held / "data/picks/fast/sent.jsonl").is_file()
    assert (held / "picks/fast/archive/run-1/manifest.json").read_text() == '{"sealed": true}'
    assert (held / "picks/fast/files/2026-12-03.run-1.csv").is_file()
    assert (held / "picks/fast/journal/2026-12-03.run-1.md").is_file()
    again = nt.nightly(s, lambda: NOW, lambda _: None)
    assert all(r.ok for r in again)


def test_the_backup_warns_when_there_is_no_desk_folder_beside_the_store(tmp_path: Path) -> None:
    s = _hb(tmp_path)
    _store(s)
    assert "WARNING no desk folder" in nt._backup_step(s, lambda: NOW, nt.DiscoveryConfig())
