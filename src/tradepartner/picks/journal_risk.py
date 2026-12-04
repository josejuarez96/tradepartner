"""Pure pieces of the management journal's part B (#3870): risk at decision time, the trade
path at resolution, and the return on invested capital from the snapshots. No store, no
files: the figures in, the figures out. The edges are `journal_cmd.py` (risk at list time)
and `ledger_cmd.py` (the path at resolution).

Daily bars only. Closes are the only prices used, so nothing here says what happened inside
a session or in which order the session's high and low came.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from itertools import pairwise
from statistics import pstdev

import numpy as np
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

RISK = "risk_at_list"
PATH = "trade_path"


class JournalConfig(BaseSettings):
    """Journal knobs, from `JOURNAL_*` env vars."""

    model_config = SettingsConfigDict(env_prefix="JOURNAL_", extra="ignore")

    #: sessions of daily returns the forecast volatility looks back over (the prior 60)
    vol_window: int = Field(default=60, ge=5, le=500)
    #: EWMA decay per session (RiskMetrics' 0.94 for daily data); weight of a return `k`
    #: sessions back is `ewma_lambda ** k`
    ewma_lambda: float = Field(default=0.94, gt=0, lt=1)
    #: fewest returns a name (or the common sessions of the book) needs for a number
    min_obs: int = Field(default=20, ge=2)
    #: calendar days of bars read before the list date to find `vol_window` returns
    lookback_days: int = Field(default=150, ge=30)
    #: sessions after an order's deadline during which a missing input (a bar not yet
    #: ingested) is retried; after that the order's shortfall row says `unmeasured` (#3887)
    exec_retry_sessions: int = Field(default=5, ge=1, le=60)

    @model_validator(mode="after")
    def _min_obs_fits(self) -> JournalConfig:
        if self.min_obs > self.vol_window:
            raise ValueError("JOURNAL_MIN_OBS cannot exceed JOURNAL_VOL_WINDOW")
        return self


def _ok(x: float) -> bool:
    """A usable price: finite and positive."""
    return math.isfinite(x) and x > 0


def daily_returns(
    closes: Mapping[date, float], splits: Mapping[date, float] | None = None
) -> dict[date, float]:
    """Close-to-close returns keyed by the later session, split-adjusted: a split with an
    ex-date in (earlier, later] multiplies the later close by its ratio (new shares per old).
    A non-finite or non-positive close or ratio skips that return."""
    out: dict[date, float] = {}
    days = sorted(closes)
    for a, b in pairwise(days):
        factor = 1.0
        for ex, ratio in (splits or {}).items():
            if a < ex <= b and _ok(ratio):
                factor *= ratio
        if _ok(closes[a]) and _ok(closes[b]):
            out[b] = closes[b] * factor / closes[a] - 1.0
    return out


def ewma_vol(returns_oldest_first: Sequence[float], lam: float) -> float:
    """Forecast daily volatility: square root of the exponentially weighted mean of squared
    returns (zero mean), the newest return weighted 1, one session back `lam`, and so on."""
    n = len(returns_oldest_first)
    weights = [lam ** (n - 1 - i) for i in range(n)]
    var = sum(w * r * r for w, r in zip(weights, returns_oldest_first, strict=True)) / sum(weights)
    return math.sqrt(var)


@dataclass(frozen=True)
class RiskName:
    """One name of a list: its weight, forecast volatility and shares of the book."""

    symbol: str
    weight: float
    vol: float | None
    weight_share: float | None  # |weight| over the sum of |weights| of the names with a vol
    equal_share: float | None  # 1 over the number of names with a vol
    risk_zero_corr: float | None  # share of book variance with every correlation zero
    risk_sample_corr: float | None  # share of book variance with the sample correlations


@dataclass(frozen=True)
class BookRisk:
    """The list's risk split. `book_vol_*` are the daily volatilities of the weighted book
    (weights as listed, not renormalised); the shares sum to 1 over the names used."""

    names: tuple[RiskName, ...]
    skipped: Mapping[str, str]
    common_obs: int
    book_vol_zero_corr: float | None
    book_vol_sample_corr: float | None


def book_risk(
    weights: Mapping[str, float],
    returns: Mapping[str, Mapping[date, float]],
    cfg: JournalConfig,
) -> BookRisk:
    """Forecast volatility per name and the book's equal-weight versus risk split (pure).

    `returns` holds each name's daily returns known by the list date. A name's volatility is
    the EWMA over its last `vol_window` returns, needing `min_obs`; a name with fewer is
    skipped (and named). The sample-correlation version uses the correlation matrix of the
    sessions every used name has, times the EWMA vols; it needs `min_obs` common sessions.
    Shares are `w_i (C w)_i / (w' C w)`: they sum to 1 and a hedge can be negative."""
    vols: dict[str, float] = {}
    skipped: dict[str, str] = {}
    series: dict[str, dict[date, float]] = {}
    for sym in sorted(weights):
        days = sorted(returns.get(sym, {}))[-cfg.vol_window :]
        if len(days) < cfg.min_obs:
            skipped[sym] = f"{len(days)} returns, need {cfg.min_obs}"
            continue
        r = returns[sym]
        series[sym] = {d: r[d] for d in days}
        vols[sym] = ewma_vol([r[d] for d in days], cfg.ewma_lambda)
    used = sorted(vols)
    if not used:
        return BookRisk((), skipped, 0, None, None)
    w = np.array([weights[s] for s in used])
    sd = np.array([vols[s] for s in used])
    zero = (w * sd) ** 2
    total0 = float(zero.sum())
    share0 = zero / total0 if total0 > 0 else None
    common = sorted(set.intersection(*(set(series[s]) for s in used)))
    share_s: np.ndarray | None = None
    vol_s: float | None = None
    if len(common) >= cfg.min_obs:
        mat = np.array([[series[s][d] for d in common] for s in used])
        if len(used) == 1:
            corr = np.ones((1, 1))
        else:
            with np.errstate(invalid="ignore", divide="ignore"):
                corr = np.corrcoef(mat)
        if np.all(np.isfinite(corr)):
            cov = corr * np.outer(sd, sd)
            var = float(w @ cov @ w)
            if var > 0:
                share_s = w * (cov @ w) / var
                vol_s = math.sqrt(var)
    gross = float(np.abs(w).sum())
    names = tuple(
        RiskName(
            s,
            float(w[i]),
            float(sd[i]),
            float(abs(w[i]) / gross) if gross > 0 else None,
            1.0 / len(used),
            None if share0 is None else float(share0[i]),
            None if share_s is None else float(share_s[i]),
        )
        for i, s in enumerate(used)
    )
    return BookRisk(
        names,
        skipped,
        len(common),
        math.sqrt(total0) if total0 > 0 else None,
        vol_s,
    )


def risk_body(risk: BookRisk, cfg: JournalConfig) -> dict[str, object]:
    """The risk fields of a `risk_at_list` row (rounded, plain JSON)."""

    def r(x: float | None, d: int = 6) -> float | None:
        return None if x is None or not math.isfinite(x) else round(x, d)

    return {
        "method": (
            f"EWMA of the prior {cfg.vol_window} sessions' split-adjusted close-to-close "
            f"returns, lambda {cfg.ewma_lambda}, zero mean; sample correlation over the "
            "sessions every used name has; daily bars as known by the list time"
        ),
        "common_obs": risk.common_obs,
        "book_vol_zero_corr": r(risk.book_vol_zero_corr),
        "book_vol_sample_corr": r(risk.book_vol_sample_corr),
        "skipped": dict(risk.skipped),
        "names": [
            {
                "symbol": n.symbol,
                "weight": r(n.weight),
                "vol": r(n.vol),
                "weight_share": r(n.weight_share),
                "equal_share": r(n.equal_share),
                "risk_zero_corr": r(n.risk_zero_corr),
                "risk_sample_corr": r(n.risk_sample_corr),
            }
            for n in risk.names
        ],
    }


# ---- trade path at resolution ------------------------------------------------------------


@dataclass(frozen=True)
class TradePath:
    """The path of a held name over a prediction's window, on daily closes only."""

    n_closes: int
    mae: float
    mae_session: date
    mfe: float
    mfe_session: date
    realized_vol: float | None


