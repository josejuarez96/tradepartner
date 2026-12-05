"""Family-specific, point-in-time signal reads and pure scoring at one dispatch seam."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import lru_cache
from hashlib import sha256
from math import isfinite
from pathlib import Path
from typing import cast

import polars as pl

from tradepartner.backtest.provider import DataProvider, TurnoverInputs
from tradepartner.backtest.signals import (
    anchor_sessions,
    formation_sessions,
    gross_profitability,
    momentum,
    turnover_screen,
)
from tradepartner.backtest.signals_combined import combined_rank
from tradepartner.config import FAMILIES, HypothesisFamily, Settings
from tradepartner.store.jump_guard import drop_windows_with_jump


@dataclass(frozen=True)
class SignalResult:
    """Scores, declared exclusions and counts produced by one family."""

    scores: dict[str, float]
    exclusions: Mapping[str, tuple[str, ...]]
    counts: Mapping[str, int]
    targets: Mapping[str, float] | None = None


@dataclass(frozen=True)
class _MomentumRead:
    frame: pl.DataFrame
    turnover: TurnoverInputs | None = None
    formation: tuple[date, ...] = ()


@dataclass(frozen=True)
class _ProfitabilityRead:
    facts: pl.DataFrame
    sics: Mapping[str, int | None]


@dataclass(frozen=True)
class _CombinedRead:
    frame: pl.DataFrame
    facts: pl.DataFrame
    sics: Mapping[str, int | None]


#: One validated selections row: (known_at UTC, security_id, ticker, side, value).
_ExternalRow = tuple[datetime, str | None, str | None, str, float]


@dataclass(frozen=True)
class _ExternalRead:
    """The selection list in force at `t`: the rows of the latest `known_at <= t`."""

    stamp: datetime | None
    rows: tuple[_ExternalRow, ...]
    resolved: Mapping[str, str]
    weighted: bool


_Read = _MomentumRead | _ProfitabilityRead | _CombinedRead | _ExternalRead


@lru_cache(maxsize=16)
def _external_rows(path: str, digest: str, row_count: int) -> tuple[tuple[_ExternalRow, ...], bool]:
    """Load and validate a frozen selections file once per content identity.

    Each distinct `known_at` is one complete selection list (a snapshot): the list in
    force at `t` is the rows of the latest `known_at <= t`, so a name leaves the book
    when a later list omits it. Raises `ValueError` for a changed file, a wrong row
    count, a missing column, a naive or missing `known_at`, an unknown side, a non-finite
    value, a negative weight, a row naming neither or both of `security_id` and `ticker`,
    or one identifier listed twice in the same list."""
    source = Path(path)
    data = source.read_bytes()
    actual = sha256(data).hexdigest()
    if digest and actual != digest:
        raise ValueError(f"external selections SHA-256 changed: {path}")
    if source.suffix.lower() == ".csv":
        frame = pl.read_csv(source, try_parse_dates=True)
    elif source.suffix.lower() == ".parquet":
        frame = pl.read_parquet(source)
    else:
        raise ValueError("external selections must be CSV or parquet")
    if row_count and frame.height != row_count:
        raise ValueError(f"external selections row count changed: {path}")
    columns = set(frame.columns)
    if not {"known_at", "side"} <= columns or (
        "security_id" not in columns and "ticker" not in columns
    ):
        raise ValueError("external selections require known_at, security_id or ticker, and side")
    if ("weight" in columns) == ("score" in columns):
        raise ValueError("external selections require exactly one of weight or score")
    value_col = "weight" if "weight" in columns else "score"
    out: list[_ExternalRow] = []
    seen: set[tuple[datetime, str, str]] = set()
    for row in frame.iter_rows(named=True):
        stamp = row["known_at"]
        if not isinstance(stamp, datetime) or stamp.tzinfo is None:
            raise ValueError("external known_at must be a timezone-aware datetime")
        stamp = stamp.astimezone(UTC)
        side = str(row["side"]).lower()
        if side not in ("long", "short"):
            raise ValueError(f"external side must be long or short: {side}")
        raw_value = row[value_col]
        if raw_value is None:
            raise ValueError(f"external {value_col} is missing")
        value = float(raw_value)
        if not isfinite(value) or (value < 0 if value_col == "weight" else False):
            raise ValueError("external weight or score must be finite; weights must be nonnegative")
        sid = str(row["security_id"]) if row.get("security_id") else None
        ticker = str(row["ticker"]) if row.get("ticker") else None
        if (sid is None) == (ticker is None):
            raise ValueError("each external row needs exactly one of security_id or ticker")
        key = (stamp, "security_id" if sid else "ticker", sid or ticker or "")
        if key in seen:
            raise ValueError(f"external selections list {key[2]} twice at {stamp.isoformat()}")
        seen.add(key)
        out.append((stamp, sid, ticker, side, value))
    return tuple(out), value_col == "weight"


def _external_read(
    provider: DataProvider, params: Settings, session: date, t: datetime, members: Sequence[str]
) -> _Read:
    """The list in force at `t` (rows of the latest `known_at <= t`), its tickers
    resolved to security ids as of that list's own `known_at`, never `t`."""
    cfg = params.external
    if not cfg.path or not cfg.sha256 or not cfg.row_count:
        raise ValueError("external selections require a frozen path, sha256 and row_count")
    if sha256(Path(cfg.path).read_bytes()).hexdigest() != cfg.sha256:
        raise ValueError("external selections file changed since registration")
    all_rows, weighted = _external_rows(cfg.path, cfg.sha256, cfg.row_count)
    known = [row[0] for row in all_rows if row[0] <= t]
    if not known:
        return _ExternalRead(None, (), {}, weighted)
    stamp = max(known)
    rows = tuple(row for row in all_rows if row[0] == stamp)
    tickers = sorted({row[2] for row in rows if row[2] is not None})
    resolved = dict(provider.resolve_tickers(stamp, tickers)) if tickers else {}
    return _ExternalRead(stamp, rows, resolved, weighted)


