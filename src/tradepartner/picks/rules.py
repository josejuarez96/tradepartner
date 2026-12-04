"""Pure rules of the pick book: parse a pick file, validate it, turn it into orders.

ADR 0008 forbids an LLM as a signal source; this one paper book overrides that on the
owner's word of 2026-12-02. Nothing here calls a model (a test pins the imports). No I/O.
Limits come from `PicksConfig` and the existing `RiskConfig`.
"""

from __future__ import annotations

import csv
import io
import math
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_DOWN, Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from tradepartner.adapters.broker import (
    Asset,
    OrderRequest,
    PositionIntent,
    Side,
    canonical_symbol,
)
from tradepartner.calendar import is_session, last_session_of_week, next_session
from tradepartner.config import RiskConfig
from tradepartner.execution.risk import round_down

_TICKER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9./-]{0,11}$")
_DATE_LINE = re.compile(r"^list_date:\s*(\d{4}-\d{2}-\d{2})\s*$")
_META_LINE = re.compile(
    r"^(model|prompt_version|screen|screen_version|candidates|cuts|horizon|comparison|data_use|run_id|archive_sha256):\s*(.*?)\s*$"
)
#: Optional pick-file columns after `ticker,weight,reason` (the prediction ledger's fields).
EXTRA_COLUMNS = ("horizon", "comparison", "probability", "sell_condition", "source", "direction")


class Refused(Exception):
    """A command is refused; each argument is one line for the user."""

    def __init__(self, *lines: str) -> None:
        super().__init__("\n".join(lines))
        self.lines = lines


class LedgerRefused(Refused):
    """The prediction ledger refuses the list. Raised before the list is stored or any order
    goes, so it is a plain refusal: nothing was sent, and the kill switch stays as it was."""