def trade_path(
    entry_open: float,
    days: Sequence[date],
    closes: Mapping[date, float],
    splits: Mapping[date, float] | None,
    direction: str,
) -> TradePath | None:
    """Worst and best close-to-entry move while held (pure). The move on a close is
    `close * (splits that went ex after the entry session) / entry open - 1`, times -1 for a
    short, so a negative number is always against the position. `mae` is the lowest such move
    over the window's closes, `mfe` the highest (neither is clamped at zero), each with the
    first session it happened on. `realized_vol` is the population standard deviation of the
    split-adjusted close-to-close returns over the window (at least two needed). None when
    the entry price or every close is missing."""
    if not _ok(entry_open) or not days:
        return None
    sign = -1.0 if direction == "short" else 1.0
    moves: list[tuple[date, float]] = []
    for d in days:
        c = closes.get(d)
        if c is None or not _ok(c):
            continue
        factor = 1.0
        for ex, ratio in (splits or {}).items():
            if days[0] < ex <= d and _ok(ratio):
                factor *= ratio
        moves.append((d, sign * (c * factor / entry_open - 1.0)))
    if not moves:
        return None
    worst = min(moves, key=lambda m: (m[1], m[0]))
    best = max(moves, key=lambda m: (m[1], -m[0].toordinal()))
    rets = list(daily_returns({d: closes[d] for d in days if d in closes}, splits).values())
    return TradePath(
        len(moves),
        worst[1],
        worst[0],
        best[1],
        best[0],
        pstdev(rets) if len(rets) >= 2 else None,
    )