def _external_signal(
    readings: _Read, params: Settings, session: date, t: datetime, members: Sequence[str]
) -> SignalResult:
    """Signed scores (and, for a weight file, signed target weights) of the list in force
    at `t`, kept to universe `members`. An unresolved ticker and a name outside the
    universe are declared exclusions, never guessed or silently dropped."""
    read = cast(_ExternalRead, readings)
    if not read.weighted and params.portfolio.side == "long_short":
        # A signed book ranks scores into legs, so a low-scored `long` row could be
        # shorted: a signed external book must give its weights.
        raise ValueError("an external score file runs long_only; a long_short book needs weights")
    allowed = set(members)
    selected: dict[str, tuple[str, float]] = {}
    unresolved: set[str] = set()
    outside: set[str] = set()
    for _, direct, ticker, side, value in read.rows:
        sid = direct or read.resolved.get(ticker or "")
        if sid is None:
            if ticker is not None:
                unresolved.add(ticker)
            continue
        if sid not in allowed:
            outside.add(sid)
            continue
        if sid in selected:
            raise ValueError(f"external selections name {sid} twice in one list")
        selected[sid] = (side, value)
    if not read.weighted and any(side == "short" for side, _ in selected.values()):
        raise ValueError("external short rows require weights and portfolio.side = 'long_short'")
    signed = {sid: value * (1 if side == "long" else -1) for sid, (side, value) in selected.items()}
    return SignalResult(
        signed,
        {"not_in_universe": tuple(sorted(outside)), "unresolved_ticker": tuple(sorted(unresolved))},
        {"n_unresolved_tickers": len(unresolved), "n_outside_universe": len(outside)},
        dict(signed) if read.weighted else None,
    )


_Reader = Callable[[DataProvider, Settings, date, datetime, Sequence[str]], _Read]
_Signal = Callable[[_Read, Settings, date, datetime, Sequence[str]], SignalResult]


