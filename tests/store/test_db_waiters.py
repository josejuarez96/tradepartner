"""#4042: waiter files (data-processing v2 spec req 8).

`open_for_write` and `open_read_only(retry=True)` write `<store>.waiters/<pid>` while
they wait on another process's lock and remove it on success, timeout and exception.
The holder is a real subprocess (DuckDB's lock conflict is cross-process only).
"""

# ruff: noqa: SIM117 - nested withs keep the lock holder visibly outside the assertion
from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from tradepartner.config import Settings
from tradepartner.store import db
from tradepartner.store.db import (
    StoreLockedError,
    live_waiters,
    open_for_write,
    open_read_only,
    process_start_token,
    waiters_dir,
)

_HOLDER = (
    "import duckdb, sys, time\n"
    "conn = duckdb.connect(sys.argv[1])\n"
    "print('held', flush=True)\n"
    "time.sleep(float(sys.argv[2]))\n"
)


@contextmanager
def writer_held(path: Path, seconds: float) -> Iterator[None]:
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(path), str(seconds)], stdout=subprocess.PIPE, text=True
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "held"
        yield
    finally:
        proc.wait(timeout=30)


@pytest.fixture
def store_path(tmp_path: Path) -> Path:
    path = tmp_path / "s.duckdb"
    duckdb.connect(str(path)).close()
    return path


def _settings(path: Path, retry: int = 20, writer: int = 300) -> Settings:
    return Settings(
        _env_file=None,
        store={
            "path": str(path),
            "lock_retry_seconds": retry,
            "writer_lock_retry_seconds": writer,
        },
    )


def _files(settings: Settings) -> list[str]:
    d = waiters_dir(settings)
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def _record(settings: Settings, name: str, body: str | None = None, age: float = 0) -> Path:
    d = waiters_dir(settings)
    d.mkdir(exist_ok=True)
    path = d / name
    path.write_text(body if body is not None else json.dumps({"pid": name, "start": None}))
    if age:
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
    return path


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


# -- creation and removal ---------------------------------------------------------


def test_waiting_writer_leaves_a_file_and_removes_it_on_success(store_path: Path) -> None:
    settings = _settings(store_path)
    seen: list[str] = []
    with writer_held(store_path, 1.0):
        with open_for_write(settings, on_wait=lambda _: seen.extend(_files(settings))) as conn:
            conn.execute("SELECT 1")
            assert _files(settings) == []  # gone once the lock is held
    assert seen == [str(os.getpid())]


def test_waiter_file_names_the_pid_and_its_start_token(store_path: Path) -> None:
    settings = _settings(store_path)
    captured: list[dict[str, object]] = []

    def on_wait(_: str) -> None:
        captured.append(json.loads((waiters_dir(settings) / str(os.getpid())).read_text()))

    with writer_held(store_path, 1.0), open_for_write(settings, on_wait=on_wait):
        pass
    assert captured[0]["pid"] == os.getpid()
    assert captured[0]["start"] == process_start_token(os.getpid())


def test_retrying_reader_leaves_a_file_and_removes_it_on_success(store_path: Path) -> None:
    settings = _settings(store_path)
    seen: list[str] = []
    with (
        writer_held(store_path, 1.0),
        open_read_only(settings, retry=True, on_wait=lambda _: seen.extend(_files(settings))),
    ):
        assert _files(settings) == []
    assert seen == [str(os.getpid())]


def test_file_removed_on_timeout_writer_and_reader(store_path: Path) -> None:
    settings = _settings(store_path, retry=1)
    seen: list[str] = []
    note = lambda _: seen.extend(_files(settings))  # noqa: E731
    with writer_held(store_path, 3.0):
        with pytest.raises(StoreLockedError), open_for_write(settings, on_wait=note):
            pass
        assert _files(settings) == []
        with pytest.raises(StoreLockedError), open_read_only(settings, retry=True, on_wait=note):
            pass
        assert _files(settings) == []
    assert seen == [str(os.getpid())] * 2


