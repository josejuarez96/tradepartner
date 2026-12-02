"""Pure rules of the pick book: parse a pick file, validate it, turn it into orders.

ADR 0008 forbids an LLM as a signal source; this one paper book overrides that on the
owner's word of 2026-12-02. Nothing here calls a model (a test pins the imports). No I/O.
Limits come from `PicksConfig` and the existing `RiskConfig`.
"""

from __future__ import annotations

import csv
import io
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_DOWN, Decimal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from tradepartner.adapters.broker import Asset, OrderRequest, Side, canonical_symbol
from tradepartner.calendar import last_session_of_week
from tradepartner.config import RiskConfig
from tradepartner.execution.risk import round_down

_DATE_LINE = re.compile(r"^list_date:\s*(\d{4}-\d{2}-\d{2})\s*$")
_META_LINE = re.compile(r"^(model|prompt_version):\s*(.*?)\s*$")


class PicksConfig(BaseSettings):
    """The pick book's own knobs, from `PICKS_*` env vars. `book_id` is the Alpaca paper
    account token (owner 2026-12-02: the closed `daily` book's account)."""

    model_config = SettingsConfigDict(env_prefix="PICKS_", extra="ignore")

    book_id: str = "daily"
    weight_tolerance: float = Field(default=1e-9, ge=0)
    max_names: int = Field(default=20, gt=0)
    min_price: float = Field(default=5.0, gt=0)
    min_median_dollar_volume: float = Field(default=5_000_000.0, ge=0)
    liquidity_window: int = Field(default=20, gt=0)
    weeks: int = Field(default=26, gt=0)
    benchmarks: tuple[str, ...] = ("SPY", "QQQ")
    data_dir: str = "data/picks"


@dataclass(frozen=True)
class Pick:
    """One line of a pick list."""

    ticker: str
    weight: float
    reason: str


@dataclass(frozen=True)
class Facts:
    """What the edge knows of one ticker: the broker's asset, the last close, its session,
    and the median dollar volume over the liquidity window (None where unknown)."""

    asset: Asset | None
    close: float | None
    close_session: date | None
    median_dollar_volume: float | None


@dataclass(frozen=True)
class PickList:
    """A parsed pick file: the Friday it is dated and its picks."""

    list_date: date
    picks: tuple[Pick, ...]
    model: str = ""
    prompt_version: str = ""


def parse_pick_file(text: str) -> PickList:
    """Parse `list_date: YYYY-MM-DD`, `model: ...`, `prompt_version: ...` (both required),
    then CSV `ticker,weight,reason` (header row required).
    Raises ValueError on any malformed line."""
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not lines or (m := _DATE_LINE.match(lines[0])) is None:
        raise ValueError("first line must be `list_date: YYYY-MM-DD`")
    meta: dict[str, str] = {}
    body = lines[1:]
    while body and (mm := _META_LINE.match(body[0])) is not None:
        meta[mm.group(1)] = mm.group(2)
        body = body[1:]
    for key in ("model", "prompt_version"):
        if not meta.get(key):
            raise ValueError(f"`{key}: ...` line is required and must not be empty")
    rows = list(csv.reader(io.StringIO("\n".join(body))))
    if not rows or [c.strip().lower() for c in rows[0]] != ["ticker", "weight", "reason"]:
        raise ValueError("the header `ticker,weight,reason` must follow the model lines")
    picks: list[Pick] = []
    for n, row in enumerate(rows[1:], start=1):
        if len(row) != 3:
            raise ValueError(f"pick {n}: need ticker,weight,reason")
        try:
            weight = float(row[1])
        except ValueError:
            raise ValueError(f"pick {n} ({row[0]}): weight {row[1]!r} is not a number") from None
        picks.append(Pick(canonical_symbol(row[0].strip()), weight, row[2].strip()))
    return PickList(
        date.fromisoformat(m.group(1)), tuple(picks), meta["model"], meta["prompt_version"]
    )


def validate(
    picks: PickList,
    facts: Mapping[str, Facts],
    cfg: PicksConfig,
    risk: RiskConfig,
    *,
    order_session: date,
) -> list[str]:
    """Every refusal, by name; an empty list means the list is acceptable. `order_session`
    is the session the orders go at: a close older than the list's own session is stale."""
    out: list[str] = []
    if not picks.picks:
        out.append("empty list")
    if len(picks.picks) > cfg.max_names:
        out.append(f"{len(picks.picks)} names exceeds max_names {cfg.max_names}")
    tickers = [p.ticker for p in picks.picks]
    for dup in sorted({t for t in tickers if tickers.count(t) > 1}):
        out.append(f"{dup}: listed more than once")
    total = 0.0
    for p in picks.picks:
        if not math.isfinite(p.weight) or p.weight <= 0:
            out.append(f"{p.ticker}: weight {p.weight} must be positive (long only)")
            continue
        total += p.weight
        if p.weight > risk.max_position_weight:
            out.append(f"{p.ticker}: weight {p.weight} over cap {risk.max_position_weight}")
        if not p.reason:
            out.append(f"{p.ticker}: no reason")
        f = facts.get(p.ticker)
        if f is None or f.asset is None or f.asset.status == "unresolved":
            out.append(f"{p.ticker}: unknown ticker")
        elif not f.asset.tradable or f.asset.status != "active":
            out.append(f"{p.ticker}: not tradable at the broker")
        if f is None or f.close is None or f.close_session is None:
            out.append(f"{p.ticker}: no price")
            continue
        if f.close_session != picks.list_date:
            out.append(f"{p.ticker}: last close is {f.close_session}, not {picks.list_date}")
        if f.close <= cfg.min_price:
            out.append(f"{p.ticker}: close {f.close} not above {cfg.min_price}")
        if f.median_dollar_volume is None or f.median_dollar_volume < cfg.min_median_dollar_volume:
            out.append(f"{p.ticker}: illiquid (median dollar volume {f.median_dollar_volume})")
    if total > risk.max_gross_exposure + cfg.weight_tolerance:
        out.append(f"weights sum {total:.4f} over {risk.max_gross_exposure}")
    try:
        last = last_session_of_week(*picks.list_date.isocalendar()[:2])
    except ValueError:
        out.append("the list date is outside the trading calendar")
    else:
        if picks.list_date != last:
            out.append("the list must be dated the last session of its week")
    if order_session <= picks.list_date:
        out.append("orders must go on a session after the list date")
    return out


