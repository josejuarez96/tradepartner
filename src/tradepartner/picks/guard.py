"""Kill switch of a pick book, derived from its own append-only records (spike pick-book-guard).

**Derived, never a flag.** Every fact is one row of `guard.jsonl` under the picks data
directory, keyed by `book`, written append-only and never rewritten: an `equity` reading, an
`engage` (cause `drawdown`, `hard_loss`, `run_failed` or `reconcile_break`), a manual `stop`,
a `resume` (the only release, with a reason and the equity it resets the reference to), and
`run_start` / `run_end`. `derive` is pure over one book's rows: the switch is engaged when the
latest of engage/stop/resume is not a resume, or when a run started and never ended (a crash)
after the last resume. No setting reaches the derivation, so no config can open an engaged
switch. Another book's rows never count.

Triggers (`triggers`, pure): equity strictly below the high-water mark by more than
`max_drawdown` (default `RiskConfig.max_drawdown`), or strictly below the reference capital
by more than `hard_loss_line` (default 0.20). The reference capital is `start_capital` when
configured, else the first equity the guard saw; a `resume` resets it and the high-water mark
to the equity it records, so a resume is a deliberate fresh start. On a hard loss the next
run plans only a full liquidation (`liquidation_orders`): sell every long, cover every short.

**Alerts (#3940).** `append(..., alert_to=settings)` raises a `pick_guard` alert after an
`engage`, `stop`, `resume` or `liq_capped` row is written (`notify`), and `_liquidate` calls
`notify` for a real run's liquidation orders once they were sent or refused. The row is
always written first and the alert never raises: a store or channel failure is a log line,
never a blocked guard action.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from tradepartner.adapters.broker import OrderRequest, PositionIntent, Side
from tradepartner.config import RiskConfig, Settings
from tradepartner.execution.alerts import raise_alert
from tradepartner.execution.risk import round_down
from tradepartner.picks import journal
from tradepartner.picks.reconcile import Break
from tradepartner.picks.rules import Refused

GUARD = "guard.jsonl"

DRAWDOWN = "drawdown"
HARD_LOSS = "hard_loss"
RUN_FAILED = "run_failed"
RECONCILE_BREAK = "reconcile_break"
MANUAL = "manual"
CRASHED = "run_crashed"

#: The guard rows that raise an alert when `append` is given `alert_to` (#3940).
ALERTED = ("engage", "stop", "resume", "liq_capped")
#: The alert kind every guard event uses (`execution.alerts.EVENT_KINDS`).
ALERT_KIND = "pick_guard"

_log = logging.getLogger(__name__)
_NEW_YORK = ZoneInfo("America/New_York")


class GuardConfig(BaseSettings):
    """Guard thresholds, from `PICKS_GUARD_*` env vars."""

    model_config = SettingsConfigDict(env_prefix="PICKS_GUARD_", extra="ignore")

    max_drawdown: float | None = Field(default=None, gt=0, le=1)
    hard_loss_line: float = Field(default=0.20, gt=0, le=1)
    start_capital: float | None = Field(default=None, gt=0)
    quantity_tolerance: float = Field(default=1e-6, ge=0)
    #: how long a guard alert waits for the store's write lock before it is delivered
    #: through the other channels only (#3940); short, so a busy store never delays a stop
    alert_store_wait_seconds: int = Field(default=5, ge=0, le=60)

    def drawdown_limit(self, risk: RiskConfig) -> float:
        """The configured drawdown limit, else the strategy books' `max_drawdown`."""
        return self.max_drawdown if self.max_drawdown is not None else risk.max_drawdown


@dataclass(frozen=True)
class SwitchState:
    """What the book's rows say now."""

    engaged: bool
    cause: str | None
    detail: str
    since: datetime | None
    reference: float | None
    high_water: float | None
    last_run: str | None  # "started <at>", "ok <at>", "failed <at>" or None


def _now(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


class GuardError(Refused):
    """The guard record does not verify (edited, reordered or cut); nothing is traded."""


def _digest(prev: str, body: Mapping[str, object]) -> str:
    return hashlib.sha256((prev + json.dumps(body, sort_keys=True)).encode()).hexdigest()


def _lines(directory: Path) -> list[dict[str, object]]:
    path = directory / GUARD
    if not path.exists():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln]