def test_file_removed_when_an_exception_escapes_the_wait(store_path: Path) -> None:
    settings = _settings(store_path)

    def boom(_: str) -> None:
        assert _files(settings) == [str(os.getpid())]
        raise RuntimeError("boom")

    with writer_held(store_path, 1.0):
        with pytest.raises(RuntimeError, match="boom"), open_for_write(settings, on_wait=boom):
            pass
        assert _files(settings) == []
        with (
            pytest.raises(RuntimeError, match="boom"),
            open_read_only(settings, retry=True, on_wait=boom),
        ):
            pass
        assert _files(settings) == []


def test_file_removed_on_keyboard_interrupt(store_path: Path) -> None:
    settings = _settings(store_path)

    def interrupt(_: str) -> None:
        raise KeyboardInterrupt

    with writer_held(store_path, 1.0):
        with pytest.raises(KeyboardInterrupt), open_for_write(settings, on_wait=interrupt):
            pass
    assert _files(settings) == []


def test_exception_in_the_body_after_the_lock_leaves_no_file(store_path: Path) -> None:
    settings = _settings(store_path)
    with writer_held(store_path, 1.0), pytest.raises(ValueError), open_for_write(settings):
        raise ValueError("body")
    assert _files(settings) == []


def test_uncontended_and_non_retrying_opens_write_nothing(store_path: Path) -> None:
    settings = _settings(store_path)
    with open_for_write(settings):
        pass
    with open_read_only(settings, retry=True):
        pass
    assert not waiters_dir(settings).exists()
    with writer_held(store_path, 1.0):
        with pytest.raises(StoreLockedError), open_read_only(settings):
            pass
    assert not waiters_dir(settings).exists()


def test_a_non_lock_io_error_leaves_no_file(tmp_path: Path) -> None:
    bad = tmp_path / "notadb.duckdb"
    bad.write_text("this is not a duckdb file")
    settings = _settings(bad)
    with pytest.raises(duckdb.Error), open_for_write(settings):
        pass
    assert not waiters_dir(settings).exists()


def test_two_waits_in_one_process_share_the_file_until_the_last_ends(store_path: Path) -> None:
    settings = _settings(store_path)
    first, second = db._WaiterFile(settings), db._WaiterFile(settings)
    first.start()
    second.start()
    assert _files(settings) == [str(os.getpid())]
    first.clear()
    assert _files(settings) == [str(os.getpid())]
    second.clear()
    second.clear()  # idempotent
    assert _files(settings) == []


