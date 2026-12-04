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

import fcntl
import json
import math
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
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
SIZES = "sent_sizes.jsonl"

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
    quantity: float | None = None
    notional: float | None = None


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
            "quantity": request.quantity,
            "notional": request.notional,
        },
    )


def sent_orders(directory: Path, book: str, now: datetime | None = None) -> list[Sent]:
    """The book's logged orders in write order. A size the broker's record supplied later
    (`note_sizes`) counts only when the book knew it by `now` (every size, when `now` is
    None)."""
    out: dict[str, Sent] = {}
    recorded = _recorded_sizes(directory, book, now)
    for r in _read(directory / SENT, book):  # write order: a void retires only earlier rows
        cid = str(r["client_order_id"])
        if r.get("void"):
            out.pop(cid, None)
        elif cid not in out:
            quantity, notional = _size(r.get("quantity")), _size(r.get("notional"))
            if quantity is None and notional is None:  # a row from before sizes were logged
                quantity, notional = recorded.get(cid, (None, None))
            out[cid] = Sent(
                cid,
                str(r["symbol"]),
                Side(str(r["side"])),
                datetime.fromisoformat(str(r["at"])),
                quantity,
                notional,
            )
    return list(out.values())


def _recorded_sizes(
    directory: Path, book: str, now: datetime | None = None
) -> dict[str, tuple[float | None, float | None]]:
    """The sizes `note_sizes` stored from the broker's order records, by client order id,
    those known by `now` when given (the first row for an order wins; an unreadable file, a
    damaged line or a bad size is skipped, never raised)."""
    out: dict[str, tuple[float | None, float | None]] = {}
    try:
        lines = (directory / SIZES).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return out
    for line in lines:
        try:
            r = json.loads(line)
            known = datetime.fromisoformat(str(r["known_at"]))
            cid = r["client_order_id"]
            if r.get("book") != book or not isinstance(cid, str) or known.tzinfo is None:
                continue
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            continue
        if now is not None and known > now:
            continue
        quantity, notional = _size(r.get("quantity")), _size(r.get("notional"))
        if (quantity is not None or notional is not None) and cid not in out:
            out[cid] = (quantity, notional)
    return out


def note_sizes(
    directory: Path,
    book: str,
    sent: Sequence[Sent],
    orders: Mapping[str, Order | None],
    at: datetime,
) -> int:
    """For each logged order whose `sent.jsonl` row has no size (sent before sizes were
    logged), store the size the broker's own order record carries (the quantity or notional
    that was submitted: a recorded fact, never an estimate), stamped `known_at = at`. An
    order the broker does not know, or whose record has no usable size, stays unsized.
    Append-only, under one lock held across the read and the write. Returns the rows added;
    never raises (a file error leaves the order unsized)."""
    try:
        with _lock(directory, SIZES):
            have = _recorded_sizes(directory, book)
            added = 0
            for s in sent:
                o = orders.get(s.client_order_id)
                if o is None or s.client_order_id in have or s.quantity or s.notional:
                    continue
                quantity, notional = _size(o.quantity), _size(o.notional)
                if quantity is None and notional is None:
                    continue
                _append(
                    directory / SIZES,
                    {
                        "book": book,
                        "client_order_id": s.client_order_id,
                        "quantity": quantity,
                        "notional": notional,
                        "source": "broker_order",
                        "known_at": at.astimezone(UTC).isoformat(),
                    },
                )
                added += 1
            return added
    except (OSError, ValueError):
        return 0


def _size(x: object) -> float | None:
    """A recorded size (records only, #3887): a finite positive number, else None, so a
    damaged size can never refuse a run."""
    try:
        v = float(str(x)) if x is not None else None
    except ValueError:
        return None
    return v if v is not None and math.isfinite(v) and v > 0 else None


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
    _, fills_problem = note_fills(directory, book, sent, fills, at)
    note_sizes(directory, book, sent, orders, at)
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
            **({"fills_store": fills_problem} if fills_problem else {}),
        },
    )
    return breaks


def _fill_rows(path: Path, book: str) -> tuple[list[dict[str, object]], str]:
    """The book's rows of `fills.jsonl` and a problem line: a line that is not valid JSON or
    lacks a field (a write cut off mid-line) is skipped and named, never raised, so the
    broker reconciliation that stores fills cannot be stopped by this file."""
    if not path.exists():
        return [], ""
    rows: list[dict[str, object]] = []
    bad = 0
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        return [], (
            f"{path.name} cannot be read ({err.__class__.__name__}); no fill is appended to "
            f"it until you inspect {path}"
        )
    for ln in text.splitlines():
        if not ln:
            continue
        try:
            r = json.loads(ln)
            if r.get("book") == book:
                for key in ("client_order_id", "side"):
                    r[key]
                float(str(r["quantity"]))
                float(str(r["price"]))
                datetime.fromisoformat(str(r["filled_at"]))
                datetime.fromisoformat(str(r["known_at"]))
                rows.append(r)
        except (ValueError, KeyError, TypeError, AttributeError):
            bad += 1
    problem = (
        f"{path.name} is torn: {bad} line(s) cannot be read (a write cut off?); no fill is "
        f"appended to it until you inspect {path} and restore or truncate it by hand"
        if bad
        else ""
    )
    return rows, problem


