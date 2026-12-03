"""Reconciliation of a pick book against the broker (spike pick-book-guard).

The book keeps its own append-only log of every order it is about to send (`sent.jsonl`,
written before the send, keyed by `book`). `check` is pure: it compares that log with the
broker's view (each logged order as `get_order` returns it, open orders, fills, positions)
and returns the breaks:

- `unknown_position`: the broker holds a name no logged order ever touched.
- `quantity_mismatch`: the broker's holding differs from the signed sum of the quantities
  the logged orders filled, by more than the configured tolerance.
- `missing_fill`: an order the broker reports filled (or part filled) has fills that do not
  add up to its filled quantity.
- `missing_order`: a logged order the broker has no record of.
- `unknown_order`: an open order or fill at the broker that the book never sent.

`reconcile` does the reads, writes the result as one row of `reconcile.jsonl` and returns it.
Another book's rows are never read.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from tradepartner.adapters.broker import (
    Broker,
    Fill,
    Order,
    OrderRequest,
    Side,
    UnknownOrderError,
)

NEW_YORK = ZoneInfo("America/New_York")  # a split goes ex on a New York date

SENT = "sent.jsonl"
RESULTS = "reconcile.jsonl"
FILLS = "fills.jsonl"

UNKNOWN_POSITION = "unknown_position"
QUANTITY_MISMATCH = "quantity_mismatch"
MISSING_FILL = "missing_fill"
MISSING_ORDER = "missing_order"
UNKNOWN_ORDER = "unknown_order"


@dataclass(frozen=True)
class Sent:
    """One order the book logged before sending."""

    client_order_id: str
    symbol: str
    side: Side
    at: datetime


@dataclass(frozen=True)
class RecordedFill:
    """One of the book's own fills as `reconcile` stored it."""

    side: str
    quantity: float
    price: float
    filled_at: datetime
    known_at: datetime


@dataclass(frozen=True)
class Break:
    """One disagreement between the book and the broker."""

    kind: str
    symbol: str
    detail: str