def test_concurrent_waiters_in_threads_balance(store_path: Path) -> None:
    settings = _settings(store_path)

    def one() -> None:
        w = db._WaiterFile(settings)
        for _ in range(20):
            w.start()
            w.clear()

    threads = [threading.Thread(target=one) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert _files(settings) == []
    assert db._waiter_counts == {}


# -- a waiter-file failure never reaches the caller ---------------------------------


def test_unwritable_waiters_path_degrades_to_no_waiter(store_path: Path) -> None:
    settings = _settings(store_path)
    waiters_dir(settings).write_text("a regular file where the directory should be")
    heard: list[str] = []
    with writer_held(store_path, 1.0), open_for_write(settings, on_wait=heard.append) as conn:
        assert conn.execute("SELECT 1").fetchone() == (1,)
    assert len(heard) == 1  # the wait itself behaved as ever
    assert live_waiters(settings) == ()


def test_disk_full_on_write_degrades_to_no_waiter(
    store_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(store_path)

    def full(self: Path, *args: object, **kwargs: object) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(Path, "write_text", full)
    with writer_held(store_path, 1.0), open_for_write(settings) as conn:
        assert conn.execute("SELECT 1").fetchone() == (1,)
    with writer_held(store_path, 1.0), open_read_only(settings, retry=True) as conn:
        assert conn.execute("SELECT 1").fetchone() == (1,)


def test_ps_failure_degrades_to_a_file_without_a_token(
    store_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(store_path)
    monkeypatch.setattr(db, "_own_start_token", None)

    def no_ps(*args: object, **kwargs: object) -> object:
        raise FileNotFoundError("ps")

    monkeypatch.setattr(subprocess, "run", no_ps)
    seen: list[dict[str, object]] = []

    def on_wait(_: str) -> None:
        seen.append(json.loads((waiters_dir(settings) / str(os.getpid())).read_text()))

    with writer_held(store_path, 1.0), open_for_write(settings, on_wait=on_wait):
        pass
    assert seen[0]["start"] is None


def test_unwritable_removal_is_swallowed(store_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(store_path)

    def deny(self: Path, *args: object, **kwargs: object) -> None:
        raise PermissionError(errno.EACCES, "denied")

    monkeypatch.setattr(Path, "unlink", deny)
    with writer_held(store_path, 1.0), open_for_write(settings) as conn:
        assert conn.execute("SELECT 1").fetchone() == (1,)


# -- reading: dead pids, pid reuse, age ---------------------------------------------


def test_a_live_waiter_is_listed_and_self_is_excluded(store_path: Path) -> None:
    settings = _settings(store_path)
    parent = os.getppid()
    _record(settings, str(parent), json.dumps({"pid": parent, "start": None}))
    _record(settings, str(os.getpid()))
    assert live_waiters(settings) == (parent,)
    assert live_waiters(settings, exclude_pid=parent) == (os.getpid(),)


def test_a_dead_pid_is_ignored(store_path: Path) -> None:
    settings = _settings(store_path)
    dead = _dead_pid()
    _record(settings, str(dead))
    assert live_waiters(settings) == ()


def test_a_reused_pid_with_another_start_time_is_ignored(store_path: Path) -> None:
    settings = _settings(store_path)
    parent = os.getppid()
    token = process_start_token(parent)
    assert token is not None
    _record(settings, str(parent), json.dumps({"pid": parent, "start": token}))
    assert live_waiters(settings) == (parent,)
    _record(settings, str(parent), json.dumps({"pid": parent, "start": "Mon Jan  1 00:00:00 2001"}))
    assert live_waiters(settings) == ()


def test_an_old_file_is_removed_even_when_the_pid_is_alive(store_path: Path) -> None:
    settings = _settings(store_path, retry=10, writer=300)
    parent = os.getppid()
    old = _record(settings, str(parent), age=400)
    assert live_waiters(settings) == ()
    assert not old.exists()
    fresh = _record(settings, str(parent), age=200)
    assert live_waiters(settings) == (parent,)
    assert fresh.exists()


def test_stale_age_follows_the_longer_of_the_two_waits(store_path: Path) -> None:
    settings = _settings(store_path, retry=900, writer=300)
    path = _record(settings, str(os.getppid()), age=400)
    assert live_waiters(settings) == (os.getppid(),)
    assert path.exists()


def test_junk_in_the_directory_is_tolerated(store_path: Path) -> None:
    settings = _settings(store_path)
    parent = os.getppid()
    _record(settings, str(parent), "{not json")
    _record(settings, "notapid", "x")
    _record(settings, "0", "x")
    _record(settings, "-5", "x")
    _record(settings, "99999999999999999999", "x")
    (waiters_dir(settings) / "subdir").mkdir()
    assert live_waiters(settings) == (parent,)


def test_missing_directory_means_no_waiters(store_path: Path) -> None:
    assert live_waiters(_settings(store_path)) == ()


def test_now_must_be_tz_aware_and_a_future_file_is_not_old(store_path: Path) -> None:
    settings = _settings(store_path)
    _record(settings, str(os.getppid()))
    with pytest.raises(ValueError):
        live_waiters(settings, now=datetime(2026, 12, 8, 12, 0, tzinfo=UTC).replace(tzinfo=None))
    assert live_waiters(settings, now=datetime.now(UTC) - timedelta(hours=1)) == (os.getppid(),)
