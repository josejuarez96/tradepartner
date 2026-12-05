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
    assert ledger_cmd.resolve_forecast(Mock(), p, at.replace(hour=19), Settings()) is None
    assert not read.called
    assert ledger_cmd.resolve_forecast(Mock(), p, at, Settings()) == 1
    assert ledger_cmd.resolve_forecast(Mock(), p, at + timedelta(days=3), Settings()) == 1
    assert read.call_args.args[-1] == at
    read.return_value = {"AAA": {}, "SPY": {date(2026, 12, 7): (10.0, 10.0)}}
    assert ledger_cmd.resolve_forecast(Mock(), p, at, Settings()) is None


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
        assert ledger_cmd.resolve_forecast(conn, p, at, Settings()) is None
        assert ledger_cmd.resolve_forecast(conn, p, at + timedelta(days=1), Settings()) is None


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
    monkeypatch.setattr(
        ledger_cmd,
        "_forecast_prices",
        lambda conn, p, entry, exit_, at: {
            p.ticker: {entry: (10.0, 11.0 if p.book == "slow" else 9.0)},
            "SPY": {entry: (10.0, 10.0)},
        },
    )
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
    blank = replace(p, probability=None)
    early = at.replace(hour=15)
    assert ledger_cmd.unresolved_reason(blank, early) == "pending"
    assert ledger_cmd.unresolved_reason(blank, early, cast(Mock, Mock()), Settings()) == "pending"
    assert ledger_cmd._forecast_result(cast(Mock, Mock()), blank, early, Settings()) == (
        None,
        "pending",
    )


def _delisted_store(
    conn: object,
    *,
    reason: str,
    exchange: str = "NYSE",
    known_late: bool = False,
    last_bar: bool = True,
) -> None:
    import duckdb

    from tradepartner.store.schema import init_schema

    assert isinstance(conn, duckdb.DuckDBPyConnection)
    init_schema(conn)
    entry, end, exit_ = date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 9)
    old = datetime(2020, 1, 1, tzinfo=UTC)
    filed = session_close(end)
    known = session_close(exit_) + timedelta(hours=1) if known_late else filed
    for name, venue in (("AAA", exchange), ("SPY", "NYSE")):
        conn.execute(
            "INSERT INTO listings (security_id, ticker, exchange, valid_from, known_at, "
            "ingested_at, source, provenance) VALUES (?, ?, ?, '2020-01-01', ?, ?, 'x', "
            "'snapshot')",
            [name, name, venue, old, old],
        )
        for day, close in ((entry, 10.0), (end, 10.0), (exit_, 11.0 if name == "SPY" else 10.0)):
            if name == "AAA" and (day == exit_ or (day == end and not last_bar)):
                continue
            conn.execute(
                "INSERT INTO prices_daily (security_id, session, open, high, low, close, "
                "volume, known_at, ingested_at, source, provenance) "
                "VALUES (?, ?, 10, 11, 10, ?, 1000, ?, ?, 'x', 'bar')",
                [name, day, close, session_close(day), session_close(day)],
            )
    conn.execute(
        "INSERT INTO delistings (security_id, form, class_title, exchange, filed_at, "
        "effective_on, known_at, ingested_at, source, provenance) VALUES "
        "('AAA', '25', 'Common Stock', ?, ?, ?, ?, ?, 'x', 'filing')",
        [exchange, filed, end, known, known],
    )
    conn.execute(
        "INSERT INTO delisting_reasons VALUES ('AAA','25','Common Stock',?,?,?,'8-K',"
        "'acc','eightk_item',?,?,?,'x','filing')",
        [exchange, filed, reason, filed, filed, filed],
    )
    if reason == "merger_acquisition":
        conn.execute(
            "INSERT INTO mergers (security_id, kind, acquirer_security_id, acquiree_symbol, "
            "acquiree_cusip, acquirer_symbol, acquirer_cusip, share_ratio, cash_per_share, "
            "effective_date, process_date, payable_date, source_action_id, known_at, "
            "ingested_at, source, provenance) VALUES "
            "('AAA','cash',NULL,'AAA','1','Q','2',NULL,12.0,?,?,NULL,'m1',?,?,"
            "'alpaca','action')",
            [end, end, filed, filed],
        )


