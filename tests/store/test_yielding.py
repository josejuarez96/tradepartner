"""#4042: `may_start_batch`, the maintenance yield predicate (data-processing v2 req 8)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tradepartner.backtest import quiet
from tradepartner.config import Settings
from tradepartner.config_data import MaintenanceConfig
from tradepartner.store.yielding import may_start_batch

NY = ZoneInfo("America/New_York")


def _settings() -> Settings:
    return Settings(_env_file=None)


def _open(day: date) -> datetime | None:
    """A fake XNYS: every weekday is a session opening 09:30 ET."""
    if day.weekday() >= 5:
        return None
    return datetime(day.year, day.month, day.day, 9, 30, tzinfo=NY).astimezone(UTC)


def _ny(y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=NY).astimezone(UTC)


def _may(now: datetime, waiters: tuple[int, ...] = ()) -> bool:
    return may_start_batch(now, _settings(), waiters, session_open=_open)


def test_free_midday_with_no_waiters_may_start() -> None:
    assert _may(_ny(2026, 12, 8, 12, 0))  # Tuesday noon, between paper and ingest


def test_inside_configured_interval_may_not_start() -> None:
    assert not _may(_ny(2026, 12, 8, 18, 30))  # the 18:30 ingest
    assert not _may(_ny(2026, 12, 8, 16, 0))  # start inclusive
    assert not _may(_ny(2026, 12, 8, 20, 59))
    assert _may(_ny(2026, 12, 8, 21, 0))  # end exclusive
    assert _may(_ny(2026, 12, 8, 15, 59))


def test_inside_paper_interval_may_not_start() -> None:
    interval = quiet.paper_interval(date(2026, 12, 8), _settings(), True, _open(date(2026, 12, 8)))
    assert interval is not None
    assert not _may(interval.start)
    assert not _may(interval.start + (interval.end - interval.start) / 2)
    assert _may(interval.start - timedelta(seconds=1))
    assert _may(interval.end)


def test_weekend_has_no_quiet_interval() -> None:
    assert _may(_ny(2026, 12, 5, 18, 30))  # Saturday


def test_live_waiter_blocks_even_when_free() -> None:
    now = _ny(2026, 12, 8, 12, 0)
    assert _may(now)
    assert not _may(now, (4242,))


@pytest.mark.parametrize(("spring", "day"), [(True, date(2026, 3, 9)), (False, date(2026, 11, 2))])
def test_dst_boundaries_follow_local_wall_clock(spring: bool, day: date) -> None:
    """The Monday after each change: 16:00-21:00 local is inside, 15:59 and 21:00 are not,
    whichever UTC offset the day carries."""
    assert not _may(_ny(day.year, day.month, day.day, 16, 0))
    assert not _may(_ny(day.year, day.month, day.day, 20, 59))
    assert _may(_ny(day.year, day.month, day.day, 21, 0))
    assert _may(_ny(day.year, day.month, day.day, 15, 59))


def test_dst_transition_day_itself() -> None:
    """Sunday 2026-03-08 (spring forward) and 2026-11-01 (fall back) are not quiet
    weekdays, so a start is allowed at 18:30 local; the next Monday is quiet again."""
    assert _may(_ny(2026, 3, 8, 18, 30))
    assert _may(_ny(2026, 11, 1, 18, 30))
    assert not _may(_ny(2026, 11, 2, 18, 30))


def test_naive_now_is_refused() -> None:
    naive = datetime(2026, 12, 8, 12, 0, tzinfo=UTC).replace(tzinfo=None)
    with pytest.raises(ValueError, match="tz-aware"):
        may_start_batch(naive, _settings(), (), session_open=_open)


def test_real_calendar_path_runs_without_a_fake() -> None:
    """The default session reader is the real XNYS calendar, holiday included
    (2026-12-25 is closed but its paper interval and the configured one still hold)."""
    now = _ny(2026, 12, 25, 18, 30)
    assert not may_start_batch(now, _settings(), ())
    assert may_start_batch(_ny(2026, 12, 8, 12, 0), _settings(), ())


def test_maintenance_config_defaults_and_validation() -> None:
    cfg = MaintenanceConfig()
    assert (cfg.batch_ciks, cfg.batch_max_rows, cfg.batch_max_lock_seconds) == (200, 2_000_000, 30)
    assert (cfg.batch_max_seconds, cfg.duckdb_memory_limit, cfg.duckdb_threads) == (120, "2GB", 4)
    assert (cfg.duckdb_temp_limit, cfg.disk_headroom_gb) == ("2GB", 2)
    with pytest.raises(ValueError):
        MaintenanceConfig(duckdb_memory_limit="lots")
    with pytest.raises(ValueError):
        MaintenanceConfig(batch_ciks=0)
