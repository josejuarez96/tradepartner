"""`discovery nightly|status|ping` (#3809): isolated steps, deduplicated alerts, heartbeat."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pytest
from typer.testing import CliRunner

from tradepartner import cli, heartbeat
from tradepartner.calendar import all_sessions, last_completed_session, session_close
from tradepartner.config import Settings
from tradepartner.discovery import commands as discovery_commands
from tradepartner.discovery import nightly as nt
from tradepartner.discovery import screens
from tradepartner.execution.alerts import Alerter
from tradepartner.picks import reconcile
from tradepartner.picks.rules import PicksConfig
from tradepartner.store.journal import alerts_for
from tradepartner.store.schema import init_schema

NOW = datetime(2026, 12, 4, 23, 30, tzinfo=UTC)  # 18:30 ET Friday
SESSION = date(2026, 12, 4)
URL = "https://hc-ping.example.com/discovery-secret"


def _store(s: Settings) -> None:
    Path(s.store.path).parent.mkdir(parents=True, exist_ok=True)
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


@pytest.fixture(autouse=True)
def _no_seed_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    """No screen is configured here: the seed screen needs prices this fixture store lacks.
    The screens step's own cases pass their files and the seed default directly."""
    monkeypatch.setenv("DISCOVERY_SCREENS", "[]")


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


def test_an_unwritable_alert_uses_fallback_and_does_not_stop_the_run(
    tmp_path: Path, pings: list[str]
) -> None:
    s = _hb(tmp_path)  # no store file with a journal: the alert cannot be journaled
    ran: list[str] = []
    steps = [("x", _boom), ("y", lambda: ran.append("y") or "ok")]
    out: list[str] = []
    res = nt.nightly(s, lambda: NOW, out.append, steps=steps)
    assert ran == ["y"] and not res[0].ok
    assert not any("could not be written" in line for line in out)


def test_alert_write_retries_after_delivery_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _hb(tmp_path)
    outcomes = iter(["not delivered (busy)", "stored"])
    calls: list[tuple[str, int]] = []

    def fake_raise(*args: object, **kwargs: Any) -> str:
        calls.append((str(kwargs["book_id"]), int(kwargs["store_wait_seconds"])))
        return next(outcomes)

    monkeypatch.setattr(nt, "raise_alert", fake_raise)
    assert not nt.alert_failure(s, lambda: NOW, "resolve slow", "broken")
    assert nt.alert_failure(s, lambda: NOW, "resolve slow", "broken")
    assert calls == [(nt._alert_token("resolve slow"), 30)] * 2


def test_busy_store_uses_other_alert_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _hb(tmp_path)
    monkeypatch.setattr(
        nt, "raise_alert", lambda *a, **k: "delivered without the store (busy) via macos"
    )
    assert nt.alert_failure(s, lambda: NOW, "resolve slow", "broken")


def test_the_default_steps_run_on_an_empty_store_and_back_up(tmp_path: Path) -> None:
    s = _hb(tmp_path)
    _store(s)
    (tmp_path / "data" / "picks").mkdir(parents=True)
    (tmp_path / "data" / "picks" / "ledger.jsonl").write_text('{"a":1}\n')
    out: list[str] = []
    res = nt.nightly(s, lambda: NOW, out.append)
    assert all(r.ok for r in res), [r.detail for r in res if not r.ok]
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


# --- screens (#3837): every configured screen runs for the latest session -----------------

CLOSES = {
    "SEC_SPY": [100.0 + 0.1 * i for i in range(120)],
    "SEC_A": [10.0] * 50 + [8.0] * 4 + [12.0] * 66,
    "SEC_B": [10.0] * 120,
}
SESSIONS = [d for d in all_sessions() if d >= date(2019, 1, 2)][:120]
SNOW = session_close(date(2019, 6, 21))  # Friday 16:00 ET
SNIGHT = last_completed_session(SNOW)  # so the latest completed session is Friday 2019-06-21
SCREEN = """
[screen]
id = "below-5"
top_n = 1
[screen.rank]
by = "dollar_volume"
order = "highest"

[[event]]
condition = "price_vs_sma"
n = 5
side = "below"

[comparison]
kind = "all_other"

[outcome]
horizons = [5]
"""