def _append(path: Path, row: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def _read(path: Path, book: str) -> list[dict[str, object]]:
    if not path.exists():
        return []
    out = [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln]
    return [r for r in out if r.get("book") == book]


def note_sent(directory: Path, book: str, request: OrderRequest, at: datetime) -> None:
    """Log that `book` is about to send `request` (call just before the send)."""
    _append(
        directory / SENT,
        {
            "book": book,
            "client_order_id": request.client_order_id,
            "symbol": request.symbol,
            "side": request.side.value,
            "at": at.astimezone(UTC).isoformat(),
        },
    )


def sent_orders(directory: Path, book: str) -> list[Sent]:
    """The book's logged orders in write order."""
    out: dict[str, Sent] = {}
    for r in _read(directory / SENT, book):  # write order: a void retires only earlier rows
        cid = str(r["client_order_id"])
        if r.get("void"):
            out.pop(cid, None)
        elif cid not in out:
            out[cid] = Sent(
                cid, str(r["symbol"]), Side(str(r["side"])), datetime.fromisoformat(str(r["at"]))
            )
    return list(out.values())


def book_holdings(
    broker: Broker,
    directory: Path,
    book: str,
    splits: Mapping[str, Sequence[tuple[date, float]]] | None = None,
    on: date | None = None,
) -> dict[str, float]:
    """What the book's own filled orders say it holds (signed sum of their filled
    quantities as the broker reports them), never more than the book itself traded."""
    held: dict[str, float] = {}
    for s in sent_orders(directory, book):
        try:
            o = broker.get_order(s.client_order_id)
        except UnknownOrderError:
            continue
        sign = 1.0 if s.side is Side.BUY else -1.0
        held[s.symbol] = held.get(s.symbol, 0.0) + sign * (
            o.filled_quantity or 0.0
        ) * _split_factor(splits, s.symbol, o.filled_at, on)
    return held


def void_missing(broker: Broker, directory: Path, book: str, at: datetime) -> list[str]:
    """On a `picks resume`: retire logged orders the broker has no record of (the send was
    refused or never made), so they stop breaking every reconciliation. Returns their ids."""
    gone: list[str] = []
    for s in sent_orders(directory, book):
        try:
            broker.get_order(s.client_order_id)
        except UnknownOrderError:
            gone.append(s.client_order_id)
            _append(
                directory / SENT,
                {
                    "book": book,
                    "client_order_id": s.client_order_id,
                    "void": True,
                    "at": at.astimezone(UTC).isoformat(),
                },
            )
    return gone


def check(
    sent: Sequence[Sent],
    orders: Mapping[str, Order | None],
    open_orders: Iterable[Order],
    fills: Iterable[Fill],
    positions: Mapping[str, float],
    tolerance: float,
    splits: Mapping[str, Sequence[tuple[date, float]]] | None = None,
    on: date | None = None,
) -> list[Break]:
    """Every break (pure). `orders` maps each logged id to the broker's order or None.
    `splits` maps a symbol to its stored (ex-date, ratio) splits: a fill made before an
    ex-date up to `on` is expected to have become `ratio` times as many shares. A holding
    negative for a short is compared with the signed sum the same way."""
    ids = {s.client_order_id for s in sent}
    touched = {s.symbol for s in sent}
    out: list[Break] = []
    by_order: dict[str, float] = {}
    foreign: set[str] = set()
    for f in fills:
        if f.client_order_id in ids:
            by_order[f.client_order_id] = by_order.get(f.client_order_id, 0.0) + f.quantity
        elif f.client_order_id not in foreign:
            foreign.add(f.client_order_id)
            out.append(Break(UNKNOWN_ORDER, f.symbol, f"fill of order {f.client_order_id}"))
    for oo in open_orders:
        if oo.client_order_id not in ids and oo.client_order_id not in foreign:
            foreign.add(oo.client_order_id)
            out.append(Break(UNKNOWN_ORDER, oo.symbol, f"open order {oo.client_order_id}"))
    expected: dict[str, float] = {}
    for s in sent:
        o = orders.get(s.client_order_id)
        if o is None:
            out.append(Break(MISSING_ORDER, s.symbol, f"{s.client_order_id} not at the broker"))
            continue
        filled = o.filled_quantity or 0.0
        if abs(by_order.get(s.client_order_id, 0.0) - filled) > tolerance:
            out.append(
                Break(
                    MISSING_FILL,
                    s.symbol,
                    f"{s.client_order_id} filled {filled:g}, fills sum "
                    f"{by_order.get(s.client_order_id, 0.0):g}",
                )
            )
        sign = 1.0 if s.side is Side.BUY else -1.0
        expected[s.symbol] = expected.get(s.symbol, 0.0) + sign * filled * _split_factor(
            splits, s.symbol, o.filled_at, on
        )
    for sym in sorted(positions):
        if sym not in touched:
            out.append(Break(UNKNOWN_POSITION, sym, f"broker holds {positions[sym]:g}"))
    for sym in sorted(touched):
        have = positions.get(sym, 0.0)
        if abs(have - expected.get(sym, 0.0)) > tolerance:
            out.append(
                Break(
                    QUANTITY_MISMATCH,
                    sym,
                    f"broker holds {have:g}, orders filled {expected.get(sym, 0.0):g}",
                )
            )
    return out


def _split_factor(
    splits: Mapping[str, Sequence[tuple[date, float]]] | None,
    symbol: str,
    filled_at: datetime | None,
    on: date | None,
) -> float:
    """Product of the ratios of `symbol`'s splits that went ex after the fill, by `on`."""
    factor = 1.0
    if not splits or filled_at is None or on is None:
        return factor
    for ex, ratio in splits.get(symbol, ()):
        if filled_at.astimezone(NEW_YORK).date() < ex <= on:
            factor *= ratio
    return factor


def reconcile(
    broker: Broker,
    directory: Path,
    book: str,
    at: datetime,
    tolerance: float,
    splits: Mapping[str, Sequence[tuple[date, float]]] | None = None,
) -> list[Break]:
    """Read the broker, compare it with the book's log, append the result row, return the
    breaks. A broker read that raises propagates (the caller's failure path engages)."""
    sent = sent_orders(directory, book)
    orders: dict[str, Order | None] = {}
    for s in sent:
        try:
            orders[s.client_order_id] = broker.get_order(s.client_order_id)
        except UnknownOrderError:
            orders[s.client_order_id] = None
    since = min((s.at for s in sent), default=None)
    fills = broker.fills(since) if since is not None else []
    note_fills(directory, book, sent, fills, at)
    breaks = check(
        sent,
        orders,
        broker.open_orders(),
        fills,
        {sym: p.quantity for sym, p in broker.positions().items()},
        tolerance,
        splits,
        at.astimezone(NEW_YORK).date(),
    )
    _append(
        directory / RESULTS,
        {
            "book": book,
            "at": at.astimezone(UTC).isoformat(),
            "ok": not breaks,
            "orders_checked": len(sent),
            "breaks": [[b.kind, b.symbol, b.detail] for b in breaks],
        },
    )
    return breaks


def note_fills(
    directory: Path, book: str, sent: Sequence[Sent], fills: Iterable[Fill], at: datetime
) -> int:
    """Append the book's own fills (orders in its `sent.jsonl`) not yet in `fills.jsonl`,
    each stamped `known_at = at` (when the book learned of it, never earlier). A fill is
    stored once, keyed by the broker's fill id. Returns how many were added."""
    ids = {s.client_order_id for s in sent}
    seen = {str(r["broker_fill_id"]) for r in _read(directory / FILLS, book)}
    added = 0
    for f in fills:
        if f.client_order_id in ids and f.broker_fill_id not in seen:
            seen.add(f.broker_fill_id)
            added += 1
            _append(
                directory / FILLS,
                {
                    "book": book,
                    "client_order_id": f.client_order_id,
                    "symbol": f.symbol,
                    "side": f.side.value,
                    "quantity": f.quantity,
                    "price": f.price,
                    "filled_at": f.filled_at.astimezone(UTC).isoformat(),
                    "broker_fill_id": f.broker_fill_id,
                    "known_at": at.astimezone(UTC).isoformat(),
                },
            )
    return added


def recorded_fills(directory: Path, book: str, now: datetime) -> dict[str, list[RecordedFill]]:
    """The book's stored fills by client order id, only those the book knew by `now`."""
    out: dict[str, list[RecordedFill]] = {}
    for r in _read(directory / FILLS, book):
        known = datetime.fromisoformat(str(r["known_at"]))
        if known <= now:
            out.setdefault(str(r["client_order_id"]), []).append(
                RecordedFill(
                    str(r["side"]),
                    float(str(r["quantity"])),
                    float(str(r["price"])),
                    datetime.fromisoformat(str(r["filled_at"])),
                    known,
                )
            )
    return out


def last_result(directory: Path, book: str) -> dict[str, object] | None:
    """The book's latest reconciliation row, or None."""
    found = _read(directory / RESULTS, book)
    return found[-1] if found else None
