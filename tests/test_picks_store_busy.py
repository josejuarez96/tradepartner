"""The pick book under store contention (#3939): another process holds the store's write lock.

A child process opens the tmp store read-write, which takes DuckDB's real file lock, and
holds it until told to let go. Nothing here sends an order anywhere but a FakeBroker."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from test_picks_guard import Desk, hold, make_desk

from tradepartner.adapters.broker import Side
from tradepartner.config import Settings
from tradepartner.picks import guard, journal

_HOLD = (
    "import duckdb, sys\n"
    "conn = duckdb.connect(sys.argv[1])\n"
    "print('locked', flush=True)\n"
    "sys.stdin.read()\n"
    "conn.close()\n"
)


@contextmanager
def store_locked(path: str) -> Iterator[subprocess.Popen[str]]:
    """Hold `path`'s write lock from another process until the block ends (or `release`)."""
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLD, path],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "locked"
        yield proc
    finally:
        release(proc)


def release(proc: subprocess.Popen[str]) -> None:
    """Let the holder close its connection and exit (idempotent)."""
    if proc.poll() is None:
        assert proc.stdin is not None
        proc.stdin.close()
        proc.wait(timeout=30)


def waiting(settings: Settings, seconds: int) -> Settings:
    """`settings` with `store.lock_retry_seconds` set to `seconds`."""
    store = settings.store.model_copy(update={"lock_retry_seconds": seconds})
    return settings.model_copy(update={"store": store})


def desk(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait: int, **env: str
) -> Desk:
    return make_desk(waiting(settings, wait), tmp_path, monkeypatch, **env)


def store_busy_rows(d: Desk) -> list[dict[str, object]]:
    return [r for r in journal.rows(d.dir) if r.get("code") == journal.REFUSED_STORE_BUSY]


def test_a_hard_loss_is_liquidated_while_another_process_holds_the_store(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = desk(settings, tmp_path, monkeypatch, 1, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 10.0)
    with store_locked(settings.store.path):
        code, out = d.run()
    assert code == 0, out
    assert "hard loss line crossed" in out and "store busy" in out and "unverified" in out
    sent = {(o.symbol, o.side): o.quantity for o in d.broker.open_orders()}
    assert sent == {("AAA", Side.SELL): 10.0}
    liq = [r for r in journal.rows(d.dir) if r.get("code") == journal.LIQUIDATION]
    assert [r["store_checked"] for r in liq] == [False]
    assert guard.derive(d.rows(), guard.GuardConfig()).cause == guard.HARD_LOSS


def test_a_liquidation_with_the_store_free_records_it_was_checked(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = desk(settings, tmp_path, monkeypatch, 1, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 10.0)
    code, out = d.run()
    assert code == 0 and "store busy" not in out, out
    liq = [r for r in journal.rows(d.dir) if r.get("code") == journal.LIQUIDATION]
    assert [r["store_checked"] for r in liq] == [True]


def test_reconcile_waits_for_the_lock_then_succeeds(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = desk(settings, tmp_path, monkeypatch, 60)
    assert d.run()[0] == 0  # one sent order, so reconcile reads the store's splits
    with store_locked(settings.store.path) as proc:
        timer = threading.Timer(1.5, release, [proc])
        timer.start()
        started = time.monotonic()
        try:
            code, out = d.do("reconcile")
        finally:
            timer.cancel()
        waited = time.monotonic() - started
    assert code == 0 and "no breaks" in out, out
    assert waited >= 1.0  # it waited for the holder rather than failing at once
    assert not guard.derive(d.rows(), guard.GuardConfig()).engaged


def test_a_lock_timeout_in_reconcile_is_a_clear_refusal_without_a_break(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = desk(settings, tmp_path, monkeypatch, 1)
    assert d.run()[0] == 0
    with store_locked(settings.store.path):
        code, out = d.do("reconcile")
    assert code == 1 and "the store is busy" in out and "held its write lock for 1s" in out
    assert "Traceback" not in out and "IO Error" not in out
    assert not guard.derive(d.rows(), guard.GuardConfig()).engaged


def test_a_lock_timeout_in_the_gate_refuses_without_engaging_the_switch(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = desk(settings, tmp_path, monkeypatch, 1)
    assert d.run()[0] == 0  # a sent order: the gate's reconcile reads the store
    orders = len(d.broker.open_orders())
    with store_locked(settings.store.path):
        code, out = d.run()
    assert code == 1 and "the store is busy" in out and "kill switch is unchanged" in out, out
    assert "run_failed" not in out
    assert not guard.derive(d.rows(), guard.GuardConfig()).engaged
    assert len(d.broker.open_orders()) == orders
    assert len(store_busy_rows(d)) == 1
    assert d.run()[0] == 0  # the store is free again: the next run goes ahead


def test_a_lock_timeout_reading_the_list_facts_refuses_without_engaging(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = desk(settings, tmp_path, monkeypatch, 1)  # nothing sent yet: the gate reads no store
    with store_locked(settings.store.path):
        code, out = d.run()
    assert code == 1 and "the store is busy" in out, out
    assert "run_failed" not in out
    state = guard.derive(d.rows(), guard.GuardConfig())
    assert not state.engaged
    assert [r["type"] for r in d.rows()] == ["equity", "run_start", "run_end"]
    assert d.broker.open_orders() == []
    assert len(store_busy_rows(d)) == 1


def test_a_dry_run_under_a_lock_timeout_writes_no_journal_row(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = desk(settings, tmp_path, monkeypatch, 1)
    with store_locked(settings.store.path):
        code, out = d.run(send=False)
    assert code == 1 and "the store is busy" in out
    assert store_busy_rows(d) == []


def test_under_a_busy_store_a_name_below_the_books_own_quantity_is_not_sold(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.adapters.fake_broker import SetPosition

    # the book filled 100; an unseen 1:10 reverse split makes it 10, another book holds 50
    d = desk(settings, tmp_path, monkeypatch, 1, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 100.0)
    d.broker.apply_account(SetPosition("AAA", 60.0))
    with store_locked(settings.store.path):
        code, out = d.run()
    assert code == 0 and "ATTENTION AAA: not liquidating while the store is busy" in out, out
    assert d.broker.open_orders() == []


def test_a_lock_timeout_after_the_list_is_stored_engages_run_failed(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.picks import commands, ledger_cmd

    d = desk(settings, tmp_path, monkeypatch, 1)
    calls = {"n": 0}
    real = commands.read_store

    @contextmanager
    def busy_on_second(s: Settings) -> Iterator[object]:
        calls["n"] += 1
        if calls["n"] == 2:  # the ledger's write pass, after the list is stored
            raise commands.StoreBusy("refused: the store is busy: test")
        with real(s) as conn:
            yield conn

    monkeypatch.setattr(ledger_cmd, "read_store", busy_on_second)
    code, out = d.run()
    assert calls["n"] == 2
    assert code == 1 and "run_failed" in out, out
    assert guard.derive(d.rows(), guard.GuardConfig()).cause == guard.RUN_FAILED
    assert d.broker.open_orders() == []
