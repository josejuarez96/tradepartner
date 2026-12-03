"""The risk-gated wrapper's core: the shared clock, the rejection allowlist, the
halt path and the replay (Phase 4 spec req 4; ADR 0007 points 1, 3, 4, 5 and 7;
ADR 0010 points 2 and 4; plan T60).

**The allowlist.** One frozen constant per `Broker` method, never config, pinned
by a test (ADR 0010 point 4): `submit` empty (a "not tradable" or "not
fractionable" rejection at submit means state changed mid-run, "insufficient
buying power" that the ledger and the broker disagree, "market closed" a
scheduling fault); `cancel` `{OrderNotOpenError}` (the order finished first:
journaled `cancel_noop`, not a fault); every other method empty. `classify`
leaves a `BaseException` that is not an `Exception` (an interrupt) untouched,
checks `SystemFaultError` first, so no subclass can ever pass as a rejection,
then the method's constant, and halts on everything else, a type nobody
classified included.

**The shared clock.** The wrapper and the adapter hold one clock object (ADR
0007 point 5, checked by identity on the adapter's `clock` attribute; the
`Broker` ABC exposes none). `read_clock` turns an exception, a non-`datetime`
or a naive value into `ClockError`, and so does a reading earlier than the
wrapper's previous one. `clock_precheck` runs before each phase's first submit
(ADR 0010 point 2): the identity, then a well-formed reading not earlier than
the last `ok` daily ingest of the price source's `finished_at`
(`last_ok_price_ingest`: an EDGAR, backfill or repair run never counts, #1440
Q3) and not later than the close of the session `risk.clock_max_sessions_late`
sessions after S.

**The halt path** (`halt`, also the run's halt entry point, T63), in the req 4
order. A wrapper built with `book_id` first reads the run's window's book: when
it is another book's (`BookMismatchError`, #1400), the halt is refused before
step 1, whatever the fault, so it never engages that book's switch, cancels
its orders through this book's broker, or writes its alert or result row; the
refusal (chained from the fault) propagates and the run is left as an
interrupted one for that book's own `paper resume`. A wrapper with no
`book_id` (H1's) never reads it here:

1. the `kill_switch` `engaged` row (source `fault`, the fault's type, the
   message as its reason) through T59's `switch.engage`, which retries the
   lock; when the write still fails, the `kill_switch_write_failed` alert goes
   through every non-store channel and the process exits non-zero with a code
   distinct from a crash's (`SystemExit(WRITE_FAILED_EXIT_CODE)`, `!=
   CRASH_EXIT_CODE`, #515) with nothing else done. The
   `engaged` row is where the fault is journaled with its type; the result row
   (step 5) repeats the type with the full message. `StaleDataError` initially
   writes no `engaged` row; a bad fill found by its halt read engages the switch;
2. best-effort cancels of the run's **acknowledged** non-terminal orders,
   oldest first. A `pending` order (no broker-acknowledged event) gets neither
   a cancel nor a read: `paper resume` settles it. Before every cancel call a
   non-terminal `cancel_requested` event with reason `halt`; after it,
   `cancel_noop` (`OrderNotOpenError`, the allowlist) or `cancel_failed` (any
   other exception: the halt stands), both also with reason `halt`, so the
   halt is visible on every event of the cancel and `plan.decision_state`'s
   test (a `cancel_requested` **or** `cancel_failed` with reason `halt`) holds
   whichever row a reader meets. A successful call writes nothing more: the
   outcome is read back;
3. one T58 `collect` per order a cancel was requested for, so its fills are
   journaled and its terminal event only once it is already done; an order
   still `pending_cancel` stays in flight for the next run's step 3 or `paper
   resume`. A failed read is journaled `cancel_failed` (reason `halt`) and the
   halt stands. **A `ClockError` from the read** (the broker-clock skew check,
   which every read of the account-wide feed meets again) is not a new fault:
   the halt stands, the switch stays engaged, and the alert and the result row
   name it (#375). A rejection verdict a read returns is named in the alert
   too (T58's handoff: a halt-path caller never drops one). An out-of-band fill
   engages the switch with its band violation as the reason. With
   `write_offs`, each read back-fills the `written_off` row of a terminal buy
   of a pending rebalance that lacks one (T58);
4. the alert, run-scoped, after one checked clock reading (so a clock gone bad
   sets `clock_fault`): `stale_data` for `StaleDataError`; else, by
   `_FAULT_ALERT_KINDS`, `reconciliation` for a `ReconciliationError`,
   `rejection_cap` for a `RejectionCapError`, `skip_cap` for a `SkipCapError`,
   and `halted` for any other fault (owner decision 2026-10-03, #644, Option
   A: one alert per halt, never a second `halted`);
5. the run's `paper_run_results` row, `halted` (or `stale`), with the fault's
   type, the message and `clock_fault`;
6. re-raises the fault.

**A store fault never cuts the halt short.** After the `engaged` row, every
write is best-effort: a failed `cancel_requested` row skips that order's cancel
call (no call without its journal row), any other failed write (an outcome
event, the alert, the result row) is noted and the halt goes on, and the
original fault is always the one re-raised, carrying every such failure as an
exception note (`add_note`), which the run's crash output (T63's `run_failed`)
reports. The switch is already engaged, so the next run halts whatever is lost.

**Clock faults on the halt path** (Definitions). After a `ClockError`, the
fault itself or any met on the way (a reading that raises, is malformed or
goes back, or a skew in a read), every row the halt path writes is stamped by
`store.db.utc_now()`, the clock is never read again, and the result row's
`clock_fault` is set. So a clock that keeps raising still gets the `engaged`
row first.

**The replay** (ADR 0007 point 3, ADR 0010 point 3). A
`DuplicateClientOrderIdError` from `submit` can only mean the journal and the
broker disagree. `replay` fetches the order: identical fields (id, symbol,
side, notional, quantity) adopt it, journaled as a non-terminal `replay` event
carrying the broker's order id; any difference, or a failed fetch, raises
`SystemFaultError`, which halts.

**The order shape** (ADR 0015 seam 3, plan T135b). Every `Order` the broker
returns from `get_order` on the submit path (the acknowledgement poll and the
replay fetch) is journaled as its event first (`accepted` or `replay`,
`raw_json` included), and every `Order` from `submit` follows its
acknowledgement's `accepted` event (no event carries `submit`'s own reply); each
is then passed `risk.order_shape_violation`: an
order that is not a market, day, `us_equity`, `simple` order with no limit or
stop price and no legs raises `SystemFaultError` naming `refused_order_shape`,
and nothing further is submitted. It is a fault after a submit, never a
pre-submit `LimitBreachError`, so the zero-submit contract of step 6 below is
untouched: the run's halt path writes the `kill_switch` row with that reason
and cancels the open orders (ADR 0007), and `paper resume` settles the order
as any other halted one. `submit`'s own `Order` is checked after the
`accepted` event its acknowledgement journals (the detail names its offending
fields). So an order of another kind on the account, however it got there,
halts rather than reconciles. Every `orders` row this module writes carries
the shape columns at `schema.ORDER_SHAPE_DEFAULTS` explicitly.

Every message journaled or sent is scrubbed of the configured secrets first.

**The two-phase driver** (`execute`, spec req 3, plan T60b) trades one batch:
the pending rebalance's journaled decisions, both sides, and the forced exits
handed to it, each once. Every fact is read once per phase from the journal and
from the store at close(S-1) (`live_actions_as_of`), so the ledger, the
residues, the decision states and the reference prices share one frame (#518).
`price_of` is the close(S-1) close over the split ratios with ex-date in
(S-1, S] known at close(S-1) (`planning.reference_prices`). The batch's and the
ledger's names must have one: a missing bar halts the phase at its read. A name
only a non-terminal own order brings in is priced if it can be, and a missing
price halts only when a number reads it, so one stale order of an unrelated
name does not halt every batch (#569, owner option (b)). The open-sell check
reads only the batch's names' open sells (`_open_sells`); the open-buy reserve
prices every open quantity buy, so a batch holding any buy decision (whether
or not a buy is still open) runs it once on the first book, before any sell is
submitted, and halts there on a missing price. That pre-check runs only after
one read of the derived switch (`_engaged`) finds it clear: an engaged switch
skips the pre-check, and the phases' own reads (step 2) end the batch
`skipped_kill_switch` (or `ok`, nothing submitted, when no phase has an
attempt), never a fault from a price a skipped batch would not read (#692,
owner Q1 = B; keyed on any buy decision, owner Q2). Only a run-lock holder
releases the switch, so it cannot clear between those reads. The costs that
size the buys and the cash rule are the window's frozen `costs.*` keys
(`config.FROZEN_COSTS_KEYS`, #534), read with each phase's book; a window whose
`frozen_json` lacks them raises `ValueError` before any broker call, never
falling back to `settings.costs`. Each phase, in order:

1. its open decisions (`reattempts.attempt_scope`); a phase with none stops here;
2. the derived switch, after `switch.engage_from_overrides`: engaged ends the
   batch `skipped_kill_switch`, nothing written, nothing submitted (read again
   before every submit, step 8: a mid-phase kill keeps what was already sent and
   closes the phase's unsent orders `not_received`; #2182);
3. the clock pre-check; a name with no listing at close(S-1) refused
   (`ValueError`) before any broker call; the phase's `assets` read;
4. the orders: `phases.sell_orders`, or, for buys, `phases.buy_orders` over the
   **one cash read**, max(0, `account().cash` - `reserve.open_buy_reserve`),
   never `buying_power`. The declared stub (plan T60b, development-process.md
   "Plan shape" rule 4): if T48b finds paper `cash` lags same-session proceeds,
   its amendments change this one read (`_buys_cash`), a size-S issue here;
   on a book in `paper.execution` that cash is less the sleeve c x E (E the
   ledger equity at the reference prices of the buys phase's read, c the book's
   `cash_sleeve_fraction`), floored at zero (paper spec amendment 2026-11-01
   item 3, T370), and the batch ends with item 6's `paper_execution` line;
5. every `OrderRequest` built and validated (`phases.requests_for`): a
   `ValueError` halts the phase before any request reaches the broker;
6. `risk.check_phase` against that same cash, with the batch's decisions and
   the session's `orders` rows as `rows_on_session` (a `position_side` other
   than long is `refused_position_side`, ADR 0015 seam 2): a violation raises
   `LimitBreachError` (any `limit_breach`) or `SkipCapError` with zero submits,
   after a `missed` `rebalance_events` row with that reason when the **batch**
   held the rebalance's decisions, whichever phase breached (a
   forced-exits-only batch leaves it pending); a skip-cap halt writes no
   `decision_events` row;
7. one write chunk: the phase-time `skipped` rows, then the `orders` rows
   (`sells_in_flight_at_submit` true on a sell, `not last` on a buy) and their
   `pending` events, committed before the first submit;
8. before each submit, the derived switch read again (engaged: the unsent
   orders closed `not_received`, the batch `skipped_kill_switch`, #2182) and
   then, last, the submit-window test (closed: the same close, #2178); then each
   submit, then `get_order` every `paper.poll_interval_seconds` until the
   broker knows the order (`UnknownOrderError` meanwhile is "not yet") or
   `paper.accept_wait_max_seconds` passes; the `accepted` event carries the
   broker's order id. The first order of a run past that bound is journaled
   `pending_unresolved` (T202b, paper spec amendment 2026-10-18 item 4, ADR
   0023 D2) with one `pending_unresolved` alert, and the batch goes on: before
   the next submit the clock pre-check and the submit-window test run again
   (a closed window cancels the journaled-but-unsent orders `not_received`).
   The unresolved order is left out of the sells' wait and of every
   collection, its sell's proceeds are left out of the buys' cash, and the
   next run's step 3 settles it by a read-back. A second order past the bound
   in the same run (counted from the run's journaled `pending_unresolved`
   events) raises `AcknowledgementTimeoutError`, its order left `pending`.
   A duplicate id goes through `replay`.

Between the phases the sells are polled until all are terminal or
`paper.sell_wait_seconds` has passed since the open, then collected (T58); a
rejection verdict raises `RejectionCapError`. A batch with no buys (forced
exits only, or sells only) returns right after its sells' submits without
polling or collecting them, so its rejection cap relies on the run's step 7b
collection (T63d), not on this module (#534). The buys phase reads its facts
after that collection, so its scope's `last` and every buy's
`sells_in_flight_at_submit` agree. It ends by collecting its buys with a
`WriteOffContext` (T58), so a submitted buy that expires unfilled or is
rejected is `written_off` as soon as that collection returns, then appending
`reattempts.write_offs`' rows for every buy its sizing deferred (`completed`
only when it sized and submitted; a switch read engaged before its first
submit writes off no deferred buy). Every exception `execute` raises is a
fault for the caller's halt path (`halt`); `execute` writes no result row:
`BatchOutcome.status` is the run's to journal.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Any, NoReturn, Protocol
from zoneinfo import ZoneInfo

import duckdb
import polars as pl
from pydantic import ValidationError

from tradepartner.adapters.broker import (
    TERMINAL_STATUSES,
    UNRESOLVED_ASSET,
    Account,
    Asset,
    Broker,
    DuplicateClientOrderIdError,
    Order,
    OrderNotOpenError,
    OrderRequest,
    PositionIntent,
    Side,
    UnknownOrderError,
    canonical_symbol,
)
from tradepartner.backtest.costs import Commissions
from tradepartner.calendar import all_sessions, previous_session, session_close
from tradepartner.config import (
    FROZEN_COSTS_KEYS,
    CostsConfig,
    RiskConfig,
    Settings,
    render_validation_errors,
    secret_values,
)
from tradepartner.errors import (
    AcknowledgementTimeoutError,
    AssetNotFoundError,
    AssetNotTradableError,
    ClockError,
    LimitBreachError,
    NotFractionableError,
    ReconciliationError,
    RejectionCapError,
    SkipCapError,
    StaleDataError,
    SystemFaultError,
)
from tradepartner.execution import breaks as break_rules
from tradepartner.execution import phases, switch
from tradepartner.execution.alerts import Alerter
from tradepartner.execution.buy_timing import arm_for, execution_for
from tradepartner.execution.collect import (
    Connect,
    PriceBand,
    WriteOffContext,
    collect,
    note_unjudged,
)
from tradepartner.execution.ledger import Ledger, from_journal
from tradepartner.execution.lock import sandbox_store_refusal
from tradepartner.execution.plan import SHORT, BuyCosts, DecisionState, decision_state, residue
from tradepartner.execution.planning import current_listings, reference_prices
from tradepartner.execution.reattempts import attempt_scope, write_offs
from tradepartner.execution.reconcile_run import order_symbols
from tradepartner.execution.reserve import open_buy_reserve
from tradepartner.execution.risk import (
    OpenSell,
    Skip,
    Violation,
    Violations,
    _buy_cash,
    check_phase,
    open_sold,
    order_shape_violation,
    round_down,
    skip_cap,
    unfilled_sells,
)
from tradepartner.execution.symbols import broker_symbol
from tradepartner.ingest_status import MODE as INGEST_MODE
from tradepartner.ingest_status import OK as INGEST_OK
from tradepartner.ingest_status import PRICE_SOURCE
from tradepartner.store.asof import listings_as_of, live_actions_as_of
from tradepartner.store.db import utc_now
from tradepartner.store.delistings import DELISTED, listing_ends_as_of
from tradepartner.store.journal import (
    ACKNOWLEDGED_ORDER_STATUSES,
    TERMINAL_ORDER_STATUSES,
    DecisionEventRow,
    DecisionRow,
    OrderedFill,
    OrderEventRow,
    OrderRow,
    PaperRunResultRow,
    PaperRunRow,
    PaperWindowRow,
    RebalanceEventRow,
    ReconcileBreakRow,
    adjustments_for,
    append,
    check_book_id,
    decisions_for,
    fills_for,
    kill_switch_events_for,
    non_terminal_orders,
    open_breaks,
    order_events_for,
    orders_for,
    pending_orders,
    positions_daily_for,
    reconciliations_for,
    runs_for,
)
from tradepartner.store.schema import DEFAULT_BOOK_ID, HALT_REASON, LONG, ORDER_SHAPE_DEFAULTS
from tradepartner.timeutil import ensure_tz_aware_utc

__all__ = [
    "ACCOUNT_ALLOWLIST",
    "ALLOWLISTS",
    "ASSETS_ALLOWLIST",
    "CANCEL_ALLOWLIST",
    "CASH_ACTIVITIES_ALLOWLIST",
    "CRASH_EXIT_CODE",
    "FILLS_ALLOWLIST",
    "GET_ORDER_ALLOWLIST",
    "GET_ORDER_BY_BROKER_ID_ALLOWLIST",
    "OPEN_ORDERS_ALLOWLIST",
    "POSITIONS_ALLOWLIST",
    "SUBMIT_ALLOWLIST",
    "WRITE_FAILED_EXIT_CODE",
    "BatchOutcome",
    "BookMismatchError",
    "RiskGatedBroker",
    "TradingCalendar",
    "Verdict",
    "classify",
    "last_ok_price_ingest",
]

#: The rejection allowlist, one frozen constant per `Broker` method (module
#: docstring). Changing one is a safety-reviewed change (ADR 0007, ADR 0010).
#: The three per-name refusals `submit` allows (paper spec amendment 2026-10-18
#: item 2, ADR 0023 D2, T202): a skip on a buy, a `ReconciliationError` on a sell.
SUBMIT_ALLOWLIST: tuple[type[Exception], ...] = (
    AssetNotFoundError,
    NotFractionableError,
    AssetNotTradableError,
)
#: The skip reason each allowlisted refusal journals on a buy.
_REFUSAL_REASONS: tuple[tuple[type[Exception], str], ...] = (
    (AssetNotFoundError, "skip_asset_unknown"),
    (NotFractionableError, "skip_not_fractionable"),
    (AssetNotTradableError, "skip_untradable"),
)
#: The reasons the run's `skipped` alert names (the three per-name ones).
_ALERTED_SKIPS = frozenset(reason for _, reason in _REFUSAL_REASONS)
CANCEL_ALLOWLIST: tuple[type[Exception], ...] = (OrderNotOpenError,)
GET_ORDER_ALLOWLIST: tuple[type[Exception], ...] = ()
GET_ORDER_BY_BROKER_ID_ALLOWLIST: tuple[type[Exception], ...] = ()
OPEN_ORDERS_ALLOWLIST: tuple[type[Exception], ...] = ()
FILLS_ALLOWLIST: tuple[type[Exception], ...] = ()
POSITIONS_ALLOWLIST: tuple[type[Exception], ...] = ()
ACCOUNT_ALLOWLIST: tuple[type[Exception], ...] = ()
ASSETS_ALLOWLIST: tuple[type[Exception], ...] = ()
#: `cash_activities` (plan T183b, #1583) is read outside this wrapper — the
#: reconciliation reads it from the broker directly — so it is allowlisted
#: empty for the interface's sake and never classified by a call here.
CASH_ACTIVITIES_ALLOWLIST: tuple[type[Exception], ...] = ()

#: Each `Broker` method's constant, keyed by the method's own name (taken from the
#: ABC, so a renamed method fails here, and the `fills` key is not a SQL literal).
ALLOWLISTS: Mapping[str, tuple[type[Exception], ...]] = MappingProxyType(
    {
        Broker.submit.__name__: SUBMIT_ALLOWLIST,
        Broker.cancel.__name__: CANCEL_ALLOWLIST,
        Broker.get_order.__name__: GET_ORDER_ALLOWLIST,
        Broker.get_order_by_broker_id.__name__: GET_ORDER_BY_BROKER_ID_ALLOWLIST,
        Broker.open_orders.__name__: OPEN_ORDERS_ALLOWLIST,
        Broker.fills.__name__: FILLS_ALLOWLIST,
        Broker.positions.__name__: POSITIONS_ALLOWLIST,
        Broker.account.__name__: ACCOUNT_ALLOWLIST,
        Broker.assets.__name__: ASSETS_ALLOWLIST,
        Broker.cash_activities.__name__: CASH_ACTIVITIES_ALLOWLIST,
    }
)

#: An uncaught exception's exit status (Python/typer's default). Named here so the
#: two codes are defined side by side and nothing hardcodes `1` to mean "crashed".
CRASH_EXIT_CODE = 1

#: The exit status when the `engaged` row itself cannot be written (spec req 4):
#: distinct from `CRASH_EXIT_CODE` so the launchd plist and the runbook can tell a
#: failed halt write apart from an ordinary crash (#366 Q22 (ii), #515). Also
#: distinct from `cli.USAGE_ERROR` (2), so a bad CLI flag never looks like one.
WRITE_FAILED_EXIT_CODE = 3

_logger = logging.getLogger(__name__)
_NEW_YORK = ZoneInfo("America/New_York")
_MASK = "***"
_FAULT = "fault"
_RUN = "run"
_HALTED = "halted"
_STALE = "stale"
_STALE_DATA = "stale_data"
_CANCEL_REQUESTED = "cancel_requested"
_CANCEL_NOOP = "cancel_noop"
_CANCEL_FAILED = "cancel_failed"
_REPLAY = "replay"
_PENDING_UNRESOLVED = "pending_unresolved"
_NOT_RECEIVED = "not_received"
_READ_CLOCK_NOTE = "halt read stands on ClockError"
#: The halt alert's kind for a fault type with a more specific mapping than
#: `_HALTED` (owner decision 2026-10-03, #644, Option A), most specific first:
#: none of these three is a subclass of another, so checking order among them
#: does not matter, but a future subclass of one must still be checked before
#: its parent would be. `StaleDataError` and every other fault keep their own,
#: unmapped kinds (`_STALE_DATA`, `_HALTED`).
_FAULT_ALERT_KINDS: tuple[tuple[type[Exception], str], ...] = (
    (ReconciliationError, "reconciliation"),
    (RejectionCapError, "rejection_cap"),
    (SkipCapError, "skip_cap"),
)


def _alert_kind(fault: Exception) -> str:
    """`_FAULT_ALERT_KINDS`'s kind for `fault`'s most specific mapped type, else
    `_HALTED`. Not used for `StaleDataError`, which the caller maps to
    `_STALE_DATA` itself."""
    for cls, kind in _FAULT_ALERT_KINDS:
        if isinstance(fault, cls):
            return kind
    return _HALTED


#: The `Order` fields a replay must match exactly.
_REPLAY_FIELDS = ("client_order_id", "symbol", "side", "notional", "quantity")
_OK = "ok"
_SKIPPED_KILL_SWITCH = "skipped_kill_switch"
_SELL = "sell"
_BUY = "buy"
_FORCED_EXIT = "forced_exit"
_SKIP_ASSET_UNKNOWN = "skip_asset_unknown"
_EXIT = "exit"
_PENDING = "pending"
_ACCEPTED = "accepted"
_SKIPPED = "skipped"
_WRITTEN_OFF = "written_off"
_UNFUNDED = "unfunded"
_MISSED = "missed"
_LIMIT_BREACH = "limit_breach"
_SKIP_CAP = "skip_cap"
_SKIP_RESTRICTED = "skip_restricted"
_COSTS_PREFIX = "costs."


class BookMismatchError(ValueError):
    """A wrapper built for one book was handed a run of another book's window
    (#1400): refused before any broker call, and on the halt path before any
    write, so the other book's switch, orders and alerts are never touched."""


class Verdict(StrEnum):
    """What the wrapper does with an exception from a broker call."""

    HALT = "halt"
    ALLOWED = "allowed"
    PROPAGATE = "propagate"


class TradingCalendar(Protocol):
    """The calendar the pre-check needs (`tradepartner.calendar` satisfies it)."""

    def next_session(self, day: date) -> date: ...

    def session_open(self, day: date) -> datetime: ...

    def session_close(self, day: date) -> datetime: ...


def classify(method: str, exc: BaseException) -> Verdict:
    """The verdict for `exc` raised by `Broker.<method>` (module docstring).
    Raises `ValueError` for a name that is not a `Broker` method."""
    if method not in ALLOWLISTS:
        raise ValueError(f"not a Broker method: {method!r}")
    if not isinstance(exc, Exception):
        return Verdict.PROPAGATE
    if isinstance(exc, SystemFaultError):
        return Verdict.HALT
    if isinstance(exc, ALLOWLISTS[method]):
        return Verdict.ALLOWED
    return Verdict.HALT


def _checked(reading: object) -> datetime:
    """A clock reading as tz-aware UTC, or `ClockError` (ADR 0007 point 4)."""
    try:
        if not isinstance(reading, datetime):
            raise TypeError(f"clock returned {type(reading).__name__}, not datetime")
        return ensure_tz_aware_utc(reading, field_name="clock")
    except Exception as exc:
        raise ClockError(f"clock reading rejected: {exc}") from exc


class _HaltClock:
    """The halt path's stamps: the wrapper's checked clock until a `ClockError`
    is met, then `utc_now()` for good, with `fault` set (module docstring)."""

    def __init__(self, wrapper: RiskGatedBroker, fault: bool) -> None:
        self._wrapper = wrapper
        self.fault = fault

    def __call__(self) -> datetime:
        if not self.fault:
            try:
                return self._wrapper.read_clock()
            except ClockError:
                self.fault = True
        return utc_now()

    def trip(self) -> None:
        self.fault = True


@dataclass(frozen=True)
class BatchOutcome:
    """What `execute` did (module docstring). `status` is `ok` or
    `skipped_kill_switch`, the run's result to journal; `submitted` the client
    order ids submitted, sells first; `skips` the phase-time skips journaled;
    `deferred` the buys the sizing deferred; `written_off` the buys written off
    at the phase's end. `cash` is the buys phase's cash (`account().cash` less
    the reserve, at least 0, less the sleeve on a book in `paper.execution`,
    T370) and `cash_left` that cash less the modelled cost
    of every buy submitted, after `risk.check_phase`'s skips (#518), for the
    run's `unspent_cash` test; both None when no buys phase read the cash."""

    status: str
    submitted: tuple[str, ...] = ()
    skips: tuple[Skip, ...] = ()
    deferred: tuple[int, ...] = ()
    written_off: tuple[int, ...] = ()
    cash: float | None = None
    cash_left: float | None = None


#: Item 6's fallback on a V1 session until phase (i') is built (T371): the
#: session keeps its arm and runs req 3's two phases, as V0 does.
OPEN_TRANCHE_NOT_BUILT = "open_tranche_not_built"
PAPER_EXECUTION = "paper_execution"
_NA = "na"


@dataclass
class _Variant:
    """Item 6's record of one batch of a book in `paper.execution` (paper spec
    amendment 2026-11-01, T370): the arm from `buy_timing.arm_for`, the configured
    timing and c, the sleeve c x E the buys phase kept (or c x the batch-start
    ledger equity when no buys phase read the cash), `idle_cash` B from one
    `account()` read after the sells' last submit when a buys phase follows and the
    switch reads clear (with no sells phase, the buys phase's own read; `na` on a
    batch with no buys phase or a killed one), and `min_cash`, the lowest raw
    `account().cash` read in the batch. Phase (i') is T371's, so its counts are 0 here."""

    arm: str
    timing: str
    fraction: float
    fallback: str
    sleeve_cash: float | None = None
    idle_cash: float | None = None
    min_cash: float | None = None
    open_buys: int = 0
    open_notional: float = 0.0
    open_unsent: int = 0
    opg_after_cutoff: int = 0

    def saw(self, cash: float) -> None:
        """Count one raw `account().cash` reading toward `min_cash`."""
        self.min_cash = cash if self.min_cash is None else min(self.min_cash, cash)

    def line(self) -> str:
        """The run-notes line; every number is `repr` of its float, so it parses
        back exactly (`paper_execution_fields`), and an unread value is `na`."""

        def number(value: float | None) -> str:
            return _NA if value is None else repr(float(value))

        return (
            f"{PAPER_EXECUTION} arm={self.arm} timing={self.timing} "
            f"sleeve_fraction={number(self.fraction)} sleeve_cash={number(self.sleeve_cash)} "
            f"idle_cash={number(self.idle_cash)} min_cash={number(self.min_cash)} "
            f"open_buys={self.open_buys} open_notional={number(self.open_notional)} "
            f"open_unsent={self.open_unsent} fallback={self.fallback} "
            f"opg_after_cutoff={self.opg_after_cutoff}"
        )


def paper_execution_fields(line: str) -> dict[str, str | int | float | None]:
    """Parse item 6's line back: `arm`, `timing` and `fallback` as text; the counts
    as `int`; the cash fields and `sleeve_fraction` as `float`, `na` as None. A line
    that is not item 6's raises `ValueError`."""
    head, _, rest = line.partition(" ")
    if head != PAPER_EXECUTION:
        raise ValueError(f"not a {PAPER_EXECUTION} line: {line!r}")
    texts = {"arm", "timing", "fallback"}
    counts = {"open_buys", "open_unsent", "opg_after_cutoff"}
    numbers = {"sleeve_fraction", "sleeve_cash", "idle_cash", "min_cash", "open_notional"}
    fields: dict[str, str | int | float | None] = {}
    for part in rest.split(" "):
        key, sep, value = part.partition("=")
        if not sep or key in fields or key not in texts | counts | numbers:
            raise ValueError(f"bad field {part!r} in {line!r}")
        if key in texts:
            fields[key] = value
        elif key in counts:
            fields[key] = int(value)
        else:
            fields[key] = None if value == _NA else float(value)
    if set(fields) != texts | counts | numbers:
        raise ValueError(f"missing fields in {line!r}")
    return fields


def _ledger_equity(book: _Book) -> float:
    """Req 3 (c)'s equity: the book's ledger equity at its reference prices."""
    ledger = book.ledger
    marks = {sid: book.price_of(sid) for sid in (*ledger.positions, *ledger.short_holdings)}
    return ledger.equity(marks)


def _own_book_rows(
    conn: duckdb.DuckDBPyConnection, book_id: str
) -> tuple[list[OrderRow], list[OrderEventRow], list[OrderedFill]]:
    """Every order, event and live fill of book `book_id`, across all its windows
    and sessions (a buy left open by an earlier window still counts), and none of
    another book (its own account, #2475): what the open-buy reserve reads."""
    orders = [o for o in orders_for(conn, window_id=None) if o.book_id == book_id]
    ids = {o.client_order_id for o in orders}
    events = [e for e in order_events_for(conn, window_id=None) if e.client_order_id in ids]
    return orders, events, fills_for(conn, client_order_ids=ids)


@dataclass(frozen=True)
class _Book:
    """One phase's read of the journal and the store, every store fact as of
    close(S-1): the window and its frozen costs, the splits, the ledger stated
    for S, the reference prices (and, for a name only an open order brings in
    that has none, the reason, raised when read: #569), each decision's state and each sold name's
    residue, the broker symbols, unmappable names (#1729) and ended listings
    of the batch's names, every own
    order, event and live fill of any window, its open breaks, and the last
    `ok` daily price ingest's `finished_at` (`last_ok_price_ingest`)."""

    window: PaperWindowRow
    costs: BuyCosts
    actions: pl.DataFrame
    ledger: Ledger
    prices: Mapping[str, float]
    bar_sessions: Mapping[str, date]
    unpriced: Mapping[str, str]
    states: Mapping[int, DecisionState]
    residues: Mapping[str, float]
    symbols: Mapping[str, str | None]
    unmappable: frozenset[str]
    ended: frozenset[str]
    orders: Sequence[OrderRow]
    events: Sequence[OrderEventRow]
    fills: Sequence[OrderedFill]
    last_ok_ingest: datetime | None
    #: The batch's names the one symbol map leaves ambiguous after a ticker
    #: change, each with its note (#2185): never read or sent, handled per name.
    ambiguous: Mapping[str, str] = field(default_factory=dict)
    open_breaks: Sequence[ReconcileBreakRow] = ()

    def price_of(self, security_id: str) -> float:
        """The reference price on S, or `ValueError` for a name not read or
        read without one (`unpriced`, #569)."""
        return _price_lookup(self.prices, self.unpriced)(security_id)


@dataclass(frozen=True)
class _RestrictedSkip(Skip):
    """A phase-time `skip_restricted` (paper spec amendment 2026-10-26, #2266, item
    7): a name with an open material break takes no added exposure. It is no broker
    refusal, so it never counts toward `risk.max_skips_per_run` and its share."""

    @property
    def counts_toward_cap(self) -> bool:
        return False


@dataclass(frozen=True)
class _Gated:
    """A phase past its risk check: the rows and requests to submit, in order,
    the skips journaled, the cap-counted skips so far and the orders left."""

    to_submit: tuple[tuple[OrderRow, OrderRequest], ...]
    skips: tuple[Skip, ...]
    counted: int
    left: tuple[phases.PhaseOrder, ...]


def _log_held(run: PaperRunRow, held: Sequence[phases.HeldSell]) -> None:
    """One structured warning per sell the sells phase held (#719 item 2): a
    hold writes no order and no journal row, so this line is what explains a
    rebalance left `pending` before it lapses `missed`. Ids and quantities
    only, never a secret."""
    for sell in held:
        _logger.warning(
            "sell held: run_id=%s session=%s decision_id=%s security_id=%s "
            "uncapped_quantity=%r capped_quantity=%r capped_skip=%s",
            run.run_id,
            run.session.isoformat() if run.session is not None else None,
            sell.decision_id,
            sell.security_id,
            sell.uncapped_quantity,
            sell.capped_quantity,
            sell.capped_skip,
        )


class RiskGatedBroker:
    """The only caller of `Broker.submit` and `Broker.cancel` (module docstring).

    `journal` opens a write chunk (`lambda: store.db.open_for_write(settings)`),
    `frozen` is the window's frozen `risk.*` section (the only limits it reads),
    the costs are the window's frozen `costs.*` keys (`_frozen_costs`, read with
    each phase's book, #534), and every `paper.*` and `alpaca.*` key comes from
    `settings`,
    `alerter` writes the halt's alert, `calendar` gives session opens and
    closes, and `sleep` waits between polls (tests advance a fake clock).
    `book_id`, when given, is the book whose runs it executes (ADR 0017 B.2): a
    phase whose run's window is another book's is refused before any broker
    call. The halt's alert is journaled under the run's window's book (the window
    row's, never the live `paper.book_id`, ADR 0015 seam 1), which is `book_id`
    when given."""

    def __init__(
        self,
        broker: Broker,
        clock: Callable[[], datetime],
        frozen: RiskConfig,
        settings: Settings,
        journal: Connect,
        calendar: TradingCalendar,
        alerter: Alerter,
        *,
        sleep: Callable[[float], None] = time.sleep,
        book_id: str | None = None,
    ) -> None:
        if book_id is not None:
            check_book_id(book_id)
        self._book_id = book_id
        self._window_books: dict[int, str] = {}
        self._broker = broker
        self._clock = clock
        self._frozen = frozen
        self._settings = settings
        self._journal = journal
        self._calendar = calendar
        self._alerter = alerter
        #: Ticker-change lines (#2185) the run's `skipped` alert still owes.
        self._unsent: list[str] = []
        self._sleep = sleep
        self._last: datetime | None = None
        #: The batch's orders `_collect` and `_await_sells` never poll: the
        #: unresolved order and the orders never sent (reset by `_trade`).
        self._set_aside: set[str] = set()
        #: Set once the batch has an unresolved order or has found the submit
        #: window closed: every later submit, in either phase, re-runs the clock
        #: pre-check and the window test first (reset by `_trade`).
        self._recheck: bool = False
        self._killed: bool = False
        self._phase_incomplete: bool = False
        #: Item 6's record of the batch in progress (reset by `execute`); None for a
        #: book outside `paper.execution`.
        self._variant: _Variant | None = None

    def __repr__(self) -> str:
        return f"RiskGatedBroker(broker={type(self._broker).__name__})"

    # --- the clock -----------------------------------------------------------------

    def read_clock(self) -> datetime:
        """One reading of the shared clock, checked: well-formed and never earlier
        than the previous reading, else `ClockError`."""
        try:
            raw = self._clock()
        except Exception as exc:
            raise ClockError(f"clock raised {type(exc).__name__}") from exc
        reading = _checked(raw)
        if self._last is not None and reading < self._last:
            raise ClockError(
                f"clock went back from {self._last.isoformat()} to {reading.isoformat()}"
            )
        self._last = reading
        return reading

    def _phase_time(
        self,
        notes: list[str],
        phase: str,
        stamp: datetime | None = None,
        *,
        count: int | None = None,
    ) -> None:
        """Add a UTC phase reading (or, with `count`, a count) to the run's existing
        result notes (#2620)."""
        if count is not None:
            notes.append(f"paper_phase {phase}={count}")
            return
        at = self.read_clock() if stamp is None else stamp
        notes.append(f"paper_phase {phase}={at.isoformat()}")

    def clock_precheck(self, session: date, last_ok_ingest: datetime | None) -> datetime:
        """The pre-check before a phase's first submit (module docstring); return
        the reading or raise `ClockError`. `last_ok_ingest` is the latest `ok`
        daily price ingest's `finished_at` (`last_ok_price_ingest`; None when
        there is none)."""
        if getattr(self._broker, "clock", None) is not self._clock:
            raise ClockError("the wrapper and the adapter do not hold one clock object")
        if last_ok_ingest is not None:
            last_ok_ingest = ensure_tz_aware_utc(last_ok_ingest, field_name="last_ok_ingest")
        reading = self.read_clock()
        if last_ok_ingest is not None and reading < last_ok_ingest:
            raise ClockError(
                f"clock {reading.isoformat()} is earlier than the last ok ingestion "
                f"run's finish {last_ok_ingest.isoformat()}"
            )
        latest = session
        for _ in range(self._frozen.clock_max_sessions_late):
            latest = self._calendar.next_session(latest)
        bound = self._calendar.session_close(latest)
        if reading > bound:
            raise ClockError(
                f"clock {reading.isoformat()} is later than {bound.isoformat()}, "
                f"{self._frozen.clock_max_sessions_late} session(s) past close({session})"
            )
        return reading

    # --- the replay ----------------------------------------------------------------

    def replay(self, request: OrderRequest, duplicate: DuplicateClientOrderIdError) -> Order:
        """Adopt the broker's order for `request` as a replay, or raise
        `SystemFaultError` (module docstring)."""
        coid = request.client_order_id
        try:
            order = self._broker.get_order(coid)
        except ClockError:
            raise  # keep the type: the halt path stamps by utc_now() after it
        except Exception as exc:
            raise SystemFaultError(
                f"duplicate client_order_id {coid}: get_order failed ({type(exc).__name__})"
            ) from exc
        differing = [
            name for name in _REPLAY_FIELDS if getattr(order, name) != getattr(request, name)
        ]
        if differing:
            raise SystemFaultError(
                f"duplicate client_order_id {coid} differs from the broker's order in "
                f"{', '.join(differing)}"
            ) from duplicate
        stamp = self.read_clock()
        with self._journal() as conn:
            append(
                conn,
                OrderEventRow(
                    client_order_id=coid,
                    event_at=order.submitted_at,
                    status=_REPLAY,
                    broker_order_id=order.broker_order_id,
                    raw_json=json.dumps(asdict(order), default=str, sort_keys=True),
                    known_at=stamp,
                    ingested_at=stamp,
                ),
            )
        _refuse_shape(order, Broker.get_order.__name__)
        return order

    # --- the two-phase driver -------------------------------------------------------

    def execute(
        self,
        run: PaperRunRow,
        decisions: Sequence[DecisionRow],
        forced_exits: Sequence[DecisionRow],
        *,
        notes: list[str] | None = None,
    ) -> BatchOutcome:
        """Trade one batch in two phases on the run's session (module docstring).

        `decisions` are the pending rebalance's journaled decisions, both sides
        (empty for a forced-exits-only batch), `forced_exits` the journaled
        forced exits handed to this batch; each decision once. Every exception
        is a fault for the caller's halt path. A batch that skipped a name for one
        of the three per-name reasons writes one `skipped` alert naming each name
        and its reason (T202).

        On a book in `paper.execution` the batch appends item 6's `paper_execution`
        line to `notes` however it ends, a fault included (paper spec amendment
        2026-11-01, T370); on any other book it writes none."""
        notes = notes if notes is not None else []
        self._variant = None
        try:
            outcome = self._trade(run, decisions, forced_exits, notes)
        finally:
            if self._variant is not None:
                notes.append(self._variant.line())
            self._variant = None
        self._alert_skips(run, outcome.skips)
        return outcome

    def note_unsent(self, line: str) -> None:
        """Owe the run's `skipped` alert `line`: a held name a ticker change
        leaves ambiguous whose exit is not sent (#2185)."""
        self._unsent.append(line)

    def alert_unsent(self, run: PaperRunRow) -> None:
        """Write the run's `skipped` alert for the owed ticker-change lines, if
        no batch has (the run's last step calls it)."""
        self._alert_skips(run, ())

    def _alert_skips(self, run: PaperRunRow, skips: Sequence[Skip]) -> None:
        """One `skipped` alert for the run naming every per-name skip (the three
        allowlist reasons) by security id and reason, and every owed
        ticker-change line (#2185). The alerter dedupes on (kind, run), so a
        second call in one run is a no-op."""
        named = [s for s in skips if s.reason in _ALERTED_SKIPS]
        unsent = list(dict.fromkeys(self._unsent))
        if (not named and not unsent) or run.run_id is None:
            return
        self._unsent = []
        listed = "; ".join(f"{s.security_id} {s.reason}" for s in named)
        parts = [f"{len(named)} skipped: {listed}"] if named else []
        message = self._scrub("; ".join([*parts, *unsent]))
        # No guard, as the run's other alerts (`run._alert`): an error takes the fault path.
        self._alerter.write(
            "skipped",
            run.run_id,
            self._session(run, self.read_clock),
            message,
            book_id=self._run_book(run),
        )

    def _trade(
        self,
        run: PaperRunRow,
        decisions: Sequence[DecisionRow],
        forced_exits: Sequence[DecisionRow],
        notes: list[str],
    ) -> BatchOutcome:
        """`execute`'s two phases."""
        if run.run_id is None or run.session is None:
            raise ValueError("execute needs a journaled run with its session")
        rows = [*decisions, *forced_exits]
        self._set_aside = set()
        self._recheck = False
        self._killed = False
        self._phase_incomplete = False
        # The batch holds these rebalances: a halt in either phase marks them
        # `missed` (ADR 0010 point 2), whichever decisions that phase held.
        rebalance = sorted({d.rebalance_session for d in decisions if d.rebalance_session})
        book = self._read_book(run, rows)
        self._variant = self._variant_for(run, book)
        self._check_break_cap(run, book)
        if any(d.side == _BUY for d in decisions) and not self._engaged(run, book.window):
            # The buys phase's reserve prices every open quantity buy: a name
            # of one with no price halts here, before any sell is submitted,
            # not after the sells have gone out (#569). Only once the switch
            # reads clear (#692, owner Q1 = B): an engaged switch goes on to
            # the phases' own reads and ends `skipped_kill_switch`.
            open_buy_reserve(
                book.orders,
                book.events,
                book.fills,
                book.actions,
                book.price_of,
                self._frozen,
                session=run.session,
            )
        sold = phases.PhaseOrders((), ())
        submitted: list[str] = []
        skips: tuple[Skip, ...] = ()
        counted = 0
        has_sells = bool(attempt_scope(rows, book.states, phase=_SELL).attempts)
        # Item 6: with no sells phase, B is (ii)'s own read, after its switch check.
        idle_at_buys = self._variant is not None and not has_sells
        if has_sells:
            if self._engaged(run, book.window):
                return BatchOutcome(_SKIPPED_KILL_SWITCH)
            assets = self._phase_assets(run, book, rows, _SELL)
            _refuse_unknown_held(assets, book)
            kept, unsent = _drop_ambiguous(book, rows, _SELL, notes, self._unsent)
            # Read once so the trim `sell_orders` caps and the `check_phase`
            # that verifies it see the same open sells (#605): both are the
            # same session's read of this same `book`.
            open_sells = _open_sells(book, {d.security_id for d in rows}, run.session)
            sold = phases.sell_orders(
                [d for d in decisions if d.security_id in kept],
                book.states,
                book.ledger,
                book.residues,
                [d for d in forced_exits if d.security_id in kept],
                book.actions,
                book.price_of,
                assets,
                self._frozen,
                session=run.session,
                quantity_decimals=self._decimals(),
                open_sells=open_sells,
            )
            _log_held(run, sold.held)
            sold = replace(sold, skips=(*sold.skips, *unsent))
            # Before the gate journals a sell: a breach leaves no order row (#2973).
            self._check_run_total(run, rebalance, len(sold.orders), rows, book)
            nobody = Account(book.window.account_id, 0.0, 0.0, 0.0, self.read_clock())
            gated = self._gate(
                run,
                book,
                sold,
                assets,
                nobody,
                rebalance,
                _SELL if decisions else _EXIT,
                0,
                0,
                rows=rows,
                open_sells=open_sells,
                plan_decisions=len(decisions),
            )
            # The skips and the held sells ride along: `buy_orders` never buys
            # a name this phase skipped (#518 item 3) or held (#719 item 4).
            sold = phases.PhaseOrders(gated.left, gated.skips, session=run.session, held=sold.held)
            skips, counted = gated.skips, gated.counted
            submitted, refused = self._submit_all(
                run,
                gated.to_submit,
                gated.counted,
                len(decisions),
                frozenset(book.ledger.positions),
                book.last_ok_ingest,
                window=book.window,
            )
            skips, counted = (*skips, *refused), counted + len(refused)
            if self._killed:
                return BatchOutcome(_SKIPPED_KILL_SWITCH, tuple(submitted), skips)
            if (
                self._variant is not None
                and any(d.side == _BUY for d in decisions)
                and not self._engaged(run, book.window)
            ):
                # Item 6: B after the sells' last submit, only when a buys phase
                # follows and the switch reads clear, so a read that only feeds the
                # record never changes how a sells-only or killed batch ends.
                self._note_idle(run, rows)
            # After the kill-switch return, so a clock read can't change the halt path.
            if submitted:
                self._phase_time(notes, "sells_submitted")
            if any(d.side == _BUY for d in decisions) and gated.to_submit:
                self._await_sells(run, [row for row, _ in gated.to_submit], book, notes)
        if not any(d.side == _BUY for d in decisions):
            return BatchOutcome(_OK, tuple(submitted), skips)
        bought = self._buys(
            run,
            rows,
            rebalance,
            sold,
            len(submitted),
            counted,
            len(decisions),
            notes,
            idle_at_buys=idle_at_buys,
        )
        return BatchOutcome(
            bought.status,
            (*submitted, *bought.submitted),
            (*skips, *bought.skips),
            bought.deferred,
            bought.written_off,
            bought.cash,
            bought.cash_left,
        )

    def _check_run_total(
        self,
        run: PaperRunRow,
        rebalance: Sequence[date],
        sells: int,
        rows: Sequence[DecisionRow],
        book: _Book,
    ) -> None:
        """Refuse the run before its first sell when the built sell orders plus
        the buys planned would pass `risk.max_orders_per_run` (#2973). The buys
        are sized after the sells fill, so their count here is the plan's buy
        attempts, an upper bound; the buys phase's own check stays the backstop.
        Nothing is submitted: the same refusal path as the phase check."""
        buys = len(attempt_scope(rows, book.states, phase=_BUY).attempts)
        total, cap = sells + buys, self._frozen.max_orders_per_run
        if total > cap:
            self._refuse(
                run,
                Violations(
                    (
                        Violation(
                            _LIMIT_BREACH,
                            "max_orders_per_run",
                            f"{total} orders (sells {sells}, planned buys {buys}) "
                            f"against the cap of {cap}, before any sell was submitted",
                        ),
                    )
                ),
                rebalance,
            )

    def _buys(
        self,
        run: PaperRunRow,
        rows: Sequence[DecisionRow],
        rebalance: Sequence[date],
        sold: phases.PhaseOrders,
        prior_orders: int,
        prior_skips: int,
        plan_decisions: int,
        notes: list[str],
        *,
        idle_at_buys: bool = False,
    ) -> BatchOutcome:
        """The buys phase, read after the sells' collection (module docstring).
        `idle_at_buys`: the batch had no sells phase, so this phase's cash read is
        item 6's `idle_cash` too."""
        assert run.session is not None
        book = self._read_book(run, rows)
        scope = attempt_scope(rows, book.states, phase=_BUY)
        if not scope.attempts:
            return BatchOutcome(_OK, written_off=self._write_offs(run, rows, book, scope.last))
        if self._engaged(run, book.window):
            written = self._write_offs(run, rows, book, scope.last)
            return BatchOutcome(_SKIPPED_KILL_SWITCH, written_off=written)
        assets = self._phase_assets(run, book, rows, _BUY)
        account = self._broker.account()
        cash = self._buys_cash(account, book, run.session)
        if self._variant is not None:
            # Item 3: (ii) never spends below the sleeve c x E, E at this read.
            self._variant.saw(account.cash)
            if idle_at_buys:
                self._variant.idle_cash = cash
            sleeve = self._variant.fraction * _ledger_equity(book)
            self._variant.sleeve_cash = sleeve
            if sleeve > 0:
                cash = float(max(Decimal(repr(cash)) - Decimal(repr(sleeve)), Decimal(0)))
        costs = book.costs
        kept, unsent = _drop_ambiguous(book, rows, _BUY, notes, self._unsent)
        built = phases.buy_orders(
            [r for r in rows if r.side != _BUY or r.security_id in kept],
            book.states,
            cash,
            sold,
            book.price_of,
            costs,
            assets,
            self._frozen,
            session=run.session,
            ended=book.ended,
        )
        self._phase_time(notes, "buys_sized")
        built = replace(built, skips=(*built.skips, *unsent))
        # A buy adding to a held name the broker lacks is a disagreement, not a skip.
        _refuse_unknown_held(assets, book, buys=True)
        # A name the broker does not know (the `assets` read's 404 answer) is
        # `skip_asset_unknown`, not `skip_untradable` (spec amendment 2026-10-18 item 2).
        unknown = {
            sid
            for sid, asset in assets.items()
            if asset is UNRESOLVED_ASSET and sid not in book.unmappable
        }
        if unknown:
            built = replace(
                built,
                skips=tuple(
                    Skip(s.decision_id, s.security_id, "skip_asset_unknown")
                    if s.security_id in unknown and s.reason == "skip_untradable"
                    else s
                    for s in built.skips
                ),
            )
        gated = self._gate(
            run,
            book,
            built,
            assets,
            Account(account.account_id, cash, cash, account.equity, account.as_of),
            rebalance,
            _BUY,
            prior_orders,
            prior_skips,
            rows=rows,
            in_flight=not scope.last,
            plan_decisions=plan_decisions,
        )
        first_buy: datetime | None = None
        last_buy: datetime | None = None

        def buy_submitted() -> None:
            nonlocal first_buy, last_buy
            stamp = self.read_clock()
            if first_buy is None:
                first_buy = stamp
                self._phase_time(notes, "first_buy_submitted", stamp)
            last_buy = stamp

        submitted, refused = self._submit_all(
            run,
            gated.to_submit,
            gated.counted,
            plan_decisions,
            frozenset(book.ledger.positions),
            book.last_ok_ingest,
            window=book.window,
            on_submit=buy_submitted,
        )
        if last_buy is not None:
            self._phase_time(notes, "last_buy_submitted", last_buy)
        refused_ids = {s.decision_id for s in refused}
        collected_written_off = self._collect(
            run,
            [row for row, _ in gated.to_submit if row.decision_id not in refused_ids],
            write_offs=WriteOffContext(
                window_id=run.window_id,
                actions_as_of=book.actions,
                price_of=book.price_of,
                session=run.session,
            ),
            price_band=self._price_band(run, book),
            notes=notes,
        )
        after = self._read_book(run, rows)
        written = tuple(
            sorted(
                {
                    *collected_written_off,
                    # A mid-phase break leaves deferred buys open for the next run.
                    *self._write_offs(
                        run,
                        rows,
                        after,
                        scope.last,
                        completed=not self._phase_incomplete,
                        deferred=built.deferred,
                    ),
                }
            )
        )
        # Only orders actually sent count as spent: a refusal, or an order closed
        # `not_received` unsent (a mid-phase kill or a closed window), spent nothing.
        sent = set(submitted)
        sent_decisions = {
            row.decision_id for row, request in gated.to_submit if request.client_order_id in sent
        }
        spent = sum(
            (
                _buy_cash(o.notional, o.quantity, o.price, o.whole_share, self._frozen, costs)
                for o in gated.left
                if o.decision_id in sent_decisions
            ),
            Decimal(0),
        )
        left = float(max(Decimal(repr(cash)) - spent, Decimal(0)))
        return BatchOutcome(
            _SKIPPED_KILL_SWITCH if self._killed else _OK,
            tuple(submitted),
            (*gated.skips, *refused),
            built.deferred,
            written,
            cash,
            left,
        )

    def _variant_for(self, run: PaperRunRow, book: _Book) -> _Variant | None:
        """Item 6's record for a book in `paper.execution`, else None. The arm is
        `arm_for` over the calendar's session list; a V1 session runs req 3's two
        phases until T371 and says so in `fallback`. The batch-start sleeve is c x
        the ledger equity, kept unread (`na`) when a mark is missing: it is the
        record only, and the buys phase sizes from its own read."""
        book_id = book.window.book_id
        if book_id not in self._settings.paper.execution:
            return None
        assert run.session is not None
        execution = execution_for(self._settings, book_id)
        arm = arm_for(execution, run.session, all_sessions())
        variant = _Variant(
            arm=arm,
            timing=execution.buy_timing,
            fraction=execution.cash_sleeve_fraction,
            fallback=OPEN_TRANCHE_NOT_BUILT if arm == "V1" else "none",
        )
        try:
            variant.sleeve_cash = variant.fraction * _ledger_equity(book)
        except (KeyError, ValueError):
            variant.sleeve_cash = None
        return variant

    def _note_idle(self, run: PaperRunRow, rows: Sequence[DecisionRow]) -> None:
        """Item 6's `idle_cash` after the sells' last submit: B (`_buys_cash`, no
        sleeve) from one `account()` read on a fresh book read, counted toward
        `min_cash`."""
        assert self._variant is not None and run.session is not None
        account = self._broker.account()
        self._variant.saw(account.cash)
        self._variant.idle_cash = self._buys_cash(account, self._read_book(run, rows), run.session)

    def _buys_cash(self, account: Account, book: _Book, session: date) -> float:
        """Cash available to buys: broker cash less the open-buy reserve,
        unresolved sell proceeds and positive open name cash breaks, floored at
        zero. Invalid reserve or break data halts the phase."""
        reserve = open_buy_reserve(
            book.orders,
            book.events,
            book.fills,
            book.actions,
            book.price_of,
            self._frozen,
            session=session,
        )
        proceeds = self._unresolved_proceeds(book)
        broken_cash = Decimal(0)
        for row in book.open_breaks:
            parts = json.loads(row.parts_json)
            if not isinstance(parts, list):
                raise ValueError(f"break {row.break_id} has invalid parts")
            for part in parts:
                if not isinstance(part, dict):
                    raise ValueError(f"break {row.break_id} has invalid part")
                if part.get("kind") == "name_cash":
                    cash_amount = part.get("cash_amount")
                    if not isinstance(cash_amount, (int, float)) or isinstance(cash_amount, bool):
                        raise ValueError(f"break {row.break_id} has invalid cash")
                    amount = Decimal(str(cash_amount))
                    if not amount.is_finite():
                        raise ValueError(f"break {row.break_id} has non-finite cash")
                    broken_cash += max(amount, Decimal(0))
        return float(
            max(Decimal(repr(float(account.cash))) - reserve - proceeds - broken_cash, Decimal(0))
        )

    def _unresolved_proceeds(self, book: _Book) -> Decimal:
        """The most the own `pending_unresolved` sells may have credited: quantity
        x reference price x (1 + `risk.whole_share_price_buffer`), or the
        notional (`reconcile._pending_bounds`' bound). The broker's cash may
        already hold them while the journal has no fill, so the buys never size
        from them (T202b, item 4 (a))."""
        statuses: dict[str, set[str]] = {}
        for event in book.events:
            statuses.setdefault(event.client_order_id, set()).add(event.status)
        buffer = Decimal(repr(float(self._frozen.whole_share_price_buffer)))
        total = Decimal(0)
        for order in book.orders:
            seen = statuses.get(order.client_order_id, set())
            if (
                order.side != _SELL
                or _PENDING_UNRESOLVED not in seen
                or seen & set(ACKNOWLEDGED_ORDER_STATUSES)
            ):
                continue
            if order.quantity is not None:
                price = Decimal(repr(float(book.price_of(order.security_id))))
                total += Decimal(repr(float(order.quantity))) * price * (1 + buffer)
            elif order.notional is not None:
                total += Decimal(repr(float(order.notional)))
        return total

    def _gate(
        self,
        run: PaperRunRow,
        book: _Book,
        built: phases.PhaseOrders,
        assets: Mapping[str, Asset],
        account: Account,
        rebalance: Sequence[date],
        phase: str,
        prior_orders: int,
        prior_skips: int,
        *,
        rows: Sequence[DecisionRow],
        in_flight: bool = True,
        open_sells: Sequence[OpenSell] | None = None,
        plan_decisions: int = 0,
    ) -> _Gated:
        """Validate every request, check the batch and journal it (steps 5 to 7
        of the module docstring); raise the batch's violation after its
        `missed` row. `open_sells` is the name's non-terminal own sells read
        from `book`; the sells-phase caller passes the same value it gave
        `phases.sell_orders` (#605), so the trim it just capped is checked
        against the cap it was capped by. Left unset, it is read fresh from
        `book` here for the phase's own names (the buys phase, which never caps a
        sell). `rows` are the batch's decisions: with the session's `orders`
        rows from `book` they are `check_phase`'s `rows_on_session`, so a row
        whose `position_side` is not long halts the batch here, before the
        phase's first submit (`refused_position_side`, ADR 0015 seam 2)."""
        assert run.session is not None and run.run_id is not None
        session = run.session
        built = self._restrict(run, book, built, session)
        self._requests(built, book, session)
        candidates = [
            o.to_risk(str(book.symbols[o.security_id]), listing_ended=o.security_id in book.ended)
            for o in built.orders
        ]
        counted = prior_skips + sum(s.counts_toward_cap for s in built.skips)
        if open_sells is None:
            open_sells = _open_sells(book, {o.security_id for o in built.orders}, session)
        verdict = check_phase(
            candidates,
            book.ledger,
            account,
            assets,
            self._frozen,
            self._decimals(),
            price_of=book.price_of,
            costs=book.costs,
            open_sells=open_sells,
            prior_orders=prior_orders,
            prior_skips=counted,
            plan_decisions=plan_decisions,
            rows_on_session=[*rows, *(o for o in book.orders if o.session == session)],
        )
        if isinstance(verdict, Violations):
            self._refuse(run, verdict, rebalance)
        # The verdict's orders, in its order, each with its basis: `check_phase`
        # may set `whole_share` on a buy or trim whose name is not `fractionable`
        # (#534); sizes are the built ones, which the check never changes.
        built_by_id = {o.decision_id: o for o in built.orders}
        final = phases.PhaseOrders(
            tuple(
                replace(built_by_id[o.decision_id], whole_share=o.whole_share)
                for o in verdict.orders
            ),
            (),
            session=built.session,
        )
        requests = self._requests(final, book, session)
        skips = (*built.skips, *verdict.skips)
        stamp = self.read_clock()
        pairs = []
        with self._journal() as conn:
            for skip in skips:
                append(
                    conn,
                    DecisionEventRow(
                        decision_id=skip.decision_id,
                        run_id=run.run_id,
                        status=_SKIPPED,
                        reason=skip.reason,
                        known_at=stamp,
                        ingested_at=stamp,
                    ),
                )
            for order, request in zip(final.orders, requests, strict=True):
                row = OrderRow(
                    client_order_id=request.client_order_id,
                    decision_id=order.decision_id,
                    run_id=run.run_id,
                    session=session,
                    attempt=int(request.client_order_id.rsplit("-", 1)[1]),
                    phase=phase,
                    security_id=order.security_id,
                    symbol=request.symbol,
                    side=order.side,
                    notional=request.notional,
                    quantity=request.quantity,
                    book_id=book.window.book_id,
                    # Long, always: written explicitly, never left to the
                    # default (ADR 0015 seam 2; `check_phase` refused any
                    # other side above).
                    position_side=LONG,
                    # The market day order, always, written explicitly from
                    # the one defaults mapping (ADR 0015 seam 3): `OrderRequest`
                    # has no other shape, and `check_phase` refused any session
                    # row of another above.
                    order_type=ORDER_SHAPE_DEFAULTS["order_type"],
                    time_in_force=ORDER_SHAPE_DEFAULTS["time_in_force"],
                    limit_price=None,
                    stop_price=None,
                    asset_class=ORDER_SHAPE_DEFAULTS["asset_class"],
                    order_class=ORDER_SHAPE_DEFAULTS["order_class"],
                    multiplier=ORDER_SHAPE_DEFAULTS["multiplier"],
                    parent_order_id=None,
                    sells_in_flight_at_submit=True if order.side == _SELL else in_flight,
                    known_at=stamp,
                    ingested_at=stamp,
                )
                append(conn, row)
                append(
                    conn,
                    OrderEventRow(
                        client_order_id=row.client_order_id,
                        status=_PENDING,
                        known_at=stamp,
                        ingested_at=stamp,
                    ),
                )
                pairs.append((row, request))
        counted += sum(s.counts_toward_cap for s in verdict.skips)
        return _Gated(tuple(pairs), skips, counted, final.orders)

    def _open_breaks(self, run: PaperRunRow) -> list[ReconcileBreakRow]:
        """The latest event of each open break of the run's window."""
        with self._journal() as conn:
            return open_breaks(conn, run.window_id)

    def _check_break_cap(self, run: PaperRunRow, book: _Book) -> None:
        """Item 5's `break_cap`, a book-level halt: more open material breaks than
        `risk.max_open_breaks`, or their sizes above `risk.max_open_break_share` of the
        ledger equity, raises `ReconciliationError` before any order is built."""
        break_rules.require_under_cap(
            self._open_breaks(run),
            book.ledger,
            book.prices,
            risk=self._frozen,
            window_id=run.window_id,
        )

    def _restrict(
        self, run: PaperRunRow, book: _Book, built: phases.PhaseOrders, session: date
    ) -> phases.PhaseOrders:
        """Item 7's restriction on every order of a phase, whatever the plan said.

        A name with an open material break takes no order that opens or adds
        exposure (a buy of a long, a short open): it is a `skip_restricted`, uncounted
        by the skip cap. A reducing order (a long's sell, a short's cover, a forced
        exit, `paper stop`'s close) is cut to `reducing_limit(ledger, broker)` and
        rounded down to the order's basis, so it can never cross zero on either book;
        an order the limit leaves empty is a `skip_restricted` too. The broker's
        positions are read only when such an order exists."""
        restricted = break_rules.restricted_names(self._open_breaks(run))
        if not restricted & {o.security_id for o in built.orders}:
            return built
        held = (
            self._broker.positions()
            if any(o.security_id in restricted for o in built.orders)
            else {}
        )
        kept: list[phases.PhaseOrder] = []
        skips: list[Skip] = []
        decimals = self._decimals()
        # The name's own sells (a short's covers, below) still open at the broker are
        # shares already spoken for on both books: they come off both sides of the limit.
        done = {e.client_order_id for e in book.events if e.status in TERMINAL_ORDER_STATUSES}
        open_covers: dict[str, float] = {}
        for o in book.orders:
            if (
                o.client_order_id not in done
                and o.side == _BUY
                and o.position_side == SHORT
                and o.quantity is not None
            ):
                open_covers[o.security_id] = open_covers.get(o.security_id, 0.0) + o.quantity
        open_now = open_sold(
            _open_sells(book, {o.security_id for o in built.orders}, session), decimals
        )
        for order in built.orders:
            if order.security_id not in restricted:
                kept.append(order)
                continue
            short = order.position_side == SHORT
            reducing = (order.side == _BUY) if short else (order.side == _SELL)
            if not reducing:
                skips.append(
                    _RestrictedSkip(order.decision_id, order.security_id, _SKIP_RESTRICTED)
                )
                continue
            sid = order.security_id
            ledger_quantity = book.ledger.positions.get(sid, 0.0) - book.ledger.short_holdings.get(
                sid, 0.0
            )
            symbol = book.symbols[sid]
            position = held.get(canonical_symbol(symbol)) if symbol is not None else None
            broker_quantity = position.quantity if position is not None else 0.0
            # A long's sell is netted by its open sells; a short's cover by its open
            # covers (the whole quantity of each non-terminal one: fail closed). A
            # short-opening sell is never netted: it deepens the short. Signed, the
            # open sells come off a long and the open covers go onto a short.
            spoken = -open_covers.get(sid, 0.0) if short else float(open_now.get(sid, Decimal(0)))
            limit = break_rules.reducing_limit(ledger_quantity - spoken, broker_quantity - spoken)
            wanted = (
                order.quantity
                if order.quantity is not None
                else (order.notional or 0.0) / order.price
            )
            quantity = min(wanted, limit)
            step = Decimal(1).scaleb(-decimals)
            rounded = Decimal(repr(quantity)).quantize(
                Decimal(1) if order.whole_share else step, rounding=ROUND_DOWN
            )
            if rounded <= 0:
                skips.append(_RestrictedSkip(order.decision_id, sid, _SKIP_RESTRICTED))
            elif float(rounded) >= wanted and order.quantity is not None:
                kept.append(order)
            else:
                kept.append(replace(order, quantity=float(rounded), notional=None))
        if not skips and len(kept) == len(built.orders) and kept == list(built.orders):
            return built
        return replace(built, orders=tuple(kept), skips=(*built.skips, *skips))

    def _refuse(self, run: PaperRunRow, verdict: Violations, missed: Sequence[date]) -> NoReturn:
        """Raise the batch's violation: `LimitBreachError` when any rule is a
        `limit_breach`, else `SkipCapError`, after a `missed` row for each
        rebalance in `missed` (those whose decisions the batch held, in either
        phase; a forced-exits-only batch holds none)."""
        breaches = [v for v in verdict.violations if v.kind == _LIMIT_BREACH]
        reason = _LIMIT_BREACH if breaches else _SKIP_CAP
        message = "; ".join(f"{v.rule}: {v.detail}" for v in verdict.violations)
        if missed:
            assert run.run_id is not None
            stamp = self.read_clock()
            with self._journal() as conn:
                for rebalance_session in missed:
                    append(
                        conn,
                        RebalanceEventRow(
                            rebalance_session=rebalance_session,
                            run_id=run.run_id,
                            status=_MISSED,
                            reason=reason,
                            known_at=stamp,
                            ingested_at=stamp,
                        ),
                    )
        raise (LimitBreachError if breaches else SkipCapError)(message)

    def _run_book(self, run: PaperRunRow) -> str:
        """The book the run's alert is journaled under: `book_id` when given, else
        the run's window row's, else (the store unreadable on the halt path, where
        the alert write itself then most likely fails too) `main`."""
        if self._book_id is not None:
            return self._book_id
        book = self._window_book(run)
        return DEFAULT_BOOK_ID if book is None else book

    def _window_book(self, run: PaperRunRow) -> str | None:
        """The run's window row's book (cached from a phase's read, else
        queried), or None when the store does not answer or has no such row."""
        if run.window_id in self._window_books:
            return self._window_books[run.window_id]
        try:
            with self._journal() as conn:
                row = conn.execute(
                    "SELECT book_id FROM paper_windows WHERE window_id = ?", [run.window_id]
                ).fetchone()
        except Exception:
            return None
        if row is None:
            return None
        self._window_books[run.window_id] = str(row[0])
        return self._window_books[run.window_id]

    def _check_book(self, run: PaperRunRow, book_id: str) -> None:
        """Raise `BookMismatchError` when this wrapper has a book and the run's
        window is `book_id`, another one."""
        if self._book_id is not None and book_id != self._book_id:
            raise BookMismatchError(
                f"run {run.run_id}'s window {run.window_id} is book {book_id!r}, "
                f"not this wrapper's {self._book_id!r}"
            )

    def _read_book(self, run: PaperRunRow, rows: Sequence[DecisionRow]) -> _Book:
        """One read of the journal and the store for a phase (`_Book`)."""
        assert run.session is not None
        session = run.session
        cut = session_close(previous_session(session))
        with self._journal() as conn:
            # The run's own book's open window (ADR 0017 B.2): another book's
            # open window is never read and never refuses this one.
            window = switch.open_window_of(conn, run.window_id)
            if window is None:
                raise ValueError(f"run {run.run_id}'s window {run.window_id} is not the open one")
            self._window_books[run.window_id] = window.book_id
            self._check_book(run, window.book_id)
            costs = _frozen_costs(window)
            window_id = run.window_id
            actions = live_actions_as_of(conn, cut)
            ok = [
                r
                for r in reconciliations_for(conn, window_id)
                if (r.status == _OK or (r.status == "breaks" and r.broker_cash is not None))
                and r.at.astimezone(_NEW_YORK).date() <= session
            ]
            ledger = from_journal(
                fills_for(conn, window_id=window_id),
                orders_for(conn, window_id=window_id),
                adjustments_for(conn, window_id),
                actions,
                ok[-1] if ok else None,
                window.starting_cash,
                session,
                window_id=window_id,
                quantity_tolerance=self._frozen.reconcile_quantity_tolerance,
            )
            orders, events, fills = _own_book_rows(conn, window.book_id)
            journaled = decisions_for(conn, window_id)
            terminal = {e.client_order_id for e in events if e.status in TERMINAL_ORDER_STATUSES}
            # The batch's and the ledger's names are priced here: a missing
            # bar halts the phase. A non-terminal order's other name is priced
            # if it can be; a missing one halts only where a number reads it
            # (the reserve, the open-sell check), via `price_of` (#569 (b)).
            names = {d.security_id for d in rows} | set(ledger.positions)
            bar_sessions: dict[str, date] = {}
            prices = reference_prices(conn, session, names, actions, bar_sessions=bar_sessions)
            open_names = {o.security_id for o in orders if o.client_order_id not in terminal}
            optional, unpriced = _optional_prices(
                conn, session, open_names - names, actions, bar_sessions=bar_sessions
            )
            prices = {**prices, **optional}
            symbols, unmappable, ended, ambiguous = _listings(
                conn, session, sorted({d.security_id for d in rows}), self._settings, window_id
            )
            residue_rows = (
                adjustments_for(conn, window_id),
                positions_daily_for(conn, window_id),
                [r.run for r in runs_for(conn, window_id)],
            )
            last_ok_ingest = _last_ok_ingest(conn)
            active_breaks = open_breaks(conn, window_id)
        events_of = {d.decision.decision_id: d.events for d in journaled}
        price_of = _price_lookup(prices, unpriced)
        states: dict[int, DecisionState] = {}
        for row in rows:
            if row.decision_id is None or row.decision_id not in events_of:
                raise ValueError(
                    f"decision {row.decision_id} is not journaled in window {window_id}"
                )
            states[row.decision_id] = decision_state(
                row,
                events_of[row.decision_id],
                orders,
                events,
                fills,
                actions,
                price_of,
                self._frozen,
                session=session,
            )
        adjustments, marks, runs = residue_rows
        all_events = [e for d in journaled for e in d.events]
        residues = {
            sid: residue(
                sid,
                adjustments,
                [d.decision for d in journaled],
                all_events,
                marks,
                ledger,
                actions,
                window_id=window_id,
                runs=runs,
            )
            for sid in sorted({d.security_id for d in rows if d.side == _SELL})
        }
        return _Book(
            window,
            costs,
            actions,
            ledger,
            prices,
            bar_sessions,
            unpriced,
            states,
            residues,
            symbols,
            unmappable,
            ended,
            orders,
            events,
            fills,
            last_ok_ingest,
            ambiguous,
            active_breaks,
        )

    def _engaged(self, run: PaperRunRow, window: PaperWindowRow) -> bool:
        """Engage any unconsumed `engage_kill_switch` override, then read the
        derived switch (T59) as the run reading it."""
        engaged = switch.engage_from_overrides(
            self._settings, self.read_clock, window_id=run.window_id, run_id=run.run_id
        )
        if isinstance(engaged, switch.WriteFailed):
            self._alerter.deliver_without_store(
                "kill_switch_write_failed",
                self._scrub(
                    f"run {run.run_id}: an engage_kill_switch override could not be engaged "
                    f"({engaged.error})"
                ),
            )
            raise SystemExit(WRITE_FAILED_EXIT_CODE)
        with self._journal() as conn:
            rows = kill_switch_events_for(conn, run.window_id)
            runs = runs_for(conn, run.window_id)
        state = switch.derive(
            window,
            rows,
            [r.run for r in runs],
            [r.result for r in runs if r.result is not None],
            reading_run=run.run_id,
            lock_free=True,
        )
        return state.engaged

    def _phase_assets(
        self, run: PaperRunRow, book: _Book, rows: Sequence[DecisionRow], side: str
    ) -> dict[str, Asset]:
        """Check the clock and known listings, then read broker assets for
        the phase's open decisions, keyed by security ID. Ambiguous names,
        including a delisted name whose ticker was reused, stay out."""
        assert run.session is not None
        self.clock_precheck(run.session, book.last_ok_ingest)
        # A name the symbol map leaves ambiguous is never read (#2185): the
        # phase skips it or keeps its exit open (`_drop_ambiguous`).
        names = sorted(
            {a.decision.security_id for a in attempt_scope(rows, book.states, phase=side).attempts}
            - set(book.ambiguous)
        )
        unknown = [sid for sid in names if not book.symbols.get(sid) and sid not in book.unmappable]
        if unknown:
            raise ValueError(f"no listing known at close(S-1) for {unknown}")
        # A name with no broker form is never sent: untradable, so skipped (#1729).
        unresolved = {sid: UNRESOLVED_ASSET for sid in names if sid in book.unmappable}
        symbols = {
            sid: canonical_symbol(str(book.symbols[sid])) for sid in names if sid not in unresolved
        }
        if len(set(symbols.values())) != len(symbols):
            raise ValueError(f"two names share a broker symbol: {symbols}")
        answer = self._broker.assets(sorted(symbols.values())) if symbols else {}
        missing = sorted(sym for sym in symbols.values() if sym not in answer)
        if missing:
            raise ValueError(f"the assets read did not answer for {missing}")
        return {**unresolved, **{sid: answer[symbol] for sid, symbol in symbols.items()}}

    def _decimals(self) -> int:
        decimals = self._settings.alpaca.quantity_decimals
        if decimals is None:
            raise ValueError("alpaca.quantity_decimals is unset (T48b records it)")
        return decimals

    def _requests(
        self, built: phases.PhaseOrders, book: _Book, session: date
    ) -> list[OrderRequest]:
        return phases.requests_for(
            built,
            book.symbols,
            self._settings.paper.order_id_prefix,
            book.window.book_id,
            [o for o in book.orders if o.session == session],
            self._settings.alpaca.client_order_id_max_length,
            session=session,
        )

    def _submit_all(
        self,
        run: PaperRunRow,
        pairs: Sequence[tuple[OrderRow, OrderRequest]],
        counted: int,
        plan_decisions: int,
        held: Collection[str] = (),
        last_ok_ingest: datetime | None = None,
        *,
        window: PaperWindowRow,
        on_submit: Callable[[], None] | None = None,
    ) -> tuple[list[str], list[Skip]]:
        """Submit each journaled request in order and await its acknowledgement;
        `submit`'s `Order` passes the shape check after the acknowledgement's
        `accepted` event is journaled (module docstring).

        An allowlisted per-name refusal (`SUBMIT_ALLOWLIST`) of a **buy** closes its
        order `rejected` with the skip reason, with the decision's `skipped` row,
        in one write chunk, and counts toward the skip cap (`counted` skips so
        far, `plan_decisions` the plan's size); a count over the cap raises
        `SkipCapError` before the next submit (after its `skipped` alert). On a sell,
        or a buy of a `held` name, it is a `ReconciliationError`: a held name the
        broker refuses means the ledger and the broker disagree. Returns the ids
        submitted and the refusals' skips."""
        submitted: list[str] = []
        refused: list[Skip] = []
        for index, (row, request) in enumerate(pairs):
            assert run.session is not None
            if self._recheck:
                # After the longer poll: the clock pre-check runs again before
                # the next submit (item 4 (a)).
                self.clock_precheck(run.session, last_ok_ingest)
            # The switch is re-read before EVERY submit (#2182, owner decision
            # 2026-10-26): an owner kill mid-phase stops the phase's remaining
            # orders (closed `not_received`) and the batch ends
            # `skipped_kill_switch`, never `ok`.
            if self._engaged(run, window):
                self._killed = True
                self._phase_incomplete = True
                self._close_unsent(run, [r for r, _ in pairs[index:]])
                break
            # The window test comes last, right before `submit`: a store lock wait
            # (`store.writer_lock_retry_seconds`), the switch read's included, may
            # have run the clock past the window, and nothing is sent outside it
            # (#2178).
            if not self._in_submit_window(run.session, run):
                self._phase_incomplete = True
                self._close_unsent(run, [r for r, _ in pairs[index:]])
                break
            try:
                placed = self._broker.submit(request)
            except DuplicateClientOrderIdError as duplicate:
                self.replay(request, duplicate)
            except SUBMIT_ALLOWLIST as refusal:
                if row.side != _BUY or row.security_id in held:
                    raise ReconciliationError(
                        f"the broker refused the {row.side} of held name {row.security_id}"
                        f" ({type(refusal).__name__})"
                    ) from refusal
                skip = self._close_refused(run, row, refusal)
                refused.append(skip)
                if counted + len(refused) > skip_cap(self._frozen, plan_decisions):
                    self._alert_skips(run, refused)
                    raise SkipCapError(
                        f"{counted + len(refused)} skips counted against the cap of "
                        f"{skip_cap(self._frozen, plan_decisions)}"
                    ) from None
                continue
            else:
                if on_submit is not None:
                    on_submit()
                if not self._acknowledge(run, request.client_order_id, placed.broker_order_id):
                    self._recheck = True
                    self._set_aside.add(request.client_order_id)
                    submitted.append(request.client_order_id)
                    continue
                _refuse_shape(placed, Broker.submit.__name__)
            submitted.append(request.client_order_id)
        return submitted, refused

    def _in_submit_window(self, session: date, run: PaperRunRow) -> bool:
        """Whether the clock reads inside [open(S) - `paper.submit_window_before_open_minutes`,
        open(S) + `paper.submit_window_after_open_minutes`] (the interval of
        `run.submit_window`)."""
        paper = self._settings.paper
        opening = self._calendar.session_open(session)
        now = self.read_clock()
        if (
            self._run_book(run) == "sandbox"
            and sandbox_store_refusal(self._settings, "sandbox") is None
        ):
            return opening <= now <= self._calendar.session_close(session)
        return (
            opening - timedelta(minutes=paper.submit_window_before_open_minutes)
            <= now
            <= opening + timedelta(minutes=paper.submit_window_after_open_minutes)
        )

    def _close_unsent(self, run: PaperRunRow, rows: Sequence[OrderRow]) -> None:
        """Close each journaled but never-sent order `cancelled`, reason
        `not_received`, so none is left `pending`; the next in-window run
        re-attempts its decision (item 4 (a), judgment call 1 of #1841)."""
        self._recheck = True
        stamp = self.read_clock()
        with self._journal() as conn:
            for row in rows:
                append(
                    conn,
                    OrderEventRow(
                        client_order_id=row.client_order_id,
                        status="cancelled",
                        reason=_NOT_RECEIVED,
                        known_at=stamp,
                        ingested_at=stamp,
                    ),
                )
                self._set_aside.add(row.client_order_id)

    def _close_refused(self, run: PaperRunRow, row: OrderRow, refusal: Exception) -> Skip:
        """Journal an allowlisted refusal of a buy in one write chunk: the decision's
        `skipped` row first, then the order's terminal `rejected` event, both with the
        skip reason, so a fault between the two writes leaves neither."""
        assert row.decision_id is not None
        reason = next(r for cls, r in _REFUSAL_REASONS if isinstance(refusal, cls))
        stamp = self.read_clock()
        with self._journal() as conn:
            append(
                conn,
                DecisionEventRow(
                    decision_id=row.decision_id,
                    run_id=row.run_id,
                    status=_SKIPPED,
                    reason=reason,
                    known_at=stamp,
                    ingested_at=stamp,
                ),
            )
            append(
                conn,
                OrderEventRow(
                    client_order_id=row.client_order_id,
                    status="rejected",
                    reason=reason,
                    known_at=stamp,
                    ingested_at=stamp,
                ),
            )
        return Skip(row.decision_id, row.security_id, reason)

    def _acknowledge(
        self, run: PaperRunRow, coid: str, confirmed_broker_order_id: str | None = None
    ) -> bool:
        """Poll `get_order` until the broker knows the order, then journal its
        `accepted` event and check its shape (module docstring); True once
        acknowledged. At `paper.accept_wait_max_seconds` the run's first
        timeout journals one `pending_unresolved` event and one alert and
        returns False; a second raises `AcknowledgementTimeoutError`, the
        order left `pending`. `confirmed_broker_order_id` is the id of the broker's
        reply to `submit`, journaled on the `pending_unresolved` event so a later
        run never closes a confirmed order `not_received` (#3335)."""
        paper = self._settings.paper
        deadline = self.read_clock() + timedelta(seconds=paper.accept_wait_max_seconds)
        while True:
            try:
                order = self._broker.get_order(coid)
            except UnknownOrderError:
                now = self.read_clock()
                if now >= deadline:
                    self._leave_unresolved(run, coid, confirmed_broker_order_id)
                    return False
                self._sleep(min(paper.poll_interval_seconds, (deadline - now).total_seconds()))
                continue
            stamp = self.read_clock()
            with self._journal() as conn:
                append(
                    conn,
                    OrderEventRow(
                        client_order_id=coid,
                        event_at=order.submitted_at,
                        status=_ACCEPTED,
                        broker_order_id=order.broker_order_id,
                        raw_json=json.dumps(asdict(order), default=str, sort_keys=True),
                        known_at=stamp,
                        ingested_at=stamp,
                    ),
                )
            _refuse_shape(order, Broker.get_order.__name__)
            return True

    def _leave_unresolved(
        self, run: PaperRunRow, coid: str, broker_order_id: str | None = None
    ) -> None:
        """Journal the run's one `pending_unresolved` event for `coid` (carrying
        the submit reply's `broker_order_id`, #3335) and its alert, or raise
        `AcknowledgementTimeoutError` when the run already has one."""
        assert run.run_id is not None
        wait = self._settings.paper.accept_wait_max_seconds
        with self._journal() as conn:
            ids = [
                o.client_order_id
                for o in orders_for(conn, window_id=run.window_id)
                if o.run_id == run.run_id
            ]
            earlier = [
                e
                for e in order_events_for(conn, window_id=run.window_id, client_order_ids=ids)
                if e.status == _PENDING_UNRESOLVED
            ]
        if earlier:
            raise AcknowledgementTimeoutError(f"order {coid} not acknowledged within {wait}s")
        stamp = self.read_clock()
        with self._journal() as conn:
            append(
                conn,
                OrderEventRow(
                    client_order_id=coid,
                    status=_PENDING_UNRESOLVED,
                    broker_order_id=broker_order_id,
                    known_at=stamp,
                    ingested_at=stamp,
                ),
            )
        self._alerter.write(
            _PENDING_UNRESOLVED,
            run.run_id,
            self._session(run, self.read_clock),
            self._scrub(f"order {coid} not acknowledged within {wait}s: left pending_unresolved"),
            book_id=self._run_book(run),
        )

    def _await_sells(
        self, run: PaperRunRow, sells: Sequence[OrderRow], book: _Book, notes: list[str]
    ) -> None:
        """Poll this run's sells until each is terminal or
        `paper.sell_wait_seconds` has passed since the open, then collect them.
        Each round reads the open-orders list once; a sell not on it is read
        with `get_order` and leaves the wait only if that read is terminal."""
        assert run.session is not None
        paper = self._settings.paper
        deadline = self._calendar.session_open(run.session) + timedelta(
            seconds=paper.sell_wait_seconds
        )
        waiting = [
            row.client_order_id for row in sells if row.client_order_id not in self._set_aside
        ]
        round_number = 0
        while waiting:
            # One list read per round, not one read per open sell (#2614 item 1). A
            # sell leaves the wait only when its own read says terminal, so a list
            # that lags or leaves a sell out never ends the wait early (fail closed).
            listed = {order.client_order_id for order in self._broker.open_orders()}
            waiting = [
                c
                for c in waiting
                if c in listed or self._broker.get_order(c).status not in TERMINAL_STATUSES
            ]
            now = self.read_clock()
            round_number += 1
            if not waiting or now >= deadline:
                break
            self._sleep(min(paper.poll_interval_seconds, (deadline - now).total_seconds()))
        self._phase_time(notes, "sells_poll_rounds", count=round_number)
        if not waiting:
            self._phase_time(notes, "sells_terminal")
        self._phase_time(notes, "sell_collection_start")
        self._collect(run, sells, price_band=self._price_band(run, book), notes=notes)
        self._phase_time(notes, "sell_collection_end")

    def _price_band(self, run: PaperRunRow, book: _Book) -> PriceBand:
        """The fill-price band (#1981) over the book's reference prices."""
        assert run.session is not None
        return PriceBand(
            book.price_of,
            book.actions,
            run.session,
            self._settings.paper.max_fill_price_deviation,
            book.bar_sessions.__getitem__,
        )

    def _collect(
        self,
        run: PaperRunRow,
        orders: Sequence[OrderRow],
        *,
        notes: list[str],
        write_offs: WriteOffContext | None = None,
        price_band: PriceBand | None = None,
    ) -> tuple[int, ...]:
        """Collect this phase's orders (T58); a rejection verdict raises
        `RejectionCapError` naming the submitting run. `write_offs`, when given,
        back-fills the `written_off` row of a terminal buy of a pending
        rebalance that lacks one, visible as soon as this collection returns
        (spec "Two phases": a submitted buy that expires unfilled or is
        rejected is written off at collection, not at the phase's end); the
        decision ids written off that way are returned."""
        orders = [o for o in orders if o.client_order_id not in self._set_aside]
        if not orders:
            return ()
        assert run.run_id is not None
        collected = collect(
            self._broker,
            self._journal,
            orders,
            self.read_clock,
            _RUN,
            run.run_id,
            self._frozen,
            self._settings,
            write_offs=write_offs,
            price_band=price_band,
        )
        note_unjudged(collected, notes)
        if collected.rejections:
            raise RejectionCapError("; ".join(b.message for b in collected.rejections))
        return collected.written_off

    def _write_offs(
        self,
        run: PaperRunRow,
        rows: Sequence[DecisionRow],
        book: _Book,
        last: bool,
        *,
        completed: bool = False,
        deferred: Sequence[int] = (),
    ) -> tuple[int, ...]:
        """Append the buys phase's `written_off` rows (`reattempts.write_offs`)."""
        assert run.run_id is not None
        written = write_offs(
            rows, book.states, phase=_BUY, last=last, completed=completed, deferred=deferred
        )
        if not written:
            return ()
        stamp = self.read_clock()
        with self._journal() as conn:
            for row in written:
                append(
                    conn,
                    DecisionEventRow(
                        decision_id=row.decision_id,
                        run_id=run.run_id,
                        status=_WRITTEN_OFF,
                        reason=_UNFUNDED,
                        unfunded_notional=row.unfunded_notional,
                        known_at=stamp,
                        ingested_at=stamp,
                    ),
                )
        return tuple(row.decision_id for row in written)

    # --- the halt path -------------------------------------------------------------

    def halt(
        self,
        fault: Exception,
        run: PaperRunRow,
        *,
        write_offs: WriteOffContext | None = None,
    ) -> NoReturn:
        """Take the halt path for `fault` raised in `run` and re-raise it (module
        docstring). `write_offs` is the run's write-off context (T58)."""
        if run.run_id is None:
            raise ValueError("halt needs a journaled run (run_id is None)")
        if self._book_id is not None:
            # Another book's run is never halted here (#1400): not its switch,
            # not its orders, not its alert. An unreadable book halts as before.
            book = self._window_book(run)
            if book is not None:
                if isinstance(fault, BookMismatchError):
                    raise fault
                try:
                    self._check_book(run, book)
                except BookMismatchError as refused:
                    raise refused from fault
        stale = isinstance(fault, StaleDataError)
        stamp = _HaltClock(self, fault=isinstance(fault, ClockError))
        fault_type = type(fault).__name__
        headline = self._scrub(f"{fault_type}: {fault}")
        notes: list[str] = []

        if not stale:
            engaged = switch.engage(
                self._settings,
                stamp,
                window_id=run.window_id,
                source=_FAULT,
                fault_type=fault_type,
                reason=headline,
                run_id=run.run_id,
            )
            if isinstance(engaged, switch.WriteFailed):
                self._alerter.deliver_without_store(
                    "kill_switch_write_failed",
                    f"run {run.run_id} halted on {headline}; the engaged row could not be "
                    f"written ({engaged.error})",
                )
                raise SystemExit(WRITE_FAILED_EXIT_CODE) from fault

        try:
            requested = self._acknowledged_open(run)
        except Exception as exc:
            requested = []
            notes.append(f"open orders not read, no cancel attempted ({type(exc).__name__})")
        cancelled = [order for order in requested if self._cancel(order, stamp, notes)]
        for order in cancelled:
            self._read(order, run, stamp, notes, write_offs)

        stamp()  # one checked reading first, so a clock gone bad since sets clock_fault
        # The run's normal finish is bypassed on a halt. Deliver owed per-name
        # ticker-change lines before the halt alert while the store is writable.
        owed = list(dict.fromkeys(self._unsent))
        try:
            self.alert_unsent(run)
        except Exception as exc:
            notes.extend([f"skipped alert not written ({type(exc).__name__})", *owed])
        message = self._scrub("; ".join([headline, *dict.fromkeys(notes)]))
        alert_kind = _STALE_DATA if stale else _alert_kind(fault)
        try:
            self._alerter.write(
                alert_kind,
                run.run_id,
                self._session(run, stamp),
                message,
                clock_fault=stamp.fault,
                book_id=self._run_book(run),
            )
        except Exception as exc:
            notes.append(f"alert not written ({type(exc).__name__})")
            message = self._scrub("; ".join([headline, *dict.fromkeys(notes)]))
        finished = stamp()
        try:
            with self._journal() as conn:
                append(
                    conn,
                    PaperRunResultRow(
                        run_id=run.run_id,
                        finished_at=finished,
                        status=_STALE if stale else _HALTED,
                        fault_type=fault_type,
                        message=message,
                        clock_fault=stamp.fault,
                        known_at=finished,
                        ingested_at=finished,
                    ),
                )
        except Exception as exc:
            notes.append(f"result row not written ({type(exc).__name__})")
        if notes:
            fault.add_note(self._scrub("halt path: " + "; ".join(dict.fromkeys(notes))))
        raise fault

    def _acknowledged_open(self, run: PaperRunRow) -> list[OrderRow]:
        """The run's non-terminal orders with a broker-acknowledged event."""
        with self._journal() as conn:
            open_ = non_terminal_orders(conn, window_id=run.window_id)
            pending = {o.client_order_id for o in pending_orders(conn, window_id=run.window_id)}
        return [o for o in open_ if o.run_id == run.run_id and o.client_order_id not in pending]

    def _cancel(self, order: OrderRow, stamp: _HaltClock, notes: list[str]) -> bool:
        """Journal `cancel_requested`, call `cancel`, journal its outcome; return
        whether the cancel was requested. No call without its journal row."""
        coid = order.client_order_id
        if not self._event(coid, _CANCEL_REQUESTED, stamp, notes):
            notes.append(f"cancel of {coid} not attempted: its cancel_requested row failed")
            return False
        try:
            self._broker.cancel(coid)
        except Exception as exc:
            if classify(Broker.cancel.__name__, exc) is Verdict.ALLOWED:
                self._event(coid, _CANCEL_NOOP, stamp, notes)
            else:
                self._event(coid, _CANCEL_FAILED, stamp, notes)
                notes.append(f"cancel of {coid} failed ({type(exc).__name__})")
        return True

    def _read(
        self,
        order: OrderRow,
        run: PaperRunRow,
        stamp: _HaltClock,
        notes: list[str],
        write_offs: WriteOffContext | None,
    ) -> None:
        coid = order.client_order_id
        assert run.run_id is not None
        band: PriceBand | None = None
        try:
            assert run.session is not None
            cut = session_close(previous_session(run.session))
            with self._journal() as conn:
                actions = live_actions_as_of(conn, cut)
                bar_sessions: dict[str, date] = {}
                prices, unpriced = _optional_prices(
                    conn, run.session, [order.security_id], actions, bar_sessions=bar_sessions
                )
            band = PriceBand(
                _price_lookup(prices, unpriced),
                actions,
                run.session,
                self._settings.paper.max_fill_price_deviation,
                bar_sessions.__getitem__,
            )
        except Exception as exc:
            # A halt still reads back fills when its reference-price read fails.
            notes.append(f"halt read of {coid} has no price band ({type(exc).__name__})")
        try:
            collected = collect(
                self._broker,
                self._journal,
                [order],
                stamp,
                _RUN,
                run.run_id,
                self._frozen,
                self._settings,
                write_offs=write_offs,
                price_band=band,
            )
        except ClockError as exc:
            # Every later read of the account-wide feed meets the same skew:
            # name the first one, then the halt simply stands (#375).
            if not any(note.startswith(_READ_CLOCK_NOTE) for note in notes):
                notes.append(f"{_READ_CLOCK_NOTE}: {exc}")
            stamp.trip()
            return
        except SystemFaultError as exc:
            if "fill_price_outside_band:" in str(exc):
                reason = self._scrub(str(exc))
                engaged = switch.engage(
                    self._settings,
                    stamp,
                    window_id=run.window_id,
                    source=_FAULT,
                    fault_type=type(exc).__name__,
                    reason=reason,
                    run_id=run.run_id,
                )
                if isinstance(engaged, switch.WriteFailed):
                    self._alerter.deliver_without_store(
                        "kill_switch_write_failed",
                        f"run {run.run_id} halt read found {reason}; the engaged row could not be "
                        f"written ({engaged.error})",
                    )
                    raise SystemExit(WRITE_FAILED_EXIT_CODE) from exc
            else:
                self._event(coid, _CANCEL_FAILED, stamp, notes)
            notes.append(
                f"halt read of {coid} failed ({type(exc).__name__}: {self._scrub(str(exc))})"
            )
            return
        except Exception as exc:
            self._event(coid, _CANCEL_FAILED, stamp, notes)
            # The message is kept (scrubbed): a refusal such as #650's names
            # the timestamps that explain it (#730).
            notes.append(
                f"halt read of {coid} failed ({type(exc).__name__}: {self._scrub(str(exc))})"
            )
            return
        notes.extend(breach.message for breach in collected.rejections)
        note_unjudged(collected, notes)

    def _event(
        self, coid: str, status: str, stamp: Callable[[], datetime], notes: list[str]
    ) -> bool:
        """Journal a halt cancel event; on a store error note it and return False
        (the halt goes on: a store fault never cuts the halt path short)."""
        now = stamp()
        try:
            with self._journal() as conn:
                append(
                    conn,
                    OrderEventRow(
                        client_order_id=coid,
                        status=status,
                        reason=HALT_REASON,
                        known_at=now,
                        ingested_at=now,
                    ),
                )
        except Exception as exc:
            notes.append(f"{status} of {coid} not journaled ({type(exc).__name__})")
            return False
        return True

    def _session(self, run: PaperRunRow, stamp: Callable[[], datetime]) -> date:
        return run.session if run.session is not None else stamp().astimezone(_NEW_YORK).date()

    def _scrub(self, text: str) -> str:
        """`text` with every configured secret masked, in any case and in its
        repr-escaped form (as `Alerter` does)."""
        secrets = secret_values(self._settings)
        forms = {form for secret in secrets for form in (secret, repr(secret)[1:-1])}
        for form in sorted(forms, key=len, reverse=True):
            text = re.sub(re.escape(form), _MASK, text, flags=re.IGNORECASE)
        return text


def _drop_ambiguous(
    book: _Book, rows: Sequence[DecisionRow], phase: str, notes: list[str], alerted: list[str]
) -> tuple[frozenset[str], tuple[Skip, ...]]:
    """The batch's names the phase may build orders for, and the skips of the
    ones the one symbol map leaves ambiguous after a ticker change (#2185),
    each noted on the run with the change: never sent, and never under the old
    symbol. A buy or an ordinary sell of one is `skip_asset_unknown` (the
    allowlist's reason, so no schema change). A forced exit of one (`delisted`,
    `untargeted_receipt` or `window_stop`) is neither ordered nor skipped: it
    stays open, so the name is still held and `paper stop` refuses `not_flat`
    while it is; closing it skipped would leave the position held with its exit
    closed. Its line also goes on `alerted`, the run's `skipped` alert."""
    attempts = [
        a.decision
        for a in attempt_scope(rows, book.states, phase=phase).attempts
        if a.decision.security_id in book.ambiguous
    ]
    skips: list[Skip] = []
    for decision in attempts:
        note = book.ambiguous[decision.security_id]
        if decision.decision == _FORCED_EXIT:
            line = f"{note}; forced exit {decision.decision_id} kept open, not sent"
            notes.append(line)
            alerted.append(line)
            continue
        assert decision.decision_id is not None
        skips.append(Skip(decision.decision_id, decision.security_id, _SKIP_ASSET_UNKNOWN))
        notes.append(f"{note}; {decision.side} {decision.decision_id} {_SKIP_ASSET_UNKNOWN}")
    names = frozenset(r.security_id for r in rows) - set(book.ambiguous)
    return names, tuple(skips)


def _refuse_unknown_held(assets: Mapping[str, Asset], book: _Book, *, buys: bool = False) -> None:
    """A sells phase's name the broker's `assets` read does not know (its 404 answer,
    `UNRESOLVED_ASSET`) is a held name the broker lacks: the ledger and the broker
    disagree, so `ReconciliationError`, never a skip (spec amendment 2026-10-18
    item 2; PR #1730's any-name untradable answer is narrowed to buys). A name with
    no broker form (`book.unmappable`) keeps its untradable skip."""
    unknown = sorted(
        sid
        for sid, asset in assets.items()
        if asset is UNRESOLVED_ASSET
        and sid not in book.unmappable
        and (not buys or sid in book.ledger.positions)
    )
    if unknown:
        raise ReconciliationError(f"the broker does not know held names {unknown}")


def _refuse_shape(order: Order, method: str) -> None:
    """Raise `SystemFaultError` naming `refused_order_shape` when the `Order`
    `method` returned is not the default shape (module docstring). Called only
    after the order's event is journaled."""
    violation = order_shape_violation(order)
    if violation is not None:
        raise SystemFaultError(f"{violation.rule}: {method} returned {violation.detail}")


def _frozen_costs(window: PaperWindowRow) -> BuyCosts:
    """The window's frozen costs: `FROZEN_COSTS_KEYS` under `costs.` in
    `frozen_json` (spec req 14, #534, owner), never live `Settings`. A window
    whose `frozen_json` lacks one of them (started before #534), or holds a
    value `CostsConfig` refuses, raises `ValueError`: there is no fallback to
    `settings.costs`."""
    try:
        parsed = json.loads(window.frozen_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"window {window.window_id} frozen_json is not JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"window {window.window_id} frozen_json is not an object")
    keys = [f"{_COSTS_PREFIX}{k}" for k in FROZEN_COSTS_KEYS]
    missing = [k for k in keys if k not in parsed]
    if missing:
        raise ValueError(
            f"window {window.window_id} frozen_json lacks cost keys {missing} (a window "
            "started before #534 froze no costs; stop it and start a new one)"
        )
    try:
        costs = CostsConfig.model_validate(
            {k: parsed[f"{_COSTS_PREFIX}{k}"] for k in FROZEN_COSTS_KEYS}
        )
    except ValidationError as exc:
        # Costs hold no secret: put the stored value back in the message (#1093).
        detail = render_validation_errors(exc, show_input=lambda _key: True)
        raise ValueError(f"window {window.window_id} frozen costs: {detail}") from exc
    return BuyCosts(costs.per_side_bps, Commissions.from_config(costs))


def _price_lookup(
    prices: Mapping[str, float], unpriced: Mapping[str, str] | None = None
) -> Callable[[str], float]:
    """`price_of` over `prices`: a name in `unpriced` raises `ValueError` with
    the reason its read failed, any other name not read a plain one."""
    reasons = unpriced or {}

    def price_of(security_id: str) -> float:
        if security_id in reasons:
            raise ValueError(f"no reference price for {security_id}: {reasons[security_id]}")
        if security_id not in prices:
            raise ValueError(f"no reference price read for {security_id}")
        return prices[security_id]

    return price_of


def _open_sells(book: _Book, names: Collection[str], session: date) -> list[OpenSell]:
    """`risk.unfilled_sells` over the open own sells of `names` only. Its
    readers (`phases.sell_orders`' trim cap, `check_phase`'s
    `sell_sum_within_holding`) look up only the names the phase sells, all in
    `names`, so an unrelated open notional sell is never priced and never
    halts the batch (#569)."""
    return unfilled_sells(
        [o for o in book.orders if o.security_id in names],
        book.events,
        book.fills,
        book.price_of,
        book.actions,
        session=session,
    )


def _optional_prices(
    conn: duckdb.DuckDBPyConnection,
    session: date,
    names: Collection[str],
    actions: pl.DataFrame,
    *,
    bar_sessions: dict[str, date] | None = None,
) -> tuple[dict[str, float], dict[str, str]]:
    """The reference prices of the names only a non-terminal order brings into
    the book (#569, owner option (b)): each priced on its own, so one name
    with no bar at close(S-1) (or no valid price) does not stop the rest. A
    name that fails lands in the second map with its `ValueError` message;
    `price_of` raises it only if something reads that name's price."""
    priced: dict[str, float] = {}
    unpriced: dict[str, str] = {}
    for security_id in sorted(names):
        try:
            priced.update(
                reference_prices(conn, session, [security_id], actions, bar_sessions=bar_sessions)
            )
        except ValueError as exc:
            unpriced[security_id] = str(exc)
    return priced, unpriced


def _listings(
    conn: duckdb.DuckDBPyConnection,
    session: date,
    names: Sequence[str],
    settings: Settings,
    window_id: int,
) -> tuple[dict[str, str | None], frozenset[str], frozenset[str], dict[str, str]]:
    """Each name's broker symbol from the one symbol map
    (`reconcile_run.order_symbols`, #2185: its current listing at S among rows
    known at close(S-1), under the new symbol of a ticker change the window's
    reconciliation on S applied; None without one, without a broker form or
    when ambiguous), the names whose listing has no broker form (`unmappable`,
    #1729), the names whose listing ended (`delisted`) at close(S-1), and the
    names a ticker change leaves ambiguous, with their notes.

    A delisted name whose ticker a later issuer reused is also ambiguous.
    Its order stays on the existing per-name guard path (#2286)."""
    if not names:
        return {}, frozenset(), frozenset(), {}
    cut = session_close(previous_session(session))
    mapped = order_symbols(conn, session, names, settings, window_id)
    symbols = {sid: mapped.symbols.get(sid) for sid in names}
    unmappable = frozenset(sid for sid, symbol in mapped.symbols.items() if symbol is None)
    ends = current_listings(
        listing_ends_as_of(conn, cut, settings, list(names)), previous_session(session)
    )
    delisted = frozenset(sid for sid, row in ends.items() if row["status"] == DELISTED)
    ambiguous = dict(mapped.ambiguous)
    if delisted:
        current = current_listings(listings_as_of(conn, cut, sorted(delisted)), session)
        reused = _refuse_reused_tickers(
            conn,
            cut,
            session,
            current,
            delisted,
            symbols,
            settings.alpaca.class_symbols,
            mapped.chained,
        )
        for sid, note in reused.items():
            ambiguous[sid] = f"{ambiguous[sid]}; {note}" if sid in ambiguous else note
    return symbols, unmappable, delisted, ambiguous


def _refuse_reused_tickers(
    conn: duckdb.DuckDBPyConnection,
    cut: datetime,
    session: date,
    current: Mapping[str, Mapping[str, Any]],
    delisted: frozenset[str],
    symbols: Mapping[str, str | None],
    class_symbols: Mapping[str, str] | None,
    chained: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """For each `delisted` name, mark ambiguous when another security's current
    listing (as of close(S-1), across the whole universe) names the same
    ticker with a strictly later `valid_from`: a later issuer who reused it.
    Check both its listing ticker and the symbol the order map would send.
    Tickers compare in their broker form (`broker_symbol`, #1729), the form the
    `assets` read is made in, so a delisted `BF-B` collides with a later `BFB`.
    An earlier owner of the same ticker (this name itself took it over from
    someone even older) is not a collision, and neither is a coincidental
    match with a security that has never been this name's own listing's
    ticker since. A held predecessor's chain successor (`chained`, #3031) is
    no later issuer of the successor symbol the order map sends it under: that
    listing is the one the reconciliation on S matched the position to."""
    if not delisted:
        return {}
    universe = current_listings(listings_as_of(conn, cut), session)
    collisions: dict[str, list[str]] = {}
    for sid in delisted:
        row = current.get(sid)
        if row is None:
            continue
        listing_ticker = broker_symbol(row, class_symbols) or str(row["ticker"])
        tickers = {listing_ticker}
        if symbols.get(sid):
            tickers.add(canonical_symbol(str(symbols[sid])))
        own_valid_from = row["valid_from"]
        successor = (chained or {}).get(sid)
        sent = canonical_symbol(str(symbols[sid])) if symbols.get(sid) else None
        for ticker in sorted(tickers):
            reused_by = sorted(
                other
                for other, other_row in universe.items()
                if other != sid
                and not (other == successor and ticker == sent)
                and (broker_symbol(other_row, class_symbols) or str(other_row["ticker"])) == ticker
                and other_row["valid_from"] is not None
                and (own_valid_from is None or other_row["valid_from"] > own_valid_from)
            )
            if reused_by:
                collisions.setdefault(sid, []).append(
                    f"ticker {ticker} reused by later issuer {', '.join(reused_by)}"
                )
    return {
        sid: f"{sid} {'; '.join(reuses)}; broker asset ambiguous"
        for sid, reuses in collisions.items()
    }


def last_ok_price_ingest(
    conn: duckdb.DuckDBPyConnection, *, by: datetime | None = None
) -> datetime | None:
    """The latest `finished_at` of an `ok` daily ingest of the price source
    (`ingest.PRICE_SOURCE`, mode `ingest.MODE`), finished at or before `by` when
    given; None when there is none. Only those runs count for the run's
    staleness check (step 2) and the clock pre-check's floor (owner decision on
    #1440 Q3, 2026-10-10): an EDGAR run, a backfill, a holes fill or a repair
    says nothing about today's prices."""
    sql = "SELECT max(finished_at) FROM ingestion_runs WHERE status = ? AND source = ? AND mode = ?"
    params: list[object] = [INGEST_OK, PRICE_SOURCE, INGEST_MODE]
    if by is not None:
        sql += " AND finished_at <= ?"
        params.append(by)
    row = conn.execute(sql, params).fetchone()
    return None if row is None or row[0] is None else row[0]


def _last_ok_ingest(conn: duckdb.DuckDBPyConnection) -> datetime | None:
    """The clock pre-check's floor: `last_ok_price_ingest` at any time."""
    return last_ok_price_ingest(conn)


#: Supplied orders go closes first (a long sold, then a short covered), then opens.
_SUPPLIED_RANK: dict[PositionIntent, int] = {
    PositionIntent.SELL_TO_CLOSE: 0,
    PositionIntent.BUY_TO_CLOSE: 1,
    PositionIntent.SELL_TO_OPEN: 2,
    PositionIntent.BUY_TO_OPEN: 3,
}


class SuppliedOrderError(ValueError):
    """A supplied batch breaks a rule; nothing was sent."""


def submit_supplied_orders(
    broker: Broker,
    requests: Sequence[OrderRequest],
    *,
    positions: Mapping[str, float],
    max_orders: int,
    quantity_decimals: int,
    before_submit: Callable[[OrderRequest], None] | None = None,
    allow_short: bool = False,
) -> list[tuple[OrderRequest, bool]]:
    """Send a book's already-sized orders, for a book whose targets are supplied (the pick
    book, spike #3767) and that keeps no journal window. Strategy books never use it.

    Every rule is checked before the first submit, and a break raises `SuppliedOrderError`
    with nothing sent: a paper broker only; at most `max_orders`; one order per name and
    side; a sell by quantity, never above the held `positions` rounded down to
    `quantity_decimals` (no short unless `allow_short`); a buy by notional. With
    `allow_short` (a pick book that may sell short) a `sell_to_open` is a whole number of
    shares sold from no long holding, and a `buy_to_close` a quantity within the short held
    (`positions` is negative for a short); nothing else changes. Orders go sells first. A
    client order id the broker already knows (`get_order`, or `DuplicateClientOrderIdError`)
    is not sent again. `before_submit`, when given, runs just before each order that is
    actually sent, never for a refused batch or an order already placed. A cap below one
    refuses every order. Any other broker error propagates and stops the batch.

    Returns each request with whether this call sent it."""
    if broker.paper is not True:
        raise SuppliedOrderError("the broker is not a paper broker")
    if len(requests) > max_orders:
        raise SuppliedOrderError(f"{len(requests)} orders exceed the cap of {max_orders}")
    seen: set[tuple[str, Side]] = set()
    for request in requests:
        key = (request.symbol, request.side)
        if key in seen:
            raise SuppliedOrderError(f"more than one {request.side.value} of {request.symbol}")
        seen.add(key)
        held_qty = positions.get(request.symbol, 0.0)
        intent = request.position_intent
        if intent is PositionIntent.SELL_TO_OPEN:
            if not allow_short or held_qty > 0:
                raise SuppliedOrderError(f"short sale of {request.symbol} is not allowed")
            if request.quantity is None or not float(request.quantity).is_integer():
                raise SuppliedOrderError(f"short sale of {request.symbol} must be whole shares")
        elif intent is PositionIntent.BUY_TO_CLOSE:
            if not allow_short or held_qty >= 0:
                raise SuppliedOrderError(f"cover of {request.symbol} is not allowed")
            if request.quantity is None or request.quantity > -held_qty:
                raise SuppliedOrderError(f"cover of {request.symbol} is not within the short")
        elif request.side is Side.SELL:
            held = round_down(held_qty, quantity_decimals)
            if request.quantity is None or request.quantity > held:
                raise SuppliedOrderError(f"sell of {request.symbol} is not within the holding")
        elif request.notional is None:
            raise SuppliedOrderError(f"buy of {request.symbol} must be by notional")
        elif held_qty < 0:
            raise SuppliedOrderError(f"buy of {request.symbol} on a short must be a cover")
    ordered = sorted(requests, key=lambda r: _SUPPLIED_RANK[r.position_intent])
    result: list[tuple[OrderRequest, bool]] = []
    for request in ordered:
        try:
            broker.get_order(request.client_order_id)
        except UnknownOrderError:
            pass
        else:
            result.append((request, False))
            continue
        if before_submit is not None:
            before_submit(request)  # only for an order about to be sent
        try:
            broker.submit(request)
        except DuplicateClientOrderIdError:
            result.append((request, False))
            continue
        result.append((request, True))
    return result