@dataclass(frozen=True)
class Strategy:
    """The reads, pure signal and construction metadata for one family."""

    reads: tuple[str, ...]
    reader: _Reader
    signal: _Signal
    exclusion_reasons: tuple[str, ...]
    count_names: tuple[str, ...]
    section: str


def _screens(params: Settings) -> bool:
    """B10's turnover screen is on (spec amendment #1358): at the default 1.0 nothing
    new is read, screened or reported."""
    return params.strategy.turnover_top_fraction < 1.0


def _guarded(
    provider: DataProvider,
    params: Settings,
    t: datetime,
    members: Sequence[str],
    frame: pl.DataFrame,
    window_start: date,
) -> pl.DataFrame:
    """`frame` without the names that have a fake price jump (#4169) in the signal window
    starting at `window_start`: the window holds the jump, so the name reports no history.
    Providers with no `jump_months` read (the in-memory fakes) are left as they are."""
    read = getattr(provider, "jump_months", None)
    if read is None or not params.jump_guard.enabled:
        return frame
    months = read(t, members, window_start)
    return drop_windows_with_jump(frame, months, window_start)[0]


def _momentum_read(
    provider: DataProvider,
    params: Settings,
    session: date,
    t: datetime,
    members: Sequence[str],
) -> _Read:
    strategy, schedule = params.strategy, params.schedule
    a_form, _ = anchor_sessions(
        session, strategy.formation_months, strategy.skip_months, schedule.signal_anchor
    )
    frame = _guarded(
        provider,
        params,
        t,
        members,
        provider.adjusted_prices(
            t,
            members,
            strategy.signal_total_return,
            sessions_from=a_form,
        ),
        a_form,
    )
    if not _screens(params):
        return _MomentumRead(frame)
    formation = formation_sessions(session, schedule.rebalance_cadence)
    return _MomentumRead(frame, provider.turnover_inputs(t, members, formation[0]), formation)


def _oracle_read(
    provider: DataProvider,
    params: Settings,
    session: date,
    t: datetime,
    members: Sequence[str],
) -> _Read:
    """Momentum's price read without the screen: B10's key is `momentum`'s alone
    (registration refuses `oracle` off 1.0), so `oracle` never screens or reports it."""
    unscreened = params.model_copy(
        update={"strategy": params.strategy.model_copy(update={"turnover_top_fraction": 1.0})}
    )
    return _momentum_read(provider, unscreened, session, t, members)


def _momentum_signal(
    readings: _Read,
    params: Settings,
    session: date,
    t: datetime,
    members: Sequence[str],
) -> SignalResult:
    read = cast(_MomentumRead, readings)
    strategy, schedule = params.strategy, params.schedule
    screen = None
    if read.turnover is not None:
        screen = turnover_screen(
            read.turnover,
            read.formation,
            session,
            strategy.turnover_top_fraction,
            security_ids=members,
        )
    result = momentum(
        read.frame,
        session,
        strategy.formation_months,
        strategy.skip_months,
        schedule.signal_anchor,
        schedule.rebalance_cadence,
        security_ids=members if screen is None else screen.kept,
    )
    if screen is None:
        return SignalResult(
            result.scores,
            {"no_history": result.excluded},
            {"n_excluded_no_history": result.n_excluded},
        )
    # The screen drops a name before the rank, so the two reasons are disjoint.
    return SignalResult(
        result.scores,
        {"no_history": result.excluded, "no_turnover": screen.excluded},
        {
            "n_excluded_no_history": result.n_excluded,
            "n_screened": screen.n_screened,
            "n_excluded_no_turnover": screen.n_excluded_no_turnover,
        },
    )


def _profitability_read(
    provider: DataProvider,
    params: Settings,
    session: date,
    t: datetime,
    members: Sequence[str],
) -> _Read:
    return _ProfitabilityRead(provider.statement_facts(t, members), provider.sics(t, members))