@pytest.mark.parametrize(
    ("reason", "expected"), [("performance_failure", 0), ("merger_acquisition", 1)]
)
def test_delisting_inside_horizon_is_valued(
    reason: str, expected: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    import duckdb

    p = _prediction(horizon=3)
    at = session_close(date(2026, 12, 9))
    with duckdb.connect(":memory:") as conn:
        _delisted_store(conn, reason=reason)
        assert ledger_cmd.resolve_forecast(conn, p, at, Settings()) == expected
        assert ledger_cmd.resolve_forecast(conn, p, at - timedelta(seconds=1), Settings()) is None


def test_delisting_known_after_exit_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    import duckdb

    p = _prediction(horizon=3)
    at = session_close(date(2026, 12, 9))
    with duckdb.connect(":memory:") as conn:
        _delisted_store(conn, reason="performance_failure", known_late=True)
        assert ledger_cmd.resolve_forecast(conn, p, at, Settings()) is None
        assert ledger_cmd.unresolved_reason(p, at, conn, Settings()) == "no_data"
        later = at + timedelta(days=1)
        assert ledger_cmd.resolve_forecast(conn, p, later, Settings()) is None
        conn.execute("UPDATE delistings SET known_at = filed_at WHERE security_id = 'AAA'")
        assert ledger_cmd.resolve_forecast(conn, p, at, Settings()) == 0


def test_unvalued_delisting_has_separate_reason_and_count(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager
    from types import SimpleNamespace

    import duckdb

    p = _prediction(horizon=3)
    at = session_close(date(2026, 12, 9))
    defaults = Settings()
    with duckdb.connect(":memory:") as conn:
        _delisted_store(conn, reason="performance_failure", exchange="OTC")
        assert ledger_cmd.resolve_forecast(conn, p, at, Settings()) is None
        assert ledger_cmd.unresolved_reason(p, at, conn, defaults) == "delisted_unvalued"
        original = ledger_cmd._forecast_prices
        reads = 0

        def counted(
            connection: duckdb.DuckDBPyConnection,
            prediction: lg.Prediction,
            entry: date,
            exit_: date,
            cutoff: datetime,
        ) -> dict[str, dict[date, tuple[float, float]]]:
            nonlocal reads
            reads += 1
            return original(connection, prediction, entry, exit_, cutoff)

        monkeypatch.setattr(ledger_cmd, "_forecast_prices", counted)
        monkeypatch.setattr(lg, "predictions", lambda directory: [p])

        @contextmanager
        def store(_: object) -> Iterator[duckdb.DuckDBPyConnection]:
            yield conn

        monkeypatch.setattr(ledger_cmd, "read_store", store)
        lines: list[str] = []
        settings = SimpleNamespace(
            store=SimpleNamespace(path=tmp_path / "store.duckdb"),
            master=defaults.master,
            backtest=defaults.backtest,
            explore=defaults.explore,
        )
        ledger_cmd.score_book(
            settings=lambda: cast(Settings, settings),
            clock=lambda: at,
            out=lines.append,
            book="slow",
        )
        assert reads == 1
        assert any("delisted_unvalued=1" in line for line in lines if line.startswith("all:"))


def test_delisting_without_adjusted_last_bar_is_unvalued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import duckdb

    p = _prediction(horizon=3)
    at = session_close(date(2026, 12, 9))
    settings = Settings()
    with duckdb.connect(":memory:") as conn:
        _delisted_store(conn, reason="performance_failure")
        monkeypatch.setattr(
            ledger_cmd,
            "_forecast_prices",
            lambda conn, p, entry, exit_, at: {
                "AAA": {entry: (10.0, 10.0)},
                "SPY": {entry: (10.0, 10.0), exit_: (10.0, 11.0)},
            },
        )
        assert ledger_cmd.resolve_forecast(conn, p, at, Settings()) is None
        assert ledger_cmd.unresolved_reason(p, at, conn, settings) == "delisted_unvalued"


def test_delisting_factor_applies_to_adjusted_last_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import duckdb

    p = _prediction(horizon=3)
    at = session_close(date(2026, 12, 9))
    end = date(2026, 12, 8)
    with duckdb.connect(":memory:") as conn:
        _delisted_store(conn, reason="performance_failure")
        monkeypatch.setattr(
            ledger_cmd,
            "_forecast_prices",
            lambda conn, p, entry, exit_, at: {
                "AAA": {entry: (10.0, 10.0), end: (20.0, 20.0)},
                "SPY": {entry: (10.0, 10.0), exit_: (10.0, 11.0)},
            },
        )
        # Raw last close is 10; the NYSE shock factor 0.7 applies to adjusted 20.
        assert ledger_cmd.resolve_forecast(conn, p, at, Settings()) == 1


def test_default_settings_value_failure_and_merger_alike() -> None:
    import duckdb

    p = _prediction(horizon=3)
    at = session_close(date(2026, 12, 9))
    for reason, expected in (("performance_failure", 0), ("merger_acquisition", 1)):
        with duckdb.connect(":memory:") as conn:
            _delisted_store(conn, reason=reason)
            assert ledger_cmd.resolve_forecast(conn, p, at, Settings()) == expected
            assert ledger_cmd.unresolved_reason(p, at, conn, Settings()) != "delisted_unvalued"


def test_forked_delisting_does_not_stop_other_forecasts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager
    from dataclasses import replace

    import duckdb

    from tradepartner.store.asof import ForkedChainError

    forked = _prediction(horizon=3)
    normal = replace(forked, security_id="BBB", ticker="BBB")
    at = session_close(date(2026, 12, 9))
    with duckdb.connect(":memory:") as conn:
        _delisted_store(conn, reason="performance_failure")
        prices = ledger_cmd._forecast_prices

        def forecast_prices(
            connection: duckdb.DuckDBPyConnection,
            prediction: lg.Prediction,
            entry: date,
            exit_: date,
            cutoff: datetime,
        ) -> dict[str, dict[date, tuple[float, float]]]:
            if prediction.ticker == "BBB":
                return {
                    "BBB": {entry: (10.0, 10.0), exit_: (10.0, 12.0)},
                    "SPY": {entry: (10.0, 10.0), exit_: (10.0, 11.0)},
                }
            return prices(connection, prediction, entry, exit_, cutoff)

        monkeypatch.setattr(ledger_cmd, "_forecast_prices", forecast_prices)

        def fork(*args: object) -> None:
            raise ForkedChainError("AAA forks")

        monkeypatch.setattr(ledger_cmd, "merger_exit_frame", fork)
        monkeypatch.setattr(lg, "predictions", lambda directory: [forked, normal])

        @contextmanager
        def store(_: object) -> Iterator[duckdb.DuckDBPyConnection]:
            yield conn

        monkeypatch.setattr(ledger_cmd, "read_store", store)
        lines: list[str] = []
        settings = Settings()
        ledger_cmd.score_book(
            settings=lambda: settings, clock=lambda: at, out=lines.append, book="slow"
        )
        assert any(
            "n=1 unresolved=1 (delisted_unvalued=1)" in line
            for line in lines
            if line.startswith("all:")
        )


def test_none_policy_uses_adjusted_last_close_and_one_read_per_forecast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager
    from dataclasses import replace

    import duckdb

    p = _prediction(horizon=3)
    missing = replace(p, security_id="BBB", ticker="BBB")
    at = session_close(date(2026, 12, 9))
    settings = Settings().model_copy(
        update={
            "explore": Settings().explore.model_copy(update={"delisting_failure_return": "none"})
        }
    )
    with duckdb.connect(":memory:") as conn:
        _delisted_store(conn, reason="performance_failure")
        original = ledger_cmd._forecast_prices
        reads = 0

        def counted(
            connection: duckdb.DuckDBPyConnection,
            prediction: lg.Prediction,
            entry: date,
            exit_: date,
            cutoff: datetime,
        ) -> dict[str, dict[date, tuple[float, float]]]:
            nonlocal reads
            reads += 1
            if prediction.ticker == "BBB":
                return {}
            prices = original(connection, prediction, entry, exit_, cutoff)
            prices["AAA"][date(2026, 12, 8)] = (20.0, 20.0)
            return prices

        monkeypatch.setattr(ledger_cmd, "_forecast_prices", counted)
        assert ledger_cmd.resolve_forecast(conn, p, at, settings) == 1
        reads = 0
        monkeypatch.setattr(lg, "predictions", lambda directory: [p, missing])

        @contextmanager
        def store(_: object) -> Iterator[duckdb.DuckDBPyConnection]:
            yield conn

        monkeypatch.setattr(ledger_cmd, "read_store", store)
        lines: list[str] = []
        ledger_cmd.score_book(
            settings=lambda: settings, clock=lambda: at, out=lines.append, book="slow"
        )
        assert reads == 2
        assert any(line.startswith("all: n=1 unresolved=1 (no_data=1)") for line in lines)
