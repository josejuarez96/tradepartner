"""The EDGAR request pace is shared across processes (#3544)."""

from __future__ import annotations

import multiprocessing
import time
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from tradepartner.adapters import edgar_raw
from tradepartner.config import Settings

USES_SHARED_EDGAR_PACE = True

_INTERVAL = 0.1
# The two-process test uses a longer interval and a looser 0.8x floor than the
# issue's 0.1 s and 0.9x: a loaded machine delays a process 50 ms between its
# stamp and its recorded send time, which is the test's noise, not the pace's.
_PROC_INTERVAL = 0.4
_SENDS = 6
_URL = "https://data.sec.gov/x"


def _worker(lock_path: str, start_at: float, out: Any) -> None:
    """Send ten paced GETs (spawned process: its own limiter), report times."""
    from tradepartner.adapters import edgar_raw as raw

    time.sleep(max(0.0, start_at - time.time()))
    times = []
    for _ in range(_SENDS):
        raw._wait_to_send(_PROC_INTERVAL, "GET", _URL, Path(lock_path))
        times.append(time.time())
    out.put(times)


def test_two_processes_share_the_pace(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    out = ctx.Queue()
    lock = str(tmp_path / "rate.lock")
    start_at = time.time() + 3.0
    procs = [ctx.Process(target=_worker, args=(lock, start_at, out)) for _ in range(2)]
    for p in procs:
        p.start()
    sends = sorted(t for _ in procs for t in out.get(timeout=60))
    for p in procs:
        p.join(timeout=30)
    assert len(sends) == 2 * _SENDS
    gaps = [b - a for a, b in pairwise(sends)]
    assert min(gaps) >= 0.8 * _PROC_INTERVAL


def test_shared_rate_limit_off_creates_no_file(tmp_path: Path, settings: Settings) -> None:
    lock = tmp_path / "off" / "rate.lock"
    off = settings.model_copy(
        update={
            "edgar": settings.edgar.model_copy(
                update={"shared_rate_limit": False, "rate_lock_path": str(lock)}
            )
        }
    )
    assert edgar_raw.shared_lock_path(off) is None
    edgar_raw._wait_to_send(0.0, "GET", _URL, edgar_raw.shared_lock_path(off))
    assert not lock.exists()
    assert not lock.parent.exists()


def test_shared_rate_limit_on_returns_configured_path(tmp_path: Path, settings: Settings) -> None:
    lock = tmp_path / "rate.lock"
    on = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"rate_lock_path": str(lock)})}
    )
    assert edgar_raw.shared_lock_path(on) == lock


def test_default_lock_path_is_one_machine_wide_file() -> None:
    from tradepartner.config_edgar import EdgarConfig

    path = Path(EdgarConfig().rate_lock_path)
    assert path == Path.home() / ".cache" / "tradepartner" / "edgar-rate.lock"
    assert EdgarConfig().shared_rate_limit is True


def test_unwritable_lock_dir_falls_back_and_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")  # a parent that is a file: mkdir fails
    monkeypatch.setattr(edgar_raw, "shared_limit_fallbacks", 0)
    limiter = edgar_raw._RateLimiter()
    limiter.wait(0.0, blocker / "sub" / "rate.lock")
    limiter.wait(0.0, blocker / "sub" / "rate.lock")
    assert edgar_raw.shared_limit_fallbacks == 2
    assert limiter._last_request_monotonic is not None  # in-process pace kept


def test_future_stamp_waits_at_most_one_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = tmp_path / "rate.lock"
    limiter = edgar_raw._RateLimiter()
    limiter.wait(_INTERVAL, lock)
    lock.write_bytes(edgar_raw._STAMP.pack(time.time() + 100_000.0))
    slept: list[float] = []
    monkeypatch.setattr(edgar_raw.time, "sleep", slept.append)
    limiter.wait(_INTERVAL, lock)
    assert slept == [pytest.approx(_INTERVAL)]


def test_short_or_garbage_stamp_counts_as_no_last_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = tmp_path / "rate.lock"
    slept: list[float] = []
    monkeypatch.setattr(edgar_raw.time, "sleep", slept.append)
    limiter = edgar_raw._RateLimiter()
    for content in (b"abc", edgar_raw._STAMP.pack(float("nan"))):
        lock.write_bytes(content)
        limiter.wait(_INTERVAL, lock)
    assert slept == []


def test_stopped_lock_holder_falls_back_within_the_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process stopped while holding the flock must not stall the others."""
    import fcntl
    import os

    lock = tmp_path / "rate.lock"
    monkeypatch.setattr(edgar_raw, "shared_limit_fallbacks", 0)
    holder = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        started = time.monotonic()
        edgar_raw._RateLimiter().wait(0.05, lock)
        assert time.monotonic() - started < 5 * 0.05 * edgar_raw._LOCK_WAIT_INTERVALS
    finally:
        os.close(holder)
    assert edgar_raw.shared_limit_fallbacks == 1
