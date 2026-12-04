"""The management journal of a pick book (#3865 phase 1): how positions are managed, beside
what was predicted. One append-only, hash-chained file per book, `journal.jsonl` in the
book's records folder, written with the cross-process lock of `discovery/records.py` (a
check and a write under one lock, so two overlapping writers never fork the chain).

Two row types, both with a UTC `known_at`:

- `snapshot`: one per book per session (`key` = `snapshot:<book>:<session>`), written by
  `discovery nightly` (`journal_cmd.py`): per position shares, weight, entry date and price,
  days held, unrealized P&L, sector; per book cash, equity, gross and net exposure, names
  and the largest weight's share. Daily bars and the book's own fills only.
- `intervention`: one per refusal, skeptic cut, guard action (switch, loss limit,
  `liq_capped`), liquidation and exit, with a reason `code`, so "why was this not held" is a
  query over the file.

Records only. Nothing here changes an order: a write in the run path goes through
`note`, which never raises (a failed write returns False; the nightly's `journal` step
verifies the chain and fails loudly).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from tradepartner.discovery.records import _append, verified_rows
from tradepartner.picks.reconcile import NEW_YORK, RecordedFill, _split_factor
from tradepartner.picks.record import RecordError

JOURNAL = "journal.jsonl"
SNAPSHOT = "snapshot"
INTERVENTION = "intervention"

# reason codes of an intervention
REFUSED_GATE = "refused_gate"  # the guard stopped a run before it read the list
REFUSED_LIST = "refused_list"  # the list or the plan was refused
REFUSED_LOCK = "refused_lock"  # another run held the book's lock
REFUSED_STORE_BUSY = "refused_store_busy"  # another process held the store past the wait
SKEPTIC_CUT = "skeptic_cut"
AGED_OUT = "aged_out"  # closed at the hold limit whatever the list says
STATED_HOLD = "stated_hold"  # closed at the pick's own stated hold_days (#3941)
SELL_CONDITION = "sell_condition"  # closed when its checkable sell condition was met (#3941)
SIDE_FLIP = "side_flip"  # held on one side, the list now names it on the other: closed in full
DROPPED_FROM_LIST = "dropped_from_list"  # held, no longer on the list: closed in full
REBALANCE_TRIM = "rebalance_trim"  # held and still on the list: cut back to weight
LIQUIDATION = "liquidation"  # a hard-loss liquidation order
GUARD_PREFIX = "guard_"  # guard_drawdown, guard_hard_loss, guard_run_failed, ...
GUARD_KINDS = ("engage", "stop", "resume", "liq_capped")

MAX_LINES = 20
MAX_LINE_CHARS = 300


class _Duplicate(Exception):
    """A row with this key is already written (a rerun): nothing is appended."""


def journal_path(directory: Path) -> Path:
    """The book's journal file."""
    return directory / JOURNAL


def _utc(at: datetime) -> str:
    if at.tzinfo is None or at.utcoffset() is None:
        raise RecordError("known_at must be tz-aware")
    return at.astimezone(UTC).isoformat()


def append_row(
    directory: Path, body: dict[str, object], key: str | None = None
) -> dict[str, object] | None:
    """Append `body` (chain verified first, all under one lock). With a `key`, a row that
    already has it is skipped: returns None. Raises `RecordError` on a broken chain."""
    if key is not None:
        body = {**body, "key": key}

    def check(rows: list[dict[str, object]]) -> None:
        if key is not None and any(r.get("key") == key for r in rows):
            raise _Duplicate

    try:
        return _append(journal_path(directory), body, check)
    except _Duplicate:
        return None


def rows(directory: Path) -> list[dict[str, object]]:
    """Every journal row in order, chain verified (`RecordError` if it is broken). A missing
    file is empty."""
    return verified_rows(journal_path(directory))


def intervention_body(book: str, code: str, at: datetime, **fields: object) -> dict[str, object]:
    """One intervention row's body: who, what code, when, plus the given facts."""
    return {
        "row": INTERVENTION,
        "book": book,
        "code": code,
        "known_at": _utc(at),
        **fields,
    }


def note(
    directory: Path,
    book: str,
    code: str,
    at: datetime,
    key: str | None = None,
    **fields: object,
) -> bool:
    """Record one intervention; never raises. True when a row was appended, False when it
    was a rerun or the write failed (the nightly `journal` step reports a damaged file)."""
    try:
        return append_row(directory, intervention_body(book, code, at, **fields), key) is not None
    except Exception:  # records only: nothing here may stop a stop, a liquidation or an order
        return False