def path_body(p: TradePath) -> dict[str, object]:
    """The path fields of a `trade_path` row."""
    return {
        "basis": (
            "daily closes against the entry open; the session of the worst and best close, "
            "no intraday ordering; price only (no dividends)"
        ),
        "n_closes": p.n_closes,
        "mae": round(p.mae, 6),
        "mae_session": p.mae_session.isoformat(),
        "mfe": round(p.mfe, 6),
        "mfe_session": p.mfe_session.isoformat(),
        "realized_daily_vol": None if p.realized_vol is None else round(p.realized_vol, 6),
    }


# ---- return on invested capital ----------------------------------------------------------


@dataclass(frozen=True)
class InvestedReturn:
    """Book P&L over the average gross capital, beside SPY on that same capital."""

    first: date
    last: date
    intervals: int
    pnl: float
    avg_gross: float
    book_return: float
    spy_pnl: float
    spy_return: float


def invested_return(
    snapshots: Sequence[Mapping[str, object]], spy_closes: Mapping[date, float]
) -> InvestedReturn | None:
    """The book's return on invested capital from journal snapshots (pure).

    Consecutive usable snapshots (equity and every mark known) form intervals; an interval
    needs a SPY close on both sessions. Over each: the book's P&L is the change in equity,
    and SPY's P&L is the interval's capital times SPY's price return, so SPY is held on the
    same capital the book had at risk. The capital of an interval is the larger of its
    opening and closing gross dollars (a name bought from flat during the interval has
    P&L, so it needs capital, and so does the SPY it is compared with); an interval with no
    capital at either end is skipped. The returns divide the summed P&L by the mean capital.
    None with no usable interval."""
    usable: list[tuple[date, float, float]] = []
    for s in sorted(snapshots, key=lambda r: str(r["session"])):
        eq = s.get("equity")
        positions = s.get("positions")
        if not isinstance(eq, int | float) or not math.isfinite(eq):
            continue
        if not isinstance(positions, list):
            continue
        gross, ok = 0.0, True
        for p in positions:
            sh, mk = p.get("shares"), p.get("mark")
            if not (isinstance(sh, int | float) and isinstance(mk, int | float)) or not (
                math.isfinite(sh) and math.isfinite(mk)
            ):
                ok = False
                break
            gross += abs(sh * mk)
        if ok:
            usable.append((date.fromisoformat(str(s["session"])), float(eq), gross))
    pnl = spy = gross_sum = 0.0
    n = 0
    first = last = None
    for (a, ea, ga), (b, eb, gb) in pairwise(usable):
        ca, cb = spy_closes.get(a), spy_closes.get(b)
        cap = max(ga, gb)
        if ca is None or cb is None or not _ok(ca) or not _ok(cb) or cap <= 0:
            continue
        pnl += eb - ea
        spy += cap * (cb / ca - 1.0)
        gross_sum += cap
        n += 1
        first, last = first or a, b
    if n == 0 or first is None or last is None or gross_sum <= 0:
        return None
    avg = gross_sum / n
    return InvestedReturn(first, last, n, pnl, avg, pnl / avg, spy, spy / avg)