def fills_file_problem(directory: Path, book: str) -> str:
    """A line naming `fills.jsonl` when it holds a torn line, else an empty string."""
    return _fill_rows(directory / FILLS, book)[1]


@contextmanager
def _fills_lock(directory: Path) -> Iterator[None]:
    """An exclusive lock on the fills file's own lock file, held across the read of what is
    stored and the append (two overlapping runs never both store the same fill)."""
    with _lock(directory, FILLS):
        yield


@contextmanager
def _lock(directory: Path, name: str) -> Iterator[None]:
    """An exclusive lock on `name`'s own lock file in `directory`."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"{name}.lock").open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _fill_key(r: Mapping[str, object], line: int) -> str:
    """One broker fill's identity across its revisions (a row with no id stands alone)."""
    return str(r["broker_fill_id"]) if "broker_fill_id" in r else f"line-{line}"


def _same_fill(r: Mapping[str, object], f: Fill) -> bool:
    """Whether the stored revision `r` says what the broker's fill `f` says now."""
    return (
        float(str(r["quantity"])) == f.quantity
        and float(str(r["price"])) == f.price
        and datetime.fromisoformat(str(r["filled_at"])) == f.filled_at.astimezone(UTC)
    )


def note_fills(
    directory: Path, book: str, sent: Sequence[Sent], fills: Iterable[Fill], at: datetime
) -> tuple[int, str]:
    """Append the book's own fills (orders in its `sent.jsonl`) that `fills.jsonl` does not
    already say, each stamped `known_at = at` (when the book learned of it, never earlier),
    under a lock held across the read and the append. A fill the broker later corrects is
    appended again as a new revision under the same `broker_fill_id` (the old row stays);
    `recorded_fills` reads the latest revision known by the read time. Returns (how many rows
    were added, a problem line). A torn file is refused with a line naming it and nothing is
    appended; this never raises, so the reconciliation that calls it always completes."""
    ids = {s.client_order_id for s in sent}
    path = directory / FILLS
    try:
        with _fills_lock(directory):
            rows, problem = _fill_rows(path, book)
            if problem:
                return 0, problem
            latest = {_fill_key(r, i): r for i, r in enumerate(rows)}  # file order: last wins
            added = 0
            for f in fills:
                if f.client_order_id not in ids:
                    continue
                have = latest.get(f.broker_fill_id)
                if have is not None and _same_fill(have, f):
                    continue
                row: dict[str, object] = {
                    "book": book,
                    "client_order_id": f.client_order_id,
                    "symbol": f.symbol,
                    "side": f.side.value,
                    "quantity": f.quantity,
                    "price": f.price,
                    "filled_at": f.filled_at.astimezone(UTC).isoformat(),
                    "broker_fill_id": f.broker_fill_id,
                    "known_at": at.astimezone(UTC).isoformat(),
                }
                latest[f.broker_fill_id] = row
                added += 1
                _append(path, row)
            return added, ""
    except OSError as err:
        return 0, f"{FILLS} not written: {err.__class__.__name__}"


def recorded_fills(directory: Path, book: str, now: datetime) -> dict[str, list[RecordedFill]]:
    """The book's stored fills by client order id: for each broker fill, its latest revision
    the book knew by `now` (a torn line is skipped; `fills_file_problem` names it)."""
    chosen: dict[str, dict[str, object]] = {}
    for i, r in enumerate(_fill_rows(directory / FILLS, book)[0]):
        known = datetime.fromisoformat(str(r["known_at"]))
        key = _fill_key(r, i)
        earlier = chosen.get(key)
        if known <= now and (
            earlier is None or known >= datetime.fromisoformat(str(earlier["known_at"]))
        ):
            chosen[key] = r  # the latest revision the book knew by `now`
    out: dict[str, list[RecordedFill]] = {}
    for r in chosen.values():
        out.setdefault(str(r["client_order_id"]), []).append(
            RecordedFill(
                str(r["side"]),
                float(str(r["quantity"])),
                float(str(r["price"])),
                datetime.fromisoformat(str(r["filled_at"])),
                datetime.fromisoformat(str(r["known_at"])),
            )
        )
    return out


def last_result(directory: Path, book: str) -> dict[str, object] | None:
    """The book's latest reconciliation row, or None."""
    found = _read(directory / RESULTS, book)
    return found[-1] if found else None