def _priced_store(s: Settings) -> None:
    known = datetime(2019, 1, 1, tzinfo=UTC)
    with duckdb.connect(s.store.path) as conn:
        init_schema(conn)
        for sid, closes in CLOSES.items():
            conn.execute(
                "INSERT INTO securities VALUES (?,?,?,?,?,?,?,?,FALSE)",
                [sid, "CIK" + sid, sid, sid == "SEC_SPY", known, known, "config", "snapshot"],
            )
            conn.execute(
                "INSERT INTO listings VALUES (?,?,?,?,?,?,?,?,?,FALSE)",
                [sid, sid[4:], "NYSE", "x", SESSIONS[0], known, known, "config", "snapshot"],
            )
            conn.execute(
                "INSERT INTO classifications VALUES (?,?,?,?,?,?,?,?,?)",
                [sid, 7372, "common", "common_default", known, known, "edgar", "filing", None],
            )
            for i, px in enumerate(closes):
                at = session_close(SESSIONS[i])
                conn.execute(
                    "INSERT INTO prices_daily VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    [sid, SESSIONS[i], px, px, px, px, 1_000_000, at, at, "alpaca", "bar"],
                )


def _screen_file(tmp_path: Path, name: str = "s.toml", screen_id: str = "below-5") -> Path:
    f = tmp_path / name
    f.write_text('name = "t"\n' + SCREEN.replace('id = "below-5"', f'id = "{screen_id}"'))
    return f


def _screen_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        store={"path": str(tmp_path / "store.duckdb"), "lock_retry_seconds": 0},
    )


def test_the_screens_step_runs_every_configured_screen_for_the_latest_session(
    tmp_path: Path,
) -> None:
    f = _screen_file(tmp_path)
    s = _screen_settings(tmp_path)
    _priced_store(s)
    names = dict(nt.default_steps(s, lambda: SNOW, nt.DiscoveryConfig(screens=[str(f)])))
    assert "screens" in names
    detail = names["screens"]()
    assert detail == f"1 screen(s) ok for {SNIGHT}"  # the latest completed session
    preview = discovery_commands.run_screen(s, lambda: SNOW, f, SNIGHT, save=False)
    assert preview.startswith(f"screen below-5 on {SNIGHT}: ")  # the event set of the day
    rows = screens.recorded(screens.screens_path(s.store.path), SNIGHT, "below-5")
    assert len(rows) == 1
    # a rerun records nothing new and still counts as ok
    assert names["screens"]() == f"1 screen(s) ok for {SNIGHT}"
    assert len(screens.recorded(screens.screens_path(s.store.path), SNIGHT)) == 1