def _profitability_signal(
    readings: _Read,
    params: Settings,
    session: date,
    t: datetime,
    members: Sequence[str],
) -> SignalResult:
    data = cast(_ProfitabilityRead, readings)
    config = params.profitability
    result = gross_profitability(
        data.facts,
        data.sics,
        t,
        security_ids=members,
        annual_period_days=config.annual_period_days,
        max_fact_age_days=config.max_fact_age_days,
        exclude_sic_ranges=config.exclude_sic_ranges,
        include_derived=config.include_derived,
        basis=config.basis,
    )
    return SignalResult(
        result.scores, {str(reason): ids for reason, ids in result.excluded.items()}, result.counts
    )


def _combined_read(
    provider: DataProvider,
    params: Settings,
    session: date,
    t: datetime,
    members: Sequence[str],
) -> _Read:
    """Momentum's price frame plus the profitability read: `statement_facts` and `sics`."""
    strategy, schedule = params.strategy, params.schedule
    a_form, _ = anchor_sessions(
        session, strategy.formation_months, strategy.skip_months, schedule.signal_anchor
    )
    return _CombinedRead(
        _guarded(
            provider,
            params,
            t,
            members,
            provider.adjusted_prices(
                t,
                members,
                strategy.signal_total_return,
                sessions_from=a_form,
            ),
            a_form,
        ),
        provider.statement_facts(t, members),
        provider.sics(t, members),
    )


def _combined_signal(
    readings: _Read,
    params: Settings,
    session: date,
    t: datetime,
    members: Sequence[str],
) -> SignalResult:
    data = cast(_CombinedRead, readings)
    strategy, schedule, profitability = params.strategy, params.schedule, params.profitability
    momentum_signal = momentum(
        data.frame,
        session,
        strategy.formation_months,
        strategy.skip_months,
        schedule.signal_anchor,
        schedule.rebalance_cadence,
        security_ids=members,
    )
    profitability_signal = gross_profitability(
        data.facts,
        data.sics,
        t,
        security_ids=members,
        annual_period_days=profitability.annual_period_days,
        max_fact_age_days=profitability.max_fact_age_days,
        exclude_sic_ranges=profitability.exclude_sic_ranges,
        include_derived=profitability.include_derived,
        basis=profitability.basis,
    )
    result = combined_rank(momentum_signal, profitability_signal)
    return SignalResult(
        result.scores, {str(reason): ids for reason, ids in result.excluded.items()}, result.counts
    )


# The reads and the (reader, signal) pair are family-specific code; `exclusion_reasons`,
# `count_names` and `section` derive from `config.FAMILIES` (ADR 0014 point 2, T128), so
# `Plan.exclusions` and `Plan.counts` carry exactly the names each family declares.
_FAMILY_IO: Mapping[HypothesisFamily, tuple[tuple[str, ...], _Reader, _Signal]] = {
    "external": (("selections", "resolve_tickers"), _external_read, _external_signal),
    "momentum": (("adjusted_prices",), _momentum_read, _momentum_signal),
    "oracle": (("adjusted_prices",), _oracle_read, _momentum_signal),
    "profitability": (("statement_facts", "sics"), _profitability_read, _profitability_signal),
    "combined": (("adjusted_prices", "statement_facts", "sics"), _combined_read, _combined_signal),
}


def _build_signals() -> Mapping[HypothesisFamily, Strategy]:
    out: dict[HypothesisFamily, Strategy] = {}
    for family, (reads, reader, signal) in _FAMILY_IO.items():
        spec = FAMILIES[family]
        out[family] = Strategy(
            reads=reads,
            reader=reader,
            signal=signal,
            exclusion_reasons=spec.exclusion_reasons,
            count_names=spec.count_names,
            section=spec.sections[0],
        )
    return out


_SIGNALS: Mapping[HypothesisFamily, Strategy] = _build_signals()


def signal_for(family: HypothesisFamily) -> Strategy:
    """Return the family's signal registration, or fail before any provider read."""
    return _SIGNALS[family]