def account_guard(
    *, strategy_window_open: bool, positions: Mapping[str, float], opened_by_picks: Iterable[str]
) -> list[str]:
    """Refusals that keep the pick book and the strategy book off one account at once."""
    out = ["the strategy book has an open paper window"] if strategy_window_open else []
    mine = set(opened_by_picks)
    out += [
        f"{s}: held but not opened by the pick book" for s in sorted(positions) if s not in mine
    ]
    return out


@dataclass(frozen=True)
class PlannedOrder:
    """An order the plan would send."""

    request: OrderRequest
    note: str


def client_order_id(book_id: str, session: date, ticker: str, side: Side) -> str:
    """Deterministic, so a repeated run is the same order, never a new one."""
    return f"pick-{book_id}-{session:%Y%m%d}-{ticker}-{side.value}"


def plan_orders(
    picks: PickList,
    positions: Mapping[str, float],
    prices: Mapping[str, float],
    equity: float,
    cash: float,
    risk: RiskConfig,
    cfg: PicksConfig,
    quantity_decimals: int,
    session: date,
) -> list[PlannedOrder]:
    """Sells first (trims by quantity, names off the list in full), then buys by notional
    floored to the cent. Deltas under `risk.min_order_notional` are left. Raises ValueError
    if the buys exceed cash plus the sells' proceeds, or more than `max_orders_per_run`."""
    target = {p.ticker: p.weight * equity for p in picks.picks}
    sells: list[PlannedOrder] = []
    buys: list[PlannedOrder] = []
    proceeds = 0.0
    for sym, qty in sorted(positions.items()):
        price = prices[sym]
        delta = target.get(sym, 0.0) - qty * price
        if delta >= -risk.min_order_notional:
            continue
        sell_qty = (
            qty if sym not in target else min(qty, round_down(-delta / price, quantity_decimals))
        )
        if sell_qty <= 0:
            continue
        proceeds += sell_qty * price
        oid = client_order_id(cfg.book_id, session, sym, Side.SELL)
        sells.append(PlannedOrder(OrderRequest(oid, sym, Side.SELL, quantity=sell_qty), "sell"))
    for sym, value in sorted(target.items()):
        delta = value - positions.get(sym, 0.0) * prices[sym]
        if delta < risk.min_order_notional:
            continue
        notional = float(Decimal(repr(delta)).quantize(Decimal("0.01"), rounding=ROUND_DOWN))
        oid = client_order_id(cfg.book_id, session, sym, Side.BUY)
        buys.append(PlannedOrder(OrderRequest(oid, sym, Side.BUY, notional=notional), "buy"))
    spend = sum(b.request.notional or 0.0 for b in buys)
    if spend > cash + proceeds:
        raise ValueError(f"buys {spend:.2f} exceed cash {cash:.2f} plus sells {proceeds:.2f}")
    orders = sells + buys
    if len(orders) > risk.max_orders_per_run:
        raise ValueError(f"{len(orders)} orders exceed max_orders_per_run")
    return orders


def max_drawdown(values: Iterable[float]) -> float:
    """Largest peak-to-trough fall as a fraction of the peak (0 for an empty or rising series)."""
    peak, worst = 0.0, 0.0
    for v in values:
        peak = max(peak, v)
        if peak > 0:
            worst = max(worst, (peak - v) / peak)
    return worst


def benchmark_values(
    start_cash: float,
    start: date,
    closes: Mapping[date, float],
    dividends: Mapping[date, float],
    days: Iterable[date],
) -> list[float]:
    """Value of `start_cash` bought in the benchmark at `start`'s close, dividends
    reinvested at the ex-date close, on each of `days` (a day without a close uses the last)."""
    shares = start_cash / closes[start]
    value_on: dict[date, float] = {}
    for day in sorted(d for d in closes if d >= start):
        if day > start and day in dividends:
            shares += shares * dividends[day] / closes[day]
        value_on[day] = shares * closes[day]
    out: list[float] = []
    for day in sorted(days):
        known = [d for d in value_on if d <= day]
        if known:
            out.append(value_on[max(known)])
    return out
