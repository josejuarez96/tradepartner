"""#3961: the opt-in per-name cap and inverse-volatility sizing in the engine's plan."""

from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any

import polars as pl
import pytest

from backtest import test_engine, test_engine_hold, test_engine_short
from backtest.fake_provider import FakeProvider
from tradepartner.backtest import engine
from tradepartner.backtest.engine import plan
from tradepartner.backtest.strategies import SignalResult, Strategy
from tradepartner.calendar import all_sessions, session_close
from tradepartner.config import Settings

T0 = test_engine_short.T0
#: The three sessions a lookback of 2 reads: W[2] is the read session T0.
W = [s for s in all_sessions() if s <= T0][-3:]

#: A: returns +0.1, -0.1 (sigma sqrt(0.02)); B: +0.05, -0.05 (sigma sqrt(0.005), half of
#: A's); C is flat (sigma 0); D has a bar only on the read session (no history).
PATHS: dict[str, list[tuple[date, float]]] = {
    "A": [(W[0], 100.0), (W[1], 110.0), (W[2], 99.0)],
    "B": [(W[0], 100.0), (W[1], 105.0), (W[2], 99.75)],
    "C": [(test_engine_short.HISTORY_START, 100.0)],
    "D": [(W[2], 100.0)],
}


def _settings(**portfolio: Any) -> Settings:
    return Settings(
        _env_file=None,
        strategy={"top_fraction": 1.0},
        portfolio={"vol_lookback_sessions": 2, **portfolio},
        costs={"per_side_bps": 0.0, "sensitivity_per_side_bps": [0.0]},
    )


def _scores(monkeypatch: pytest.MonkeyPatch, names: list[str]) -> None:
    ranked = {sid: float(len(names) - i) for i, sid in enumerate(names)}

    def score(*args: Any) -> SignalResult:
        return SignalResult(dict(ranked), {}, {})

    strategy = Strategy((), lambda *args: None, score, (), (), "strategy")  # type: ignore[arg-type]
    monkeypatch.setattr(engine, "signal_for", lambda family: strategy)


def _provider(bars: pl.DataFrame, names: list[str]) -> FakeProvider:
    return FakeProvider(prices=bars, raw=bars, members={T0: names}, benchmarks={})


def _bars(paths: dict[str, list[tuple[date, float]]] = PATHS) -> pl.DataFrame:
    return test_engine_short._bars(paths)


def _targets(provider: FakeProvider, settings: Settings) -> dict[str, float]:
    return plan(provider, settings, T0, "momentum").targets


def test_defaults_leave_the_equal_book_and_add_no_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    _scores(monkeypatch, ["A", "B", "C", "D"])
    got = plan(_provider(_bars(), list("ABCD")), _settings(), T0, "momentum")
    assert got.targets == {"A": 0.25, "B": 0.25, "C": 0.25, "D": 0.25}
    assert "n_excluded_vol_history" not in got.counts


def test_inverse_vol_sizes_by_one_over_sigma_and_counts_the_exclusions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A and B stay (sigma ratio 2 : 1, so weights 1/3 and 2/3 of the 1.0 book); C (sigma 0)
    and D (one bar) leave it, each counted once."""
    _scores(monkeypatch, ["A", "B", "C", "D"])
    got = plan(_provider(_bars(), list("ABCD")), _settings(sizing="inverse_vol"), T0, "momentum")
    assert got.targets == pytest.approx({"A": 1 / 3, "B": 2 / 3})
    assert math.fsum(got.targets.values()) <= 1.0
    assert got.counts["n_excluded_vol_history"] == 1
    assert got.counts["n_excluded_vol_zero"] == 1


def test_inverse_vol_then_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """B's 2/3 is cut to 0.5 and the 1/6 excess goes to A: 0.5 / 0.5."""
    _scores(monkeypatch, ["A", "B"])
    got = _targets(_provider(_bars(), list("AB")), _settings(sizing="inverse_vol", max_weight=0.5))
    assert got == pytest.approx({"A": 0.5, "B": 0.5})