def append(
    directory: Path,
    book: str,
    kind: str,
    at: datetime,
    *,
    alert_to: Settings | None = None,
    **fields: object,
) -> None:
    """Append one hash-chained row for `book` (each row hashes the one before it, as the
    list records do). `at` must be tz-aware. Reads only the last row's hash, so a stop works
    even on a record that no longer verifies. With `alert_to`, an `ALERTED` row then raises
    a `pick_guard` alert through that store and its channels (`notify`, never raises)."""
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("at must be tz-aware")
    directory.mkdir(parents=True, exist_ok=True)
    body = {"book": book, "type": kind, "at": _now(at), **fields}
    # one writer at a time (a stop may land mid-run), so the chain never forks
    with (directory / (GUARD + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = _lines(directory)
        prev = str(existing[-1]["hash"]) if existing else ""
        row = {**body, "prev": prev, "hash": _digest(prev, body)}
        with (directory / GUARD).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    # the management journal keeps a row per guard action (never raises: records only)
    journal.note_guard(directory, book, kind, at, fields)
    if alert_to is not None and kind in ALERTED:
        notify(alert_to, book, at, event_message(book, kind, fields))


def event_message(book: str, kind: str, fields: Mapping[str, object]) -> str:
    """The alert text for one guard row (pure)."""
    reason = str(fields.get("reason", "")).strip()
    why = f": {reason}" if reason else ""
    if kind == "engage":
        return (
            f"pick book {book}: kill switch ENGAGED ({fields.get('cause')}){why}; "
            "`picks run` submits nothing until `picks resume`"
        )
    if kind == "stop":
        return f"pick book {book}: stopped by hand{why}"
    if kind == "resume":
        return (
            f"pick book {book}: resumed ({fields.get('released')} released){why}; "
            f"reference reset to {fields.get('equity')}"
        )
    if kind == "liq_capped":
        return (
            f"pick book {book}: liquidation of {fields.get('symbol')} skipped after "
            f"{fields.get('attempts')} attempts; check it by hand, then `picks resume`"
        )
    return f"pick book {book}: guard {kind}{why}"


def alert_book_id(book: str) -> str:
    """The `alerts.book_id` token of a pick book's guard alerts (`picks<book>`)."""
    return "picks" + "".join(c for c in book if c.isalnum())


def notify(s: Settings, book: str, at: datetime, message: str) -> str:
    """Raise one `pick_guard` alert for `book` (#3940). Never raises: a failure is logged
    and returned as the line, so no alert problem can block a guard action."""
    try:
        line = raise_alert(
            s,
            ALERT_KIND,
            message,
            session=at.astimezone(_NEW_YORK).date(),
            book_id=alert_book_id(book),
            clock=lambda: at,
            store_wait_seconds=GuardConfig().alert_store_wait_seconds,
        )
    except Exception as exc:  # raise_alert never raises; a bad PICKS_GUARD_* value can
        line = f"not delivered ({type(exc).__name__})"
    if line != "stored":
        _log.warning("pick book %s guard alert: %s", book, line)
    return line


def rows(directory: Path, book: str) -> list[dict[str, object]]:
    """This book's rows in write order, after verifying the whole file's hash chain.
    Raises `GuardError` when it does not verify."""
    prev, out = "", []
    for r in _lines(directory):
        body = {k: v for k, v in r.items() if k not in ("prev", "hash")}
        if r.get("prev") != prev or r.get("hash") != _digest(prev, body):
            raise GuardError("refused: the guard record does not verify (edited or reordered)")
        prev = str(r["hash"])
        if r.get("book") == book:
            out.append(body)
    return out


def derive(book_rows: Iterable[Mapping[str, object]], cfg: GuardConfig) -> SwitchState:
    """The switch state from one book's rows (pure). Latest engage/stop/resume wins; a run
    with no end after the last resume engages as `run_crashed`."""
    engaged, cause, detail, since = False, None, "", None
    ref = cfg.start_capital
    high = ref
    pending: str | None = None
    last_run: str | None = None
    for r in book_rows:
        kind, at = r["type"], datetime.fromisoformat(str(r["at"]))
        if kind == "equity":
            eq = float(str(r["equity"]))
            ref = eq if ref is None else ref
            high = eq if high is None else max(high, eq)
        elif kind in ("engage", "stop"):
            engaged, since = True, at
            cause = str(r["cause"]) if kind == "engage" else MANUAL
            detail = str(r.get("reason", ""))
        elif kind == "resume":
            engaged, cause, detail, since, pending = False, None, "", None, None
            ref = high = float(str(r["equity"]))
        elif kind == "run_start":
            pending = str(r["run_id"])
            last_run = f"started {r['at']}"
        elif kind == "run_end":
            pending = None
            last_run = f"{r['outcome']} {r['at']}"
    if pending is not None and not engaged:
        engaged, cause, since = True, CRASHED, None
        detail = f"run {pending} started and never ended"
    return SwitchState(engaged, cause, detail, since, ref, high, last_run)


def capped_symbols(book_rows: Iterable[Mapping[str, object]]) -> list[str]:
    """Names whose liquidation hit the attempt cap and was skipped, since the last `resume`
    (pure): the items `discovery status` shows as ATTENTION until the owner checks them."""
    names: set[str] = set()
    for r in book_rows:
        if r["type"] == "resume":
            names.clear()
        elif r["type"] == "liq_capped":
            names.add(str(r["symbol"]))
    return sorted(names)


def triggers(state: SwitchState, equity: float, cfg: GuardConfig, risk: RiskConfig) -> str | None:
    """`hard_loss`, `drawdown` or None for this equity reading (pure). A non-finite or
    non-positive equity raises ValueError, so the caller's failure path engages the switch."""
    if not math.isfinite(equity) or equity <= 0:
        raise ValueError(f"equity {equity} is not a positive number")
    ref = state.reference if state.reference is not None else equity
    high = max(state.high_water if state.high_water is not None else equity, equity)
    if equity < ref * (1 - cfg.hard_loss_line):
        return HARD_LOSS
    if equity < high * (1 - cfg.drawdown_limit(risk)):
        return DRAWDOWN
    return None


def explain(state: SwitchState) -> str:
    """One line saying why the book is stopped."""
    since = f" since {state.since.isoformat()}" if state.since else ""
    why = f": {state.detail}" if state.detail else ""
    return f"kill switch ENGAGED ({state.cause}){since}{why}"


def run_is_open(book_rows: Iterable[Mapping[str, object]], run_id: str) -> bool:
    """Whether `run_id` has a `run_start` in the record and no `run_end` after it (pure):
    the only kind of run that may send orders."""
    open_ = False
    for r in book_rows:
        if r["type"] == "run_start" and r.get("run_id") == run_id:
            open_ = True
        elif r["type"] == "run_end" and open_:
            open_ = False
    return open_


def engaged_apart_from(book_rows: Iterable[Mapping[str, object]], run_id: str) -> bool:
    """Whether the switch is engaged by anything but this run's own `run_start` (pure): a
    stop or engage written after the run began, or one it missed at its gate."""
    return derive(
        [r for r in book_rows if not (r["type"] == "run_start" and r.get("run_id") == run_id)],
        GuardConfig(),
    ).engaged


def liquidation_orders(
    positions: Mapping[str, float],
    on: date,
    book_id: str,
    quantity_decimals: int,
    attempts: Mapping[str, int] | None = None,
) -> list[OrderRequest]:
    """Sell every long and buy back every short, by quantity rounded down to
    `quantity_decimals`; ids are deterministic per day, so a repeat is never a second order.
    `attempts` maps a symbol to how many earlier orders of the day ended without closing it
    (cancelled, rejected, expired): a retry gets a new id suffix, an unsure send keeps its id."""
    out: list[OrderRequest] = []
    for sym, qty in sorted(positions.items()):
        size = round_down(abs(qty), quantity_decimals)
        if size <= 0:
            continue
        side = Side.SELL if qty > 0 else Side.BUY
        n = (attempts or {}).get(sym, 0)
        oid = f"pick-{book_id}-liq-{on:%Y%m%d}-{sym}-{side.value}" + (f"-r{n}" if n else "")
        intent = PositionIntent.SELL_TO_CLOSE if qty > 0 else PositionIntent.BUY_TO_CLOSE
        out.append(OrderRequest(oid, sym, side, quantity=size, position_intent=intent))
    return out


def engage_on_breaks(
    directory: Path,
    book: str,
    breaks: list[Break],
    at: datetime,
    *,
    alert_to: Settings | None = None,
) -> None:
    """Append the engage row for a reconciliation break (alerting through `alert_to`)."""
    append(
        directory,
        book,
        "engage",
        at,
        alert_to=alert_to,
        cause=RECONCILE_BREAK,
        reason="; ".join(f"{b.kind} {b.symbol}: {b.detail}" for b in breaks),
    )