class BookProfile(BaseModel):
    """One pick book's rules. A book is one weekly or daily list of signed weights on one
    Alpaca paper account (`account` is the `ALPACA_PAPER_BOOKS__<TOKEN>__*` token, or `main`
    for `ALPACA_PAPER_API_KEY/SECRET`, reached through `Settings`). `None` for `max_weight`
    and `max_gross` means the `RiskConfig` limit; `RiskConfig` always applies as well.
    Net exposure is the signed sum of weights, kept within `min_net`..`max_net` when set.
    `max_hold_sessions` closes a position held that many sessions even if the list still names
    it (it stays out until a list drops the name). `sector_cap` limits one sector's gross
    weight and is applied only to names with stored sector data. `subdir` is the folder
    under `PicksConfig.data_dir` holding this book's records ("" is the folder itself)."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    account: str = Field(min_length=1)
    cadence: Literal["weekly", "daily"]
    max_names: int = Field(gt=0)
    max_weight: float | None = Field(default=None, gt=0)
    allow_short: bool = False
    max_gross: float | None = Field(default=None, gt=0)
    max_net: float | None = None
    min_net: float | None = None
    max_hold_sessions: int | None = Field(default=None, gt=0)
    sector_cap: float | None = Field(default=None, gt=0)
    cost_bp: float | None = Field(default=None, ge=0)
    max_lists: int = Field(gt=0)
    subdir: str = ""
    event_section: bool = False
    #: `screen`: `picks run` takes only the list a recorded screen produces (the control book)
    list_source: Literal["any", "screen"] = "any"
    #: the horizon (sessions) and comparison `picks run` records for a pick that states none
    #: (#3842); a pick file's own `horizon:` / `comparison:` lines win
    prediction_horizon_sessions: int = Field(default=5, gt=0)
    prediction_comparison: Literal["sector", "SPY", "same_screen"] = "SPY"


def _default_books() -> dict[str, BookProfile]:
    """`slow`: the weekly long-only book on the `daily` account (owner 2026-12-02). `fast`:
    daily lists on the `main` account, shorts allowed (owner 2026-12-02). `control`: the
    mechanical comparison book (#3784): the top N of a recorded screen, equal weight, long
    only, on its own `control` account token; it holds what the fast book may hold, minus
    shorts, so the analyst's picks are compared with the screen's, not with a different risk."""
    return {
        "slow": BookProfile(account="daily", cadence="weekly", max_names=20, max_lists=26),
        "fast": BookProfile(
            account="main",
            cadence="daily",
            max_names=20,
            max_weight=0.05,
            allow_short=True,
            max_gross=1.0,
            max_net=1.0,
            min_net=-0.3,
            max_hold_sessions=5,
            cost_bp=15.0,
            max_lists=130,
            prediction_horizon_sessions=1,
            subdir="fast",
            event_section=True,
        ),
        "control": BookProfile(
            account="control",
            cadence="daily",
            max_names=20,
            max_weight=0.05,
            max_gross=1.0,
            max_hold_sessions=5,
            cost_bp=15.0,
            max_lists=130,
            subdir="control",
            list_source="screen",
            prediction_horizon_sessions=1,  # the same as the fast book it shadows
        ),
    }


#: Env names the single-book config read; set now, they are refused, never ignored.
_REMOVED_ENV = {
    "PICKS_BOOK_ID": "set `account` in the book's profile (`PICKS_BOOKS`, JSON)",
    "PICKS_MAX_NAMES": "set `max_names` in the book's profile (`PICKS_BOOKS`, JSON)",
    "PICKS_WEEKS": "set `max_lists` in the book's profile (`PICKS_BOOKS`, JSON)",
}


class PicksConfig(BaseSettings):
    """The pick books' knobs, from `PICKS_*` env vars. `books` maps a book id to its
    `BookProfile` (override all of it with `PICKS_BOOKS` as JSON); `book` is the one this
    config is for (`select`). Two books may never share an account or a records folder."""

    model_config = SettingsConfigDict(env_prefix="PICKS_", extra="ignore")

    book: str = "slow"
    books: dict[str, BookProfile] = Field(default_factory=_default_books)
    weight_tolerance: float = Field(default=1e-9, ge=0)
    min_price: float = Field(default=5.0, gt=0)
    min_median_dollar_volume: float = Field(default=5_000_000.0, ge=0)
    liquidity_window: int = Field(default=20, gt=0)
    benchmarks: tuple[str, ...] = ("SPY", "QQQ")
    start_cash: float = Field(default=100_000.0, gt=0)
    cost_bp: float = Field(default=10.0, ge=0)
    #: a screen is recorded only when the day's bars cover at least this share of the
    #: previous session's names (a night whose ingest has not landed is not recorded)
    screen_min_coverage: float = Field(default=0.9, gt=0, le=1)
    control_draws: int = Field(default=200, ge=0)
    control_seed: int = 0
    data_dir: str = "data/picks"
    #: the pack's event section: rows per list, the volume-spike ratio over the median of
    #: the prior `liquidity_window` sessions, the sessions an earnings filing stays "recent",
    #: and which 8-K items and forms count as earnings-related
    event_top_n: int = Field(default=15, gt=0)
    volume_spike_ratio: float = Field(default=3.0, gt=0)
    earnings_sessions: int = Field(default=2, gt=0)
    earnings_items: tuple[str, ...] = ("2.02",)
    earnings_forms: tuple[str, ...] = ("10-Q", "10-K")
    #: the pack's research-findings section (#3915): OFF until the owner switches it on, its
    #: size cap in lines and the longest statement it quotes, in characters
    memory_section: bool = False
    memory_max_lines: int = Field(default=25, ge=4)
    memory_statement_chars: int = Field(default=400, gt=0)

    def __init__(self, **kwargs: Any) -> None:
        for old, new in _REMOVED_ENV.items():
            if old in os.environ:
                raise Refused(f"{old} is no longer read: {new}")
        super().__init__(**kwargs)

    @model_validator(mode="after")
    def _prediction_terms_fit_the_ledger(self) -> PicksConfig:
        """A horizon the ledger would refuse must fail at load, never in a real run."""
        from tradepartner.picks.ledger import LedgerConfig

        most = LedgerConfig().max_horizon_sessions
        for name, prof in self.books.items():
            if prof.prediction_horizon_sessions > most:
                raise ValueError(
                    f"book {name!r}: prediction_horizon_sessions {prof.prediction_horizon_sessions}"
                    f" is above the ledger's most ({most})"
                )
        return self

    @model_validator(mode="after")
    def _books_are_separate(self) -> PicksConfig:
        if self.book not in self.books:
            raise ValueError(f"unknown book {self.book!r}; known: {sorted(self.books)}")
        accounts = [b.account for b in self.books.values()]
        if len(set(accounts)) != len(accounts):
            raise ValueError("two pick books may never share an account")
        # compare the folders the names point at: "", "." and "a/../" are the same place
        dirs = [os.path.normpath(b.subdir or ".") for b in self.books.values()]
        if any(os.path.isabs(d) or d == ".." or d.startswith("../") for d in dirs):
            raise ValueError("a pick book's records folder must stay inside the picks folder")
        if len(set(dirs)) != len(dirs):
            raise ValueError("two pick books may never share a records folder")
        return self

    @property
    def profile(self) -> BookProfile:
        """The selected book's rules."""
        return self.books[self.book]

    @property
    def book_id(self) -> str:
        """The Alpaca paper account token of the selected book."""
        return self.profile.account

    @property
    def book_cost_bp(self) -> float:
        """Cost haircut per traded dollar for the selected book."""
        own = self.profile.cost_bp
        return self.cost_bp if own is None else own

    def select(self, book: str) -> PicksConfig:
        """This config for `book`. Raises `Refused` for an unknown book."""
        if book not in self.books:
            raise Refused(f"unknown book {book!r}; known: {', '.join(sorted(self.books))}")
        return self.model_copy(update={"book": book})


def weight_cap(cfg: PicksConfig, risk: RiskConfig) -> float:
    """Largest absolute weight of one name: the book's own cap, never above the risk cap."""
    own = cfg.profile.max_weight
    return risk.max_position_weight if own is None else min(own, risk.max_position_weight)


def gross_cap(cfg: PicksConfig, risk: RiskConfig) -> float:
    """Largest gross exposure: the book's own limit, never above the risk limit."""
    own = cfg.profile.max_gross
    return risk.max_gross_exposure if own is None else min(own, risk.max_gross_exposure)


@dataclass(frozen=True)
class Pick:
    """One line of a pick list."""

    ticker: str
    weight: float
    reason: str
    #: prediction-ledger fields, all optional so an old pick file stays valid
    horizon: int | None = None
    comparison: str | None = None
    probability: float | None = None
    sell_condition: str = ""
    source: str = ""
    direction: str = ""


@dataclass(frozen=True)
class Facts:
    """What the edge knows of one ticker: the broker's asset, the last close, its session,
    and the median dollar volume over the liquidity window (None where unknown). `shortable` is
    the store's assets snapshot: True only when it marks the name shortable and easy to
    borrow, False when it does not, None when the store has no row."""

    asset: Asset | None
    close: float | None
    close_session: date | None
    median_dollar_volume: float | None
    shortable: bool | None = None


@dataclass(frozen=True)
class PickList:
    """A parsed pick file: the Friday it is dated and its picks."""

    list_date: date
    picks: tuple[Pick, ...]
    model: str = ""
    prompt_version: str = ""
    known_at: datetime | None = None
    #: the screen that surfaced the candidates, the names it listed (`candidates`), the
    #: skeptic's cuts, and the file-level horizon and comparison defaults (ledger only)
    screen: str = ""
    screen_version: str = ""
    candidates: tuple[str, ...] = ()
    cuts: tuple[str, ...] = ()
    horizon: int | None = None
    comparison: str | None = None
    data_use: str = "own"
    run_id: str = ""
    archive_sha256: str = ""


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
    head = [c.strip().lower() for c in rows[0]] if rows else []
    extras = head[3:]
    if head[:3] != ["ticker", "weight", "reason"] or not set(extras) <= set(EXTRA_COLUMNS):
        raise ValueError("the header `ticker,weight,reason` must follow the model lines")
    if len(set(extras)) != len(extras):
        raise ValueError("a pick-file column is repeated")
    picks: list[Pick] = []
    for n, row in enumerate(rows[1:], start=1):
        if len(row) != len(head):
            raise ValueError(f"pick {n}: need {','.join(head)}")
        try:
            weight = float(row[1])
        except ValueError:
            raise ValueError(f"pick {n} ({row[0]}): weight {row[1]!r} is not a number") from None
        more = {k: v.strip() for k, v in zip(extras, row[3:], strict=True)}
        try:
            horizon = int(more["horizon"]) if more.get("horizon") else None
            prob = float(more["probability"]) if more.get("probability") else None
        except ValueError:
            raise ValueError(
                f"pick {n} ({row[0]}): horizon or probability is not a number"
            ) from None
        if not _TICKER.match(row[0].strip()):
            raise ValueError(f"pick {n}: {row[0].strip()[:20]!r} is not a ticker")
        picks.append(
            Pick(
                canonical_symbol(row[0].strip()),
                weight,
                row[2].strip(),
                horizon,
                more.get("comparison") or None,
                prob,
                more.get("sell_condition", ""),
                more.get("source", ""),
                more.get("direction", ""),
            )
        )
    try:
        file_horizon = int(meta["horizon"]) if meta.get("horizon") else None
    except ValueError:
        raise ValueError("`horizon:` must be a whole number of sessions") from None

    def names(key: str) -> tuple[str, ...]:
        found = [t for t in re.split(r"[,\s]+", meta.get(key, "")) if t]
        for t in found:
            if not _TICKER.match(t):
                raise ValueError(f"`{key}:` holds {t[:20]!r}, which is not a ticker")
        return tuple(canonical_symbol(t) for t in found)

    return PickList(
        date.fromisoformat(m.group(1)),
        tuple(picks),
        meta["model"],
        meta["prompt_version"],
        None,
        meta.get("screen", ""),
        meta.get("screen_version", ""),
        names("candidates"),
        names("cuts"),
        file_horizon,
        meta.get("comparison") or None,
        meta.get("data_use", "own"),
        meta.get("run_id", ""),
        meta.get("archive_sha256", ""),
    )


def validate(
    picks: PickList,
    facts: Mapping[str, Facts],
    cfg: PicksConfig,
    risk: RiskConfig,
    *,
    order_session: date,
    sectors: Mapping[str, str | None] | None = None,
    aged: Iterable[str] = (),
    positions: Mapping[str, float] | None = None,
) -> list[str]:
    """Every refusal, by name; an empty list means the list is acceptable. `order_session`
    is the session the orders go at: a close older than the list's own session is stale.
    The selected book's profile sets the limits: a negative weight is a short, allowed only
    where the profile allows it and only for a name the store's assets snapshot and the
    broker both mark shortable and easy to borrow. `sectors` maps a ticker to its sector
    (None or absent: no sector data, so no sector cap on it). A name in `aged` is closed
    whatever the list says: it needs no borrow, and it is left out of the gross, net and
    sector sums, which are limits on what the book will hold after the orders. So is a name
    whose list weight is on the other side of a position in `positions` (it is only closed
    this session). A short may not exceed `risk.max_short_weight`."""
    prof = cfg.profile
    closing = frozenset(aged)
    held = positions or {}
    flipping = {t for t, q in held.items() if q != 0 and any(
        p.ticker == t and (p.weight < 0) != (q < 0) for p in picks.picks
    )}  # fmt: skip
    cap, gross_limit = weight_cap(cfg, risk), gross_cap(cfg, risk)
    tol = cfg.weight_tolerance
    out: list[str] = []
    if not picks.picks:
        out.append("empty list")
    if len(picks.picks) > prof.max_names:
        out.append(f"{len(picks.picks)} names exceeds max_names {prof.max_names}")
    tickers = [p.ticker for p in picks.picks]
    for dup in sorted({t for t in tickers if tickers.count(t) > 1}):
        out.append(f"{dup}: listed more than once")
    gross = net = 0.0
    by_sector: dict[str, float] = {}
    for p in picks.picks:
        if not math.isfinite(p.weight) or p.weight == 0:
            out.append(f"{p.ticker}: weight {p.weight} must be a nonzero number")
            continue
        short = p.weight < 0
        if short and not prof.allow_short:
            out.append(f"{p.ticker}: weight {p.weight} must be positive (long only)")
            continue
        sector = (sectors or {}).get(p.ticker)
        if p.ticker not in closing and p.ticker not in flipping:
            gross += abs(p.weight)
            net += p.weight
            if sector is not None:
                by_sector[sector] = by_sector.get(sector, 0.0) + abs(p.weight)
        if abs(p.weight) > cap:
            out.append(f"{p.ticker}: weight {p.weight} over cap {cap}")
        if short and abs(p.weight) > risk.max_short_weight + tol:
            out.append(f"{p.ticker}: short weight {p.weight} over max_short_weight")
        if not p.reason:
            out.append(f"{p.ticker}: no reason")
        f = facts.get(p.ticker)
        if f is None or f.asset is None or f.asset.status == "unresolved":
            out.append(f"{p.ticker}: unknown ticker")
        elif not f.asset.tradable or f.asset.status != "active":
            out.append(f"{p.ticker}: not tradable at the broker")
        elif short and p.ticker in closing:
            pass  # only ever covered: a borrow that has gone does not block the cover
        elif short:
            if f.shortable is not True:
                out.append(f"{p.ticker}: not marked shortable and easy to borrow in the store")
            if not (f.asset.shortable and f.asset.easy_to_borrow):
                out.append(f"{p.ticker}: not shortable and easy to borrow at the broker")
        elif not f.asset.fractionable and not short:
            out.append(f"{p.ticker}: not fractionable (the book buys by notional)")
        if f is None or f.close is None or f.close_session is None:
            out.append(f"{p.ticker}: no price")
            continue
        if f.close_session != picks.list_date:
            out.append(f"{p.ticker}: last close is {f.close_session}, not {picks.list_date}")
        if f.close <= cfg.min_price:
            out.append(f"{p.ticker}: close {f.close} not above {cfg.min_price}")
        if f.median_dollar_volume is None or f.median_dollar_volume < cfg.min_median_dollar_volume:
            out.append(f"{p.ticker}: illiquid (median dollar volume {f.median_dollar_volume})")
    if gross > gross_limit + tol:
        out.append(f"weights sum {gross:.4f} over {gross_limit}")
    if prof.max_net is not None and net > prof.max_net + tol:
        out.append(f"net exposure {net:.4f} over {prof.max_net}")
    if prof.min_net is not None and net < prof.min_net - tol:
        out.append(f"net exposure {net:.4f} under {prof.min_net}")
    if prof.sector_cap is not None:
        out += [
            f"sector {name}: weight {w:.4f} over sector cap {prof.sector_cap}"
            for name, w in sorted(by_sector.items())
            if w > prof.sector_cap + tol
        ]
    if prof.cadence == "weekly":
        try:
            last = last_session_of_week(*picks.list_date.isocalendar()[:2])
        except ValueError:
            out.append("the list date is outside the trading calendar")
        else:
            if picks.list_date != last:
                out.append("the list must be dated the last session of its week")
    else:
        try:
            on_session = is_session(picks.list_date)
        except ValueError:
            out.append("the list date is outside the trading calendar")
        else:
            if not on_session:
                out.append("the list must be dated a trading session")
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


def aged_out(
    prior: Sequence[PickList], current: PickList, order_session: date, max_hold: int | None
) -> set[str]:
    """Names of `current` the book has held `max_hold` sessions by `order_session`: the
    name, at the same sign, has been on every list since an entry session at least that far
    back. `prior` is the stored lists before `current`, oldest first. A position this old is
    closed even when the list still names it, and the name stays out until a list drops it
    (the run of lists keeps counting while it is named)."""
    if max_hold is None:
        return set()
    out: set[str] = set()
    for pick in current.picks:
        first: date | None = None
        for old in reversed(prior):
            same = next((q for q in old.picks if q.ticker == pick.ticker), None)
            if same is None or (same.weight < 0) != (pick.weight < 0):
                break
            first = old.list_date
        if first is None:
            continue
        held, day = 0, next_session(first)
        while day < order_session and held < max_hold:
            held += 1
            day = next_session(day)
        if held >= max_hold:
            out.add(pick.ticker)
    return out


def effective_targets(
    lists: Sequence[PickList],
    max_hold: int | None,
    stated: Sequence[set[str]] | None = None,
) -> list[dict[str, float]]:
    """The weights each list actually holds, as `plan_orders` would act on them: a name past
    its holding limit is dropped, and a name that changes sign is closed that session (it
    opens on the other side on a later list). `stated`, one set per list, drops the names
    that list's run closed on their own stated hold or sell condition (#3941). The score
    uses this so it matches the orders."""
    out: list[dict[str, float]] = []
    for i, current in enumerate(lists):
        session = next_session(current.list_date)
        drop = aged_out(lists[:i], current, session, max_hold)
        if stated is not None:
            drop |= stated[i]
        before = out[-1] if out else {}
        out.append(
            {
                p.ticker: p.weight
                for p in current.picks
                if p.ticker not in drop and (before.get(p.ticker, p.weight) < 0) == (p.weight < 0)
            }
        )
    return out


def _whole(value: float) -> float:
    """Shares rounded down to a whole number (a short is never fractional)."""
    return float(math.floor(value))


_CAP_EPS = 1e-6


def _check_short_cap(
    positions: Mapping[str, float],
    prices: Mapping[str, float],
    orders: Sequence[PlannedOrder],
    cap_value: float,
) -> None:
    """Every short's held value after the orders is within `max_short_weight` of equity
    (the strategy path's `max_short_weight` rule, on held value, not list weight)."""
    after = dict(positions)
    for o in orders:
        r = o.request
        if r.quantity is not None:
            after[r.symbol] = after.get(r.symbol, 0.0) + (
                r.quantity if r.side is Side.BUY else -r.quantity
            )
    for sym, qty in sorted(after.items()):
        held = -qty * prices[sym]
        if qty < 0 and held > cap_value + _CAP_EPS:
            raise ValueError(
                f"max_short_weight: {sym} held short {held:.2f} after the orders "
                f"over the cap {cap_value:.2f}"
            )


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
    aged: frozenset[str] = frozenset(),
) -> list[PlannedOrder]:
    """Closes first, then opens. Longs: trims by quantity, names off the list in full, buys
    by notional floored to the cent. Shorts (a negative position or weight, whole shares
    only): a cover is a buy by quantity, a short open a sell by quantity. A position on the
    other side of its target is only closed this session (it opens on a later list), and a
    name in `aged` is closed whatever the list says. Deltas under `risk.min_order_notional`
    are left. Raises ValueError if buys and covers exceed cash plus the long sells' proceeds
    (short proceeds are not counted), or more than `max_orders_per_run`."""
    cap_value = risk.max_short_weight * equity
    # a short is held to the cap in value, whatever tolerance the list check allowed
    target = {
        p.ticker: max(p.weight * equity, -cap_value) for p in picks.picks if p.ticker not in aged
    }
    floor = risk.min_order_notional
    closes: list[PlannedOrder] = []
    opens: list[PlannedOrder] = []
    proceeds = spend = 0.0

    def order(
        side: Side, sym: str, intent: PositionIntent, note: str, *, qty: float | None = None,
        notional: float | None = None,
    ) -> PlannedOrder:  # fmt: skip
        oid = client_order_id(cfg.book_id, session, sym, side)
        return PlannedOrder(
            OrderRequest(oid, sym, side, notional=notional, quantity=qty, position_intent=intent),
            note,
        )

    for sym in sorted(set(positions) | set(target)):
        qty, price, tgt = positions.get(sym, 0.0), prices[sym], target.get(sym, 0.0)
        cur = qty * price
        if qty > 0:
            if tgt <= 0:
                if cur > floor:
                    proceeds += cur
                    closes.append(
                        order(Side.SELL, sym, PositionIntent.SELL_TO_CLOSE, "sell", qty=qty)
                    )
                continue
            delta = tgt - cur
            if delta < -floor:
                sell_qty = min(qty, round_down(-delta / price, quantity_decimals))
                if sell_qty > 0:
                    proceeds += sell_qty * price
                    closes.append(
                        order(Side.SELL, sym, PositionIntent.SELL_TO_CLOSE, "sell", qty=sell_qty)
                    )
                continue
        elif qty < 0:
            have, want = -cur, max(-tgt, 0.0)
            if tgt >= 0:
                if have > floor:
                    spend += have
                    closes.append(
                        order(Side.BUY, sym, PositionIntent.BUY_TO_CLOSE, "cover", qty=-qty)
                    )
            elif have > cap_value + _CAP_EPS:
                # over the cap now (the price rose): cover down to the target, rounding the
                # cover up so the held value after the order is within the cap, and not
                # held back by the order floor
                n = min(-qty, float(math.ceil(round((have - want) / price, 9))))
                spend += n * price
                closes.append(order(Side.BUY, sym, PositionIntent.BUY_TO_CLOSE, "cover", qty=n))
            elif have - want >= floor and (n := _whole((have - want) / price)) >= 1:
                spend += n * price
                closes.append(order(Side.BUY, sym, PositionIntent.BUY_TO_CLOSE, "cover", qty=n))
            elif want - have >= floor and (n := _whole((want - have) / price)) >= 1:
                opens.append(order(Side.SELL, sym, PositionIntent.SELL_TO_OPEN, "short", qty=n))
            continue
        if tgt <= -floor:  # no position: open a short
            if (n := _whole(-tgt / price)) >= 1:
                opens.append(order(Side.SELL, sym, PositionIntent.SELL_TO_OPEN, "short", qty=n))
            continue
        delta = tgt - cur
        if delta < floor:
            continue
        notional = float(Decimal(repr(delta)).quantize(Decimal("0.01"), rounding=ROUND_DOWN))
        spend += notional
        opens.append(order(Side.BUY, sym, PositionIntent.BUY_TO_OPEN, "buy", notional=notional))
    _check_short_cap(positions, prices, closes + opens, cap_value)
    if any(o.note == "short" for o in opens) and equity < risk.min_short_equity:
        raise ValueError(f"equity {equity:.2f} under min_short_equity {risk.min_short_equity}")
    if spend > cash + proceeds:
        raise ValueError(f"buys {spend:.2f} exceed cash {cash:.2f} plus sells {proceeds:.2f}")
    orders = closes + opens
    if len(orders) > risk.max_orders_per_run:
        raise ValueError(f"{len(orders)} orders exceed max_orders_per_run")
    return orders