def test_cap_alone_on_the_equal_book_and_the_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    _scores(monkeypatch, ["A", "B", "C", "D"])
    provider = _provider(_bars(), list("ABCD"))
    assert _targets(provider, _settings(max_weight=0.25)) == {k: 0.25 for k in "ABCD"}
    with pytest.raises(ValueError, match="cannot be met"):
        _targets(provider, _settings(max_weight=0.2))


def test_inverse_vol_reads_no_bar_after_the_read_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """No look-ahead: wild later bars, and a revision of an in-window bar known only after
    the read, leave the weights unchanged."""
    _scores(monkeypatch, ["A", "B"])
    settings = _settings(sizing="inverse_vol")
    clean = _bars()
    base = _targets(_provider(clean, list("AB")), settings)

    later = [s for s in all_sessions() if T0 < s <= T0 + timedelta(days=20)]
    future = pl.DataFrame(
        [
            (sid, s, p, p, session_close(s))
            for sid in "AB"
            for s, p in zip(later, _swing(later), strict=True)
        ],
        schema=clean.schema,
        orient="row",
    )
    revised = pl.DataFrame(
        [("A", W[1], 500.0, 500.0, session_close(T0) + timedelta(days=1))],
        schema=clean.schema,
        orient="row",
    )
    changed = pl.concat([clean, future, revised])
    assert _targets(_provider(changed, list("AB")), settings) == base


def _swing(sessions: list[date]) -> list[float]:
    return [50.0 if i % 2 else 400.0 for i, _ in enumerate(sessions)]


def test_options_are_refused_where_they_do_not_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    _scores(monkeypatch, ["A", "B"])
    provider = _provider(_bars(), list("AB"))
    with pytest.raises(ValueError, match="long-only"):
        _targets(
            provider,
            Settings(
                _env_file=None,
                strategy={"top_fraction": 1.0},
                portfolio={"side": "long_short", "net_exposure": 0.0, "max_weight": 0.5},
                costs={"per_side_bps": 0.0, "sensitivity_per_side_bps": [0.0]},
            ),
        )
    with pytest.raises(ValueError, match="long-only"):
        _targets(
            provider,
            Settings(
                _env_file=None,
                strategy={"top_fraction": 1.0, "weighting": "hold"},
                portfolio={"sizing": "inverse_vol"},
                costs={"per_side_bps": 0.0, "sensitivity_per_side_bps": [0.0]},
            ),
        )
    with pytest.raises(ValueError, match="buy/hold buffer"):
        _targets(
            provider,
            Settings(
                _env_file=None,
                strategy={"top_fraction": 0.5, "hold_top_fraction": 1.0},
                portfolio={"max_weight": 0.5},
                costs={"per_side_bps": 0.0, "sensitivity_per_side_bps": [0.0]},
            ),
        )


def test_named_defaults_reproduce_the_twin_run_to_the_last_bit() -> None:
    """Existing results are byte-identical: the twin with the new keys named at their
    defaults has the pinned run digests (the same fixture `test_engine_hold` pins)."""
    base = test_engine._twin_settings().model_dump()
    base["portfolio"] = {**base["portfolio"], "max_weight": 0.0, "sizing": "equal"}
    settings = Settings(_env_file=None, **base)
    results = test_engine_hold._twin_results(settings)
    digests = {level: test_engine._run_digest(result) for level, result in results.items()}
    assert digests == test_engine.TWIN_RUN_DIGESTS


def test_options_are_refused_over_explicit_weights(monkeypatch: pytest.MonkeyPatch) -> None:
    """The `external` family passes explicit weights through; a cap or sizing over them is
    refused, never silently ignored."""

    def score(*args: Any) -> SignalResult:
        return SignalResult({"A": 1.0, "B": 1.0}, {}, {}, targets={"A": 0.5, "B": 0.5})

    strategy = Strategy((), lambda *args: None, score, (), (), "strategy")  # type: ignore[arg-type]
    monkeypatch.setattr(engine, "signal_for", lambda family: strategy)
    provider = _provider(_bars(), list("AB"))
    assert _targets(provider, _settings()) == {"A": 0.5, "B": 0.5}
    with pytest.raises(ValueError, match="explicit weights"):
        _targets(provider, _settings(max_weight=0.5))
    with pytest.raises(ValueError, match="explicit weights"):
        _targets(provider, _settings(sizing="inverse_vol"))