def note_record(
    directory: Path,
    row: str,
    book: str,
    at: datetime,
    key: str | None,
    fields: Mapping[str, object],
) -> bool:
    """Append a row of another type (`risk_at_list`, `trade_path`) with a dedupe key; never
    raises. True when a row was appended."""
    try:
        body: dict[str, object] = {"row": row, "book": book, "known_at": _utc(at), **fields}
        return append_row(directory, body, key) is not None
    except Exception:  # records only
        return False


def clip(lines: Iterable[str]) -> list[str]:
    """Refusal lines bounded in count and length (a refusal can name every ticker)."""
    out = [str(x)[:MAX_LINE_CHARS] for x in list(lines)[:MAX_LINES]]
    return out


def note_guard(
    directory: Path, book: str, kind: str, at: datetime, fields: Mapping[str, object]
) -> bool:
    """A guard row (engage, stop, resume, liq_capped) as an intervention with its cause as
    the reason code. Never raises."""
    if kind not in GUARD_KINDS:
        return False
    try:
        cause = {"engage": str(fields.get("cause", "")), "stop": "manual", "resume": "resume"}.get(
            kind, kind
        )
        extra = {k: v for k, v in fields.items() if k in ("reason", "symbol", "attempts", "equity")}
        if "reason" in extra:
            extra["reason"] = str(extra["reason"])[:MAX_LINE_CHARS]
        body = intervention_body(book, f"{GUARD_PREFIX}{cause}", at, guard_kind=kind, **extra)
        return append_row(directory, body) is not None
    except Exception:  # records only: a stop or resume must always land
        return False


def _note_plan(
    directory: Path,
    book: str,
    at: datetime,
    *,
    list_date: date,
    session: date,
    picks: Sequence[tuple[str, float]],
    cuts: Iterable[str],
    closes: Iterable[tuple[str, str]],
    aged: Iterable[str],
    stated: Mapping[str, str] | None = None,
) -> int:
    """The interventions of one stored run: each skeptic cut, and each close the plan
    makes (`closes`: symbol and the note `plan_orders` gave it), as aged out, dropped from
    the list or trimmed. A name in `stated` (symbol to `stated_hold` or `sell_condition`)
    is closed on the pick's own terms and carries that code. Keyed per list and name, so a
    rerun adds nothing. Returns how many rows were appended. Never raises."""
    n = 0
    on_list = {t for t, w in picks if w != 0}
    weight = dict(picks)
    for t in sorted(set(cuts) - {t for t, _ in picks}):
        n += note(directory, book, SKEPTIC_CUT, at, f"cut:{book}:{list_date}:{t}", symbol=t,
                  list_date=list_date.isoformat())  # fmt: skip
    aged_set = set(aged)
    for sym, how in sorted(set(closes)):
        if sym in (stated or {}):
            code = (stated or {})[sym]
        elif sym in aged_set:
            code = AGED_OUT
        elif sym not in on_list:
            code = DROPPED_FROM_LIST
        elif (how == "sell" and weight[sym] < 0) or (how == "cover" and weight[sym] > 0):
            code = SIDE_FLIP
        else:
            code = REBALANCE_TRIM
        n += note(
            directory, book, code, at, f"exit:{book}:{session}:{sym}:{code}",
            symbol=sym, list_date=list_date.isoformat(), order_session=session.isoformat(),
            order=how,
        )  # fmt: skip
    return n


def note_plan(*args: Any, **kwargs: Any) -> int:
    """`_note_plan` that never raises (records only)."""
    try:
        return _note_plan(*args, **kwargs)
    except Exception:
        return 0


# ---- positions from fills (pure) --------------------------------------------------------


@dataclass(frozen=True)
class FillRow:
    """One stored fill with its symbol (the fills file keys it by order id)."""

    symbol: str
    side: str
    quantity: float
    price: float
    filled_at: datetime


@dataclass(frozen=True)
class Holding:
    """What the fills say the book holds in one name now (split-adjusted shares; the
    average cost of the open side; the time of the fill that opened the holding)."""

    shares: float
    avg_cost: float
    entry_at: datetime


def fill_rows(
    recorded: Mapping[str, Sequence[RecordedFill]], symbols: Mapping[str, str]
) -> list[FillRow]:
    """The book's fills in time order, each with its symbol; a fill whose order the book
    never logged as sent is left out."""
    out = [
        FillRow(symbols[oid], f.side, f.quantity, f.price, f.filled_at)
        for oid, fills in recorded.items()
        if oid in symbols
        for f in fills
    ]
    return sorted(out, key=lambda r: (r.filled_at, r.symbol, r.side))