def test_the_screens_step_reads_utc_under_a_new_york_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4159: the screens step opens the store itself to count the night's coverage. A New
    York-time shell must not move that TIMESTAMPTZ read off UTC, or the coverage gate reads
    the wrong night's bars."""
    import time

    s = _screen_settings(tmp_path)
    _priced_store(s)
    seen: list[datetime] = []
    real = screens.bar_coverage

    def spy(conn: duckdb.DuckDBPyConnection, *args: object, **kwargs: object) -> object:
        seen.append(conn.execute("SELECT max(known_at) FROM prices_daily").fetchone()[0])  # type: ignore[index]
        return real(conn, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(nt.screens, "bar_coverage", spy)
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        detail = nt._screens_step(s, lambda: SNOW, [str(_screen_file(tmp_path))])
    finally:
        monkeypatch.undo()
        time.tzset()
    assert seen and all(v.utcoffset() == timedelta(0) for v in seen), seen
    assert "ok for" in detail


def test_a_night_with_no_prices_landed_is_skipped_not_failed(tmp_path: Path) -> None:
    f = _screen_file(tmp_path)
    s = _screen_settings(tmp_path)
    _store(s)
    cfg = nt.DiscoveryConfig(screens=[str(f)])
    steps = dict(nt.default_steps(s, lambda: NOW, cfg))
    assert steps["screens"]() == f"skipped: no prices landed for {last_completed_session(NOW)}"


def test_a_partial_price_landing_fails_the_step(tmp_path: Path) -> None:
    f = _screen_file(tmp_path)
    s = _screen_settings(tmp_path)
    _priced_store(s)
    with duckdb.connect(s.store.path) as conn:
        # most names lack a bar on the night: under the coverage floor, but not zero
        conn.execute(
            "DELETE FROM prices_daily WHERE session = ? AND security_id IN (?, ?)",
            [SNIGHT, "SEC_A", "SEC_B"],
        )
    cfg = nt.DiscoveryConfig(screens=[str(f)])
    steps = dict(nt.default_steps(s, lambda: SNOW, cfg))
    with pytest.raises(RuntimeError, match="1 of 1 screen"):
        steps["screens"]()


def test_a_failed_screen_fails_the_step(tmp_path: Path) -> None:
    good = _screen_file(tmp_path, "good.toml")
    bad = tmp_path / "bad.toml"
    bad.write_text('name = "t"\n[screen]\nid = "broken"\n')  # no top_n, no rank
    s = _screen_settings(tmp_path)
    _priced_store(s)
    cfg = nt.DiscoveryConfig(screens=[str(good), str(bad)])
    steps = dict(nt.default_steps(s, lambda: SNOW, cfg))
    with pytest.raises(RuntimeError, match="1 of 2 screen"):
        steps["screens"]()
    assert screens.recorded(screens.screens_path(s.store.path), SNIGHT, "below-5")


# --- a damaged fills.jsonl (#3836) is an ATTENTION item naming the book -------------------


def _book_dir(s: Settings, book: str = "slow") -> Path:
    cfg = PicksConfig().select(book)
    assert not Path(cfg.data_dir).is_absolute()
    return Path(s.store.path).parent / cfg.data_dir / cfg.profile.subdir


def _reconcile_row(s: Settings, book: str, **extra: object) -> None:
    directory = _book_dir(s, book)
    directory.mkdir(parents=True, exist_ok=True)
    row = {"book": book, "ok": True, "breaks": [], **extra}
    (directory / reconcile.RESULTS).write_text(json.dumps(row) + "\n")
    last = json.loads((directory / reconcile.RESULTS).read_text().splitlines()[-1])
    assert last.get("fills_store") == extra.get("fills_store")


def test_status_names_a_damaged_fills_book_as_attention(tmp_path: Path) -> None:
    s = _hb(tmp_path)
    _store(s)
    _reconcile_row(s, "fast", fills_store="fills.jsonl is torn")
    healthy, line = nt.status_line(s, lambda: NOW)
    assert not healthy and line.startswith("discovery ATTENTION")
    assert "ATTENTION" in line and "fast" in line and "fills.jsonl is torn" in line
    _reconcile_row(s, "fast")
    _healthy, clean = nt.status_line(s, lambda: NOW)
    assert "fills.jsonl" not in clean


def test_the_nightly_marks_a_damaged_fills_book_attention(tmp_path: Path, pings: list[str]) -> None:
    s = _hb(tmp_path, alert_heartbeat_url_discovery=URL)
    _store(s)
    _reconcile_row(s, "slow", fills_store="fills.jsonl is torn")
    out: list[str] = []
    res = nt.nightly(s, lambda: NOW, out.append, steps=[("a", lambda: "ok")])
    assert any("ATTENTION" in line and "slow" in line for line in out)
    assert all(r.ok for r in res)  # an attention item, not a failed step
    healthy, line = nt.status_line(s, lambda: NOW)
    assert not healthy and "slow" in line and "fills.jsonl is torn" in line


def test_a_torn_fills_file_is_named_once_by_the_torn_reconcile_path(tmp_path: Path) -> None:
    s = _hb(tmp_path)
    _store(s)
    _reconcile_row(s, "slow")  # ok, so the guard step does not raise the store's torn file
    directory = _book_dir(s, "slow")
    (directory / reconcile.FILLS).write_text('{"book": "slow", "client_order_id": "o1", "sym')
    problems = nt.fills_attention(s)
    assert len(problems) == 1 and "slow" in problems[0] and "fills.jsonl" in problems[0]


def test_a_recorded_torn_store_is_named_even_when_the_reconcile_is_ok(tmp_path: Path) -> None:
    s = _hb(tmp_path)
    _store(s)
    _reconcile_row(s, "slow", ok=True, breaks=[], fills_store="fills.jsonl is torn: 1 line")
    (nt.picks_dir(s, PicksConfig().select("slow")) / reconcile.FILLS).parent.mkdir(
        parents=True, exist_ok=True
    )
    (nt.picks_dir(s, PicksConfig().select("slow")) / reconcile.FILLS).write_text("{torn")
    _healthy, line = nt.status_line(s, lambda: NOW)
    # the guard step also raises the same file's problem; the ATTENTION item is separate
    assert line.count("fills.jsonl is torn") >= 1
    assert [p for p in nt.fills_attention(s) if p.startswith("ATTENTION slow")]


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
