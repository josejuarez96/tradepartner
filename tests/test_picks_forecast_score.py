"""Probability scoring uses only outcomes available when each forecast was made."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest

from tradepartner.calendar import session_close
from tradepartner.config import Settings
from tradepartner.picks import ledger as lg
from tradepartner.picks import ledger_cmd
from tradepartner.picks.score import Forecast, score_forecasts


def _forecast(p: float, y: int, made: int, resolved: int) -> Forecast:
    return Forecast(
        p,
        y,
        datetime(2026, 11, made, tzinfo=UTC),
        datetime(2026, 11, resolved, tzinfo=UTC),
        "slow",
        "pick",
    )


def test_hand_computed_scores_and_prior_base_rate() -> None:
    rows = [_forecast(0.8, 1, 4, 6), _forecast(0.4, 0, 9, 11), _forecast(0.6, 0, 10, 13)]
    result = score_forecasts(rows, (0.0, 0.5, 1.0))
    assert result.n == 3
    assert result.brier == pytest.approx((0.04 + 0.16 + 0.36) / 3)
    assert result.log_loss == pytest.approx(-sum((math.log(0.8), math.log(0.6), math.log(0.4))) / 3)
    assert result.half_brier == pytest.approx(0.25)
    assert result.half_log_loss == pytest.approx(math.log(2))
    # At the third forecast only the first outcome has resolved; the second resolves later.
    assert result.base_brier == pytest.approx((0.25 + 1.0 + 1.0) / 3)
    assert result.base_log_loss == pytest.approx((-math.log(0.5) - 2 * math.log(1e-6)) / 3)
    assert [(b.n, b.observed) for b in result.reliability] == [(1, 0.0), (2, 0.5)]


def _prediction(*, asof: date = date(2026, 12, 4), horizon: int = 1) -> lg.Prediction:
    return lg.Prediction(
        "r",
        "slow",
        asof,
        datetime(2026, 12, 4, 20, tzinfo=UTC),
        "AAA",
        "AAA",
        "analyst",
        "s",
        "v",
        "long",
        horizon,
        "SPY",
        0.7,
        "",
        "",
        "m",
        "p",
    )


def test_unresolved_horizon_and_late_close_excluded(monkeypatch: pytest.MonkeyPatch) -> None:
    p = _prediction()
    at = session_close(date(2026, 12, 7))
    read = Mock(
        return_value={
            "AAA": {date(2026, 12, 7): (10.0, 11.0)},
            "SPY": {date(2026, 12, 7): (10.0, 10.0)},
        }
    )
    monkeypatch.setattr(ledger_cmd, "_forecast_prices", read)
    assert ledger_cmd.resolve_forecast(Mock(), p, at.replace(hour=19)) is None
    assert not read.called
    assert ledger_cmd.resolve_forecast(Mock(), p, at) == 1
    assert ledger_cmd.resolve_forecast(Mock(), p, at + timedelta(days=3)) == 1
    assert read.call_args.args[-1] == at
    read.return_value = {"AAA": {}, "SPY": {date(2026, 12, 7): (10.0, 10.0)}}
    assert ledger_cmd.resolve_forecast(Mock(), p, at) is None


def test_base_rate_excludes_future_and_same_time_resolutions() -> None:
    rows = [_forecast(0.8, 1, 4, 11), _forecast(0.8, 0, 9, 11)]
    result = score_forecasts(rows, (0.0, 1.0))
    assert result.base_brier == pytest.approx(0.25)
    assert result.base_log_loss == pytest.approx(math.log(2))


def test_price_known_after_exit_close_is_not_used() -> None:
    import duckdb

    from tradepartner.store.schema import init_schema

    p = _prediction()
    entry = date(2026, 12, 7)
    at = session_close(entry)
    with duckdb.connect(":memory:") as conn:
        init_schema(conn)
        old = datetime(2020, 1, 1, tzinfo=UTC)
        for name in ("AAA", "SPY"):
            conn.execute(
                "INSERT INTO listings (security_id, ticker, exchange, valid_from, known_at, "
                "ingested_at, source, provenance) VALUES (?, ?, 'NYSE', '2020-01-01', ?, ?, "
                "'x', 'snapshot')",
                [name, name, old, old],
            )
            known = at if name == "SPY" else at.replace(hour=at.hour + 1)
            close = 10.0 if name == "SPY" else 12.0
            conn.execute(
                "INSERT INTO prices_daily (security_id, session, open, high, low, close, "
                "volume, known_at, ingested_at, source, provenance) "
                "VALUES (?, ?, 10, 12, 10, ?, 1000, ?, ?, 'x', 'bar')",
                [name, entry, close, known, known],
            )
        assert ledger_cmd.resolve_forecast(conn, p, at) is None
        assert ledger_cmd.resolve_forecast(conn, p, at + timedelta(days=1)) is None


def test_score_command_splits_books_and_statuses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager
    from dataclasses import replace
    from types import SimpleNamespace

    slow = _prediction()
    fast = replace(slow, book="fast", ticker="BBB", security_id="BBB", source="analyst_pass")
    monkeypatch.setattr(
        lg, "predictions", lambda directory: [fast] if directory.name == "fast" else [slow]
    )

    @contextmanager
    def store(_: object) -> Iterator[Mock]:
        yield Mock()

    monkeypatch.setattr(ledger_cmd, "read_store", store)
    monkeypatch.setattr(ledger_cmd, "resolve_forecast", lambda conn, p, now: int(p.book == "slow"))
    lines: list[str] = []
    settings = SimpleNamespace(store=SimpleNamespace(path=tmp_path / "store.duckdb"))
    ledger_cmd.score_book(
        settings=lambda: cast(Settings, settings),
        clock=lambda: datetime(2026, 12, 9, tzinfo=UTC),
        out=lines.append,
        book="all",
    )
    assert any(line.startswith("all: n=2 unresolved=0") for line in lines)
    assert any(line.startswith("book fast: n=1") for line in lines)
    assert any(line.startswith("book slow: n=1") for line in lines)
    assert any(line.startswith("status pick: n=1") for line in lines)
    assert any(line.startswith("status analyst_pass: n=1") for line in lines)


def test_unresolved_reasons_are_split() -> None:
    p = _prediction()
    at = session_close(date(2026, 12, 7))
    assert ledger_cmd.unresolved_reason(p, at.replace(hour=15)) == "pending"
    assert ledger_cmd.unresolved_reason(p, at) == "no_data"
    from dataclasses import replace

    assert ledger_cmd.unresolved_reason(replace(p, comparison="QQQ"), at) == "unsupported"