def holdings(
    fills: Sequence[FillRow],
    splits: Mapping[str, Sequence[tuple[date, float]]] | None,
    on: date,
    tolerance: float = 1e-6,
) -> dict[str, Holding]:
    """Open holdings from the fills (pure), shares multiplied by the splits that went ex
    after each fill up to `on` and prices divided by the same factor. A fill that adds to the
    open side averages the cost; one that reduces keeps it; one that crosses zero opens a new
    holding at its price."""
    state: dict[str, tuple[float, float, datetime]] = {}
    for f in sorted(fills, key=lambda r: (r.filled_at, r.symbol, r.side)):
        k = _split_factor(splits, f.symbol, f.filled_at, on)
        qty = f.quantity * k * (1.0 if f.side == "buy" else -1.0)
        price = f.price / k
        pos, cost, since = state.get(f.symbol, (0.0, 0.0, f.filled_at))
        if abs(pos) <= tolerance:
            pos, cost, since = qty, price, f.filled_at
        elif (pos > 0) == (qty > 0):
            cost = (cost * abs(pos) + price * abs(qty)) / (abs(pos) + abs(qty))
            pos += qty
        else:
            pos += qty
            if abs(pos) <= tolerance:
                pos = 0.0
            elif (pos > 0) == (qty > 0):  # crossed zero: the remainder opens at this price
                cost, since = price, f.filled_at
        state[f.symbol] = (pos, cost, since)
    return {s: Holding(p, c, t) for s, (p, c, t) in state.items() if abs(p) > tolerance}


def cash_from_fills(start_equity: float, fills: Iterable[FillRow]) -> float:
    """Starting cash less buys plus sells at the fill prices (no fees, dividends or interest,
    which the fills do not carry). Split changes move no cash."""
    cash = start_equity
    for f in fills:
        cash += f.quantity * f.price * (-1.0 if f.side == "buy" else 1.0)
    return cash


def _r(x: float | None, digits: int = 6) -> float | None:
    return None if x is None or not math.isfinite(x) else round(x, digits)


def snapshot_body(
    *,
    book: str,
    session: date,
    at: datetime,
    held: Mapping[str, Holding],
    marks: Mapping[str, tuple[date, float]],
    sectors: Mapping[str, str],
    days_held: Mapping[str, int | None],
    cash: float | None,
    broker_equity: float | None,
    broker_equity_at: str | None,
    equity_note: str,
) -> dict[str, object]:
    """The snapshot row (pure). Equity is cash plus the marked value of every position, and
    is None (with a note) when a mark or the starting equity is missing. Weights are market
    value over equity; the largest weight's share is its |value| over the gross."""
    values = {s: h.shares * marks[s][1] for s, h in held.items() if s in marks}
    missing = sorted(set(held) - set(values))
    equity: float | None = None
    note_ = equity_note
    if missing:
        note_ = (note_ + "; " if note_ else "") + f"no mark for {', '.join(missing)}"
    elif cash is not None:
        equity = cash + sum(values.values())
    ok = equity is not None and equity > 0
    gross = sum(abs(v) for v in values.values())
    positions = []
    for s in sorted(held):
        h = held[s]
        mark = marks.get(s)
        positions.append(
            {
                "symbol": s,
                "shares": _r(h.shares),
                "weight": _r(values[s] / equity) if ok and s in values and equity else None,
                "entry_date": h.entry_at.astimezone(NEW_YORK).date().isoformat(),
                "entry_price": _r(h.avg_cost),
                "days_held": days_held.get(s),
                "mark": _r(mark[1]) if mark else None,
                "mark_session": mark[0].isoformat() if mark else None,
                "unrealized_pnl": _r(h.shares * (mark[1] - h.avg_cost)) if mark else None,
                "sector": sectors.get(s),
            }
        )
    return {
        "row": SNAPSHOT,
        "book": book,
        "session": session.isoformat(),
        "known_at": _utc(at),
        "basis": "own fills known at known_at; daily closes; no fees, dividends or interest",
        "cash": _r(cash, 2),
        "equity": _r(equity, 2),
        "equity_note": note_,
        "broker_equity": _r(broker_equity, 2),
        "broker_equity_at": broker_equity_at,
        "gross_exposure": _r(gross / equity) if ok and equity and not missing else None,
        "net_exposure": _r(sum(values.values()) / equity)
        if ok and equity and not missing
        else None,
        "n_names": len(held),
        "largest_weight_share": _r(max(abs(v) for v in values.values()) / gross)
        if values and gross > 0
        else None,
        "positions": positions,
    }
