"""Tracking comparison, per-period decomposition (Phase 4 spec req 10, ADR 0005
check 1; plan T65; per book and per period, ADR 0017 B.7 and C, plan T156).

`compare_periods(window, trial, journal, actions, prices, stop_session)` is pure:
no clock, no store, no live
`Settings` read. Per rebalance period i of the window's cadence (a month at
`month_end`, an ISO week at `week_end`, a session at `daily`; spec req 10 as
amended 2026-10-09) (consecutive sessions
`trial.sessions[i]` = T_i and `trial.sessions[i + 1]` = T_{i+1}) it
computes:

- the **raw difference**: paper's return (ledger equity at close(T_{i+1})
  over close(T_i), both from `journal.positions_daily`) minus the trial's
  period return (`trial.equity[T_{i+1}] / trial.equity[T_i] - 1`);
- the **dividend term**: over equity at close(T_i), the sum over
  `corporate_actions` dividend rows with `ex_date` in (T_i, T_{i+1}] and
  `known_at <= close(T_{i+1})` of amount x the ledger quantity held on the
  ex-date (`positions_daily`), net of matched `dividend_cash` credits the
  T_{i+1} mark absorbed. A credit matched to an older ex-date is subtracted
  in the period that absorbs it, so it does not leave unexplained equity;
- the **fill-timing term**: over equity at close(T_i), [sum over buys of
  (the paper fill price - the frozen `execution.fill_price` bar price on the
  fill's session) x filled quantity, less the same sum over sells], so a buy
  that paid more or a sell that received less than the bar makes the term
  positive (`prices` is the caller's bound accessor for that frozen bar: this
  module never reads `Settings.execution.fill_price` itself: the caller binds
  `prices` once from the window's frozen key, req 14, #366 Q20, #526);
- the **residual**: raw + dividend term + fill-timing term;
- the **residue term**: each T_i residue's share of its journal P&L, using the
  two marks' values and adjustment cash absorbed by the second mark only;
- the **modelled cost**: the trial's base-level `cost_paid` at T_i over the
  trial's own equity at close(T_i) (spec req 10: "the trial's base-level
  `cost_paid` at T_i over its equity at close(T_i)" - "its" is the trial's,
  not paper's, so the threshold tracks the trial's own scale and is unaffected
  by paper's account size relative to the trial's).

The check applies `window`'s frozen `paper.tracking_k` to that period's
modelled cost, against the series the frozen `paper.tracking_rule` names
(`raw` or `residual`): under `raw` only periods with a `missed` rebalance
event are excluded from the check (listed separately); under `residual`,
periods with an override are excluded too (a `decisions` row with
`decision = "override"` at T_i). A period with a `skip_*` decision is listed
with its names whichever rule applies, never excluded. A period whose
T_{i+1} falls on or after `stop_session` is left out of the result
entirely ("uncompared"): no term is computed for it. `window.frozen_json`
is read for `paper.tracking_k` and `paper.tracking_rule` only, never live
`Settings` (spec req 14). The dividend match also reads the window's frozen
`risk.reconcile_dividend_credit_sessions` and `risk.reconcile_cash_tolerance`.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from itertools import pairwise
from typing import Literal, cast
from zoneinfo import ZoneInfo

import duckdb
import polars as pl

from tradepartner.backtest.costs import borrow_fee
from tradepartner.backtest.frozen import frozen_values
from tradepartner.backtest.holdout import Flags
from tradepartner.backtest.run import run_hypothesis
from tradepartner.backtest.schedule import fill_session, rebalance_sessions
from tradepartner.calendar import (
    all_sessions,
    previous_session,
    session_close,
)
from tradepartner.config import Cadence, RiskConfig, Settings
from tradepartner.execution.dividend_dues import net_dividend_dues
from tradepartner.execution.ledger import (
    Ledger,
    from_journal,
    reversed_adjustment_id,
    reversed_true_up_ids,
)
from tradepartner.execution.lock import resolve_book
from tradepartner.execution.marks import UnreadableMarkError, equity_at
from tradepartner.execution.plan import residue as residue_of
from tradepartner.execution.plan import stop_session as stop_session_of_request
from tradepartner.execution.slippage import Slippage, repair_successors, window_slippage
from tradepartner.execution.window import window_cadence
from tradepartner.store import journal as store_journal
from tradepartner.store import registry
from tradepartner.store.asof import prices_as_of
from tradepartner.store.db import open_for_write, utc_now
from tradepartner.store.journal import (
    AdjustmentRow,
    DecisionEventRow,
    DecisionRow,
    OrderedFill,
    OrderRow,
    PaperPlanRow,
    PaperReportRow,
    PaperRunRow,
    PaperWindowRow,
    PaperWindowStopRow,
    PositionDailyRow,
    RebalanceEventRow,
)

PriceOf = Callable[[str, date], float | None]
Connect = Callable[[], AbstractContextManager[duckdb.DuckDBPyConnection]]

_NEW_YORK = ZoneInfo("America/New_York")
#: How far back the rebalance-session searches look: the slowest cadence, `month_end`,
#: has a rebalance session within two calendar months of any day.
_REBALANCE_SEARCH = timedelta(days=62)
_DIVIDEND = "dividend"
_SPLIT = "split"
_DIVIDEND_CASH = "dividend_cash"
_MISSED = "missed"
_OVERRIDE = "override"
_SKIP_PREFIX = "skip_"
_RAW = "raw"
_RESIDUAL = "residual"
_PAPER_TRACKING_K = "paper.tracking_k"
_PAPER_TRACKING_RULE = "paper.tracking_rule"

#: The backtest conventions paper cannot copy, printed with every report
#: (spec req 10, last sentence).
CONVENTIONS: tuple[str, ...] = (
    "stale_exit",
    "missing_fill",
    "exit_at_last_close",
    "sells_and_buys_at_one_price_versus_two_phases",
    "unspent_cash",
    "residues",
)


@dataclass(frozen=True)
class TrialPeriods:
    """The tracking trial's base-level series as `compare_periods` needs them.

    `sessions` is every rebalance session the trial covers, T_0 to the last
    completed T, sorted ascending with no gaps; consecutive entries give each
    period's (T_i, T_{i+1}) pair. `equity` is the base-level strategy equity
    (`trial_equity`, the strategy series at the trial's base
    `cost_per_side_bps`) at close of each session in `sessions`. `cost_paid`
    is the base-level modelled cost paid at each rebalance in `sessions`
    (`trial_rebalances.cost_paid`), keyed by the rebalance's own session
    (T_i, not T_{i+1}).
    """

    sessions: Sequence[date]
    equity: Mapping[date, float]
    cost_paid: Mapping[date, float]
    #: The tracking trial's own id (plan T65b): `compare_targets` needs it to read
    #: `trial_weights`, keyed by `fill_session`, not `session`, so it is not one of
    #: this dataclass's other maps. `None` only for a caller (an existing test) that
    #: never calls `compare_targets`; `compare_periods` never reads this field.
    trial_id: int | None = None
    #: The cadence `sessions` are rebalance sessions at: the window's frozen cadence
    #: (`window.window_cadence`, #1286), which `_trial_periods` reads `sessions` at and
    #: `compare_targets` passes to `fill_session`. The `month_end` default serves only a
    #: hand-built test trial; `paper report` and `paper check` always set it.
    cadence: Cadence = "month_end"


@dataclass(frozen=True)
class Journal:
    """The window's journal rows `compare_periods` and `compare_targets` read.
    `fills` need not be pre-filtered of superseded ones: `compare_periods` drops
    `fill.superseded_by is not None` rows itself, so a superseded fill and its
    replacement are counted once, through the live one only."""

    positions_daily: Sequence[PositionDailyRow]
    adjustments: Sequence[AdjustmentRow]
    decisions: Sequence[DecisionRow]
    decision_events: Sequence[DecisionEventRow] = field(default_factory=tuple)
    orders: Sequence[OrderRow] = field(default_factory=tuple)
    fills: Sequence[OrderedFill] = field(default_factory=tuple)
    runs: Sequence[PaperRunRow] = field(default_factory=tuple)
    rebalance_events: Sequence[RebalanceEventRow] = field(default_factory=tuple)
    #: The window's `paper_plans` rows (plan T65b): `compare_targets` reads each
    #: fill session's `store_max_ingested_at` from here, never from `Settings`.
    plans: Sequence[PaperPlanRow] = field(default_factory=tuple)


@dataclass(frozen=True)
class PeriodRow:
    """One compared rebalance period i: T_i, T_{i+1} and every req 10 term."""

    rebalance_session: date
    next_session: date
    raw: float
    dividend_term: float
    fill_timing_term: float
    residual: float
    residue_term: float
    modelled_cost: float
    missed: bool
    override: bool
    skip_names: tuple[str, ...]
    excluded: bool
    passed: bool
    short_dividend_term: float = 0.0
    short_borrow_fee_term: float = 0.0
    short_book: bool = False

    @property
    def short_report_line(self) -> str | None:
        """The two short tracking terms, absent on a long-only book."""
        if not self.short_book:
            return None
        return (
            f"short dividends {self.short_dividend_term:.6f} "
            f"headline borrow fee {self.short_borrow_fee_term:.6f}"
        )

    #: Residue names whose mark says tradable is false or unknown.
    residue_untradable: tuple[str, ...] = ()
    #: Residue names with an absorbed quantity true-up.
    residue_trued_up: tuple[str, ...] = ()
    #: Paper's and the trial's own period returns, whose difference is `raw` (#3180):
    #: `economic_fidelity` compounds them. `None` only on a hand-built test row.
    paper_return: float | None = None
    trial_return: float | None = None


@dataclass(frozen=True)
class PeriodComparison:
    """The req 10 tracking comparison over every compared rebalance period."""

    tracking_rule: str
    tracking_k: float
    periods: tuple[PeriodRow, ...]
    passed: bool
    failing_period: date | None
    conventions: tuple[str, ...] = CONVENTIONS


def _frozen_paper(window: PaperWindowRow) -> tuple[float, str]:
    """(`paper.tracking_k`, `paper.tracking_rule`) from `window.frozen_json`,
    never live `Settings` (spec req 14)."""
    try:
        parsed = json.loads(window.frozen_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"window {window.window_id} frozen_json is not JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"window {window.window_id} frozen_json is not an object")
    missing = [key for key in (_PAPER_TRACKING_K, _PAPER_TRACKING_RULE) if key not in parsed]
    if missing:
        raise ValueError(f"window {window.window_id} frozen_json lacks keys {missing}")
    tracking_k = parsed[_PAPER_TRACKING_K]
    tracking_rule = parsed[_PAPER_TRACKING_RULE]
    if not isinstance(tracking_k, int | float) or isinstance(tracking_k, bool):
        raise ValueError(f"window {window.window_id} {_PAPER_TRACKING_K} is {tracking_k!r}")
    if tracking_rule not in (_RAW, _RESIDUAL):
        raise ValueError(f"window {window.window_id} {_PAPER_TRACKING_RULE} is {tracking_rule!r}")
    return float(tracking_k), tracking_rule


def _local(at: datetime) -> date:
    return at.astimezone(_NEW_YORK).date()


def _quantity_at(marks: Sequence[PositionDailyRow], security_id: str, session: date) -> float:
    for row in marks:
        if row.session == session and row.security_id == security_id:
            return -row.quantity if row.position_side == "short" else row.quantity
    return 0.0


def _actions_as_of(actions: pl.DataFrame, t: datetime) -> pl.DataFrame:
    """The latest revision of each `corporate_actions` identity with
    `known_at <= t`, dropped if cancelled: a simplified in-memory mirror of
    `store.asof.live_actions_as_of`'s `_ACTION_IDENTITY_PARTITION` (#108): the
    identity is `(security_id, source_action_id)` when the frame carries a
    non-empty `source_action_id`, else `(security_id, action_type, ex_date)`,
    so a re-dated event (a changed `ex_date` on the same `source_action_id`)
    stays one row at its latest ex-date, never two."""
    if actions.is_empty():
        return actions
    frame = actions.filter(pl.col("known_at") <= t)
    if frame.is_empty():
        return frame
    if "source_action_id" in frame.columns:
        has_source = pl.col("source_action_id").fill_null("") != ""
        identity_expr = (
            pl.when(has_source)
            .then(pl.format("src:{}:{}", "security_id", "source_action_id"))
            .otherwise(
                pl.format(
                    "typ:{}:{}:{}", "security_id", "action_type", pl.col("ex_date").cast(pl.Utf8)
                )
            )
            .alias("_identity")
        )
        frame = (
            frame.with_columns(identity_expr)
            .sort("known_at")
            .group_by("_identity", maintain_order=True)
            .last()
            .drop("_identity")
        )
    else:
        frame = (
            frame.sort("known_at")
            .group_by(["security_id", "action_type", "ex_date"], maintain_order=True)
            .last()
        )
    if "cancelled" in frame.columns:
        frame = frame.filter(~pl.col("cancelled").fill_null(False))
    return frame


def _dividend_term(
    window: PaperWindowRow,
    actions_as_of_next: pl.DataFrame,
    adjustments: Sequence[AdjustmentRow],
    marks: Sequence[PositionDailyRow],
    t_i: date,
    t_next: date,
) -> float:
    if actions_as_of_next.is_empty():
        return 0.0
    frozen = json.loads(window.frozen_json)
    risk = RiskConfig()
    credit_sessions = int(
        frozen.get(
            "risk.reconcile_dividend_credit_sessions", risk.reconcile_dividend_credit_sessions
        )
    )
    cash_tolerance = float(
        frozen.get("risk.reconcile_cash_tolerance", risk.reconcile_cash_tolerance)
    )
    # Reconciliation keeps one extra credit window of older dues, so a late
    # payment cannot consume a newer dividend on the same name.
    lookback_start = t_next
    for _ in range(2 * credit_sessions):
        lookback_start = previous_session(lookback_start)
    period_start = t_i
    for _ in range(credit_sessions):
        period_start = previous_session(period_start)
    lookback_start = min(lookback_start, period_start)
    absorbed_at = max(m.known_at for m in marks if m.session == t_next)
    prior_absorbed_at = max(m.known_at for m in marks if m.session == t_i)
    credited: dict[str, list[AdjustmentRow]] = {}
    for adjustment in adjustments:
        if (
            adjustment.kind == _DIVIDEND_CASH
            and adjustment.security_id is not None
            and adjustment.session <= t_next
            and adjustment.known_at <= absorbed_at
        ):
            credited.setdefault(adjustment.security_id, []).append(adjustment)
            credit_start = adjustment.session
            for _ in range(credit_sessions):
                credit_start = previous_session(credit_start)
            lookback_start = min(lookback_start, credit_start)
    dues: dict[str, list[tuple[date, float]]] = {}
    for action_row in actions_as_of_next.filter(pl.col("action_type") == _DIVIDEND).iter_rows(
        named=True
    ):
        ex_date = action_row["ex_date"]
        if not (lookback_start < ex_date <= t_next):
            continue
        security_id = action_row["security_id"]
        #: Entitlement is held as of the session before the ex-date (the
        #: record date; `execution.reconcile_run._dividends` uses the same
        #: `previous_session(ex_date)` holding), never the ex-date's own close.
        quantity = _quantity_at(marks, security_id, previous_session(ex_date))
        if quantity:
            dues.setdefault(security_id, []).append(
                (ex_date, float(action_row["ratio_or_amount"]) * quantity)
            )
    remaining, matches = net_dividend_dues(
        dues, credited, credit_sessions=credit_sessions, cash_tolerance=cash_tolerance
    )
    current_due = math.fsum(
        amount
        for dated in remaining.values()
        for ex_date, amount in dated
        if t_i < ex_date <= t_next
    )
    late_credit = math.fsum(
        amount
        for credit, ex_date, amount in matches
        if ex_date <= t_i and not (credit.session <= t_i and credit.known_at <= prior_absorbed_at)
    )
    return current_due - late_credit


def _short_terms(
    window: PaperWindowRow,
    journal: Journal,
    actions_as_of_next: pl.DataFrame,
    t_i: date,
    t_next: date,
) -> tuple[float, float]:
    """Short dividends owed and headline fee in dollars over one period.

    Each day uses the prior session's short mark, matching backtest accrual
    over calendar days. A missing intermediate mark is refused.
    """
    frozen = json.loads(window.frozen_json)
    if frozen.get("portfolio.side", "long_only") != "long_short":
        return 0.0, 0.0
    rate = float(frozen["costs.borrow_bps_per_year"])
    if not math.isfinite(rate) or rate < 0:
        raise ValueError(f"invalid headline borrow fee {rate!r}")
    short_marks = {
        (row.session, row.security_id): row
        for row in journal.positions_daily
        if row.position_side == "short" and row.security_id is not None
    }
    owed = 0.0
    if not actions_as_of_next.is_empty():
        for action in actions_as_of_next.filter(pl.col("action_type") == _DIVIDEND).iter_rows(
            named=True
        ):
            ex_date = action["ex_date"]
            if not t_i < ex_date <= t_next:
                continue
            name = action["security_id"]
            prior = short_marks.get((previous_session(ex_date), name))
            if prior is None:
                continue
            already_debited = any(
                a.kind == _DIVIDEND_CASH
                and a.security_id == name
                and ex_date <= a.session <= t_next
                and a.known_at <= session_close(t_next)
                for a in journal.adjustments
            )
            if not already_debited:
                owed += prior.quantity * float(action["ratio_or_amount"])
    fee = 0.0
    sessions = [s for s in all_sessions() if t_i <= s <= t_next]
    for prior_session, current_session in pairwise(sessions):
        if not any(row.session == prior_session for row in journal.positions_daily):
            raise ValueError(f"no mark for short fee on {prior_session}")
        prior_values = [
            row.value
            for (marked_session, _), row in short_marks.items()
            if marked_session == prior_session
        ]
        if any(value is None or not math.isfinite(value) for value in prior_values):
            raise ValueError(f"unreadable short mark for {prior_session}")
        # Short marks are unsigned (#1872 item 10); the backtest's fee takes signed values.
        fee += borrow_fee(
            {str(i): -value for i, value in enumerate(prior_values) if value is not None},
            rate,
            (current_session - prior_session).days,
        )
    return owed, fee


def _fill_timing_term(
    fills: Sequence[OrderedFill], prices: PriceOf, t_i: date, t_next: date
) -> float:
    total = 0.0
    for item in fills:
        if item.fill.superseded_by is not None:
            continue
        session = _local(item.fill.filled_at)
        if not (t_i < session <= t_next):
            continue
        bar = prices(item.security_id, session)
        if bar is None:
            raise ValueError(f"no bar price for {item.security_id} on {session}")
        delta = (item.fill.price - bar) * item.fill.quantity
        if item.side == "sell":
            delta = -delta
        total += delta
    return total


def _residues_at(
    journal: Journal,
    actions: pl.DataFrame,
    window_id: int,
    day: date,
    period_end: date | None = None,
) -> dict[str, float]:
    """Residues visible at a session's own mark, including its opening cut."""
    marks = {
        m.security_id: m for m in journal.positions_daily if m.session == day and m.security_id
    }
    if not marks:
        return {}
    k = max(m.known_at for m in journal.positions_daily if m.session == day)
    known_runs = tuple(
        r for r in journal.runs if r.session is not None and r.session <= day and r.known_at <= k
    )
    run_ids = {r.run_id for r in known_runs}
    decisions = [d for d in journal.decisions if d.run_id in run_ids and d.known_at <= k]
    events = [e for e in journal.decision_events if e.run_id in run_ids and e.known_at <= k]
    earlier_marks = [
        m
        for m in journal.positions_daily
        if m.run_id in run_ids and m.known_at <= k and m.session <= day
    ]
    adjustments = [a for a in journal.adjustments if a.known_at <= session_close(day)]
    historical = {
        a.security_id
        for a in adjustments
        if a.window_id == window_id and a.session <= day and a.kind == "carried_residue"
    }
    skipped = {
        e.decision_id
        for e in events
        if e.status == "skipped" and e.reason in {"dust", "untradable"}
    }
    historical.update(d.security_id for d in decisions if d.decision_id in skipped)
    result: dict[str, float] = {}
    for name, mark in marks.items():
        if mark.quantity < 0 or mark.position_side == "short":
            if name in historical:
                raise ValueError(f"{name} {day} to {period_end or day}: short residue")
            continue
        quantity = residue_of(
            name,
            adjustments,
            decisions,
            events,
            earlier_marks,
            Ledger(positions={name: mark.quantity}, cash=0.0, through=day),
            _actions_as_of(actions, session_close(day)),
            window_id=window_id,
            runs=known_runs,
        )
        if quantity:
            result[name] = quantity
    return result


def _receipt_source(
    row: AdjustmentRow,
    source_rows: Sequence[AdjustmentRow],
    actions: pl.DataFrame,
    t_i: date,
    t_next: date,
) -> str:
    name = row.security_id
    if name is None:
        raise ValueError(f"{t_i} to {t_next}: {row.kind} names no security")
    prefix = f"{name} {t_i} to {t_next}: {row.kind}"
    try:
        details = json.loads(row.explanation_json or "{}")
    except ValueError as exc:
        raise ValueError(f"{prefix} unreadable explanation") from exc
    if not isinstance(details, dict):
        raise ValueError(f"{prefix} unreadable explanation")
    if row.kind == "merger_receipt":
        merger_id = details.get("merger_id")
        sources = {
            a.security_id
            for a in source_rows
            if a.kind == "corporate_action_cash"
            and a.security_id
            and a.explanation_json
            and isinstance(merger_id, str)
            and _merger_id(a) == merger_id
        }
        if len(sources) != 1:
            raise ValueError(f"{prefix} has {'no' if not sources else 'multiple'} merger source")
        return next(iter(sources))
    candidates = [
        a
        for a in actions.iter_rows(named=True)
        if a["action_type"] == "spinoff" and a["security_id"] == name and a["ex_date"] <= t_next
    ]
    parents = {a.get("source_action_id") for a in candidates if a.get("source_action_id")}
    if len(parents) != 1 or (
        details.get("parent_security_id") and details["parent_security_id"] not in parents
    ):
        raise ValueError(f"{prefix} has no matching spinoff action or parent disagreement")
    return str(next(iter(parents)))


def _merger_id(row: AdjustmentRow) -> str | None:
    try:
        payload = json.loads(row.explanation_json or "{}")
    except ValueError:
        return None
    value = payload.get("merger_id") if isinstance(payload, dict) else None
    return value if isinstance(value, str) else None


def _dividend_fraction(
    row: AdjustmentRow,
    journal: Journal,
    actions: pl.DataFrame,
    window: PaperWindowRow,
    window_id: int,
    t_i: date,
    t_next: date,
    k_next: datetime,
    residue_at_start: float | None,
    rebalance_sessions: Sequence[date],
) -> float:
    """Residue share of the oldest unnetted dividend entitlement."""
    name = row.security_id
    if name is None:
        raise ValueError(f"{t_i} to {t_next}: dividend_cash names no security")
    try:
        frozen = json.loads(window.frozen_json)
        if not isinstance(frozen, dict):
            raise ValueError("frozen settings are not an object")
        credit_sessions = int(
            frozen.get(
                "risk.reconcile_dividend_credit_sessions",
                RiskConfig().reconcile_dividend_credit_sessions,
            )
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} {t_i} to {t_next}: unreadable dividend credit window") from exc
    earliest = row.session
    for _ in range(credit_sessions):
        earliest = previous_session(earliest)
    actions_at_credit = _actions_as_of(actions, session_close(row.session))
    candidates = sorted(
        a["ex_date"]
        for a in actions_at_credit.iter_rows(named=True)
        if a["action_type"] == "dividend"
        and a["security_id"] == name
        and earliest < a["ex_date"] <= row.session
    )
    prior_credits = sum(
        1
        for a in journal.adjustments
        if a.window_id == window_id
        and a.security_id == name
        and a.kind == "dividend_cash"
        and a.known_at <= k_next
        and a.session > earliest
        and (a.session, a.known_at) < (row.session, row.known_at)
    )
    if prior_credits >= len(candidates):
        raise ValueError(f"{name} {t_i} to {t_next}: dividend_cash has no ex-date")
    entitlement_day = previous_session(candidates[prior_credits])
    mark = next(
        (
            m
            for m in journal.positions_daily
            if m.security_id == name and m.session == entitlement_day and m.known_at <= k_next
        ),
        None,
    )
    if mark is None or mark.quantity <= 0:
        raise ValueError(f"{name} {t_i} to {t_next}: dividend_cash has no entitlement mark")
    if residue_at_start is None:
        basis_day = next(
            (day for day in reversed(rebalance_sessions) if day <= entitlement_day), None
        )
        residue_at_start = (
            _residues_at(journal, actions, window_id, basis_day).get(name, 0.0)
            if basis_day is not None
            else 0.0
        )
    return residue_at_start / mark.quantity


def _residue_term(
    journal: Journal,
    actions: pl.DataFrame,
    window: PaperWindowRow,
    window_id: int,
    t_i: date,
    t_next: date,
    rebalance_sessions: Sequence[date],
) -> tuple[float, tuple[str, ...], tuple[str, ...]]:
    """Return marked journal P&L of T_i residues and their untradable names."""
    marks_i = {
        m.security_id: m
        for m in journal.positions_daily
        if m.session == t_i and m.security_id is not None
    }
    marks_next = {
        m.security_id: m
        for m in journal.positions_daily
        if m.session == t_next and m.security_id is not None
    }
    k_i = max(m.known_at for m in journal.positions_daily if m.session == t_i)
    k_next = max(m.known_at for m in journal.positions_daily if m.session == t_next)
    period_rows = [
        a
        for a in journal.adjustments
        if a.window_id == window_id
        and a.security_id is not None
        and a.session <= t_next
        and a.known_at <= k_next
        and not (a.session <= t_i and a.known_at <= k_i)
    ]
    residues = _residues_at(journal, actions, window_id, t_i, t_next)
    actions_next = _actions_as_of(actions, session_close(t_next))
    source_rows = [
        a
        for a in journal.adjustments
        if a.window_id == window_id and a.session <= t_next and a.known_at <= k_next
    ]
    reversed_ids = reversed_true_up_ids(source_rows, t_next)
    # A true-up and its reversal both inside the period cancel: neither moves quantity.
    period_row_ids = {a.adjustment_id for a in period_rows if a.adjustment_id is not None}
    cancelled_ids: set[int] = set()
    for a in period_rows:
        target = reversed_adjustment_id(a)
        if (
            a.adjustment_id is not None
            and target is not None
            and target in reversed_ids
            and target in period_row_ids
        ):
            cancelled_ids.update((a.adjustment_id, target))
    for a in period_rows:
        if a.kind == "carried_residue":
            raise ValueError(f"{a.security_id} {t_i} to {t_next}: carried_residue inside period")
        if a.kind not in {
            "corporate_action_cash",
            "dividend_cash",
            "cash_in_lieu",
            "merger_receipt",
            "spinoff_receipt",
            "auto_true_up",
            "owner_true_up",
        }:
            raise ValueError(f"{a.security_id} {t_i} to {t_next}: unclassified {a.kind}")
    receipts: dict[str, float] = {}
    received: dict[str, float] = {}
    quantity_names: set[str] = set()
    for a in period_rows:
        name = a.security_id
        if name is None:
            continue
        had_residue = (
            any(
                name in _residues_at(journal, actions, window_id, day)
                for day in rebalance_sessions
                if day < t_i and any(m.session == day for m in journal.positions_daily)
            )
            if name not in marks_i
            else False
        )
        if (
            name not in marks_i
            and a.kind
            not in {
                "merger_receipt",
                "spinoff_receipt",
                "corporate_action_cash",
                "dividend_cash",
            }
            and had_residue
        ):
            raise ValueError(f"{name} {t_i} to {t_next}: {a.kind} on unheld name")
        if name not in marks_i and a.kind == "corporate_action_cash":
            try:
                details = json.loads(a.explanation_json or "{}")
            except (TypeError, ValueError):
                details = {}
            late = (
                not a.quantity
                and isinstance(details, dict)
                and (details.get("delisting_cash") is True or _merger_id(a))
            )
            if not late and had_residue:
                raise ValueError(f"{name} {t_i} to {t_next}: corporate_action_cash on unheld name")
        if a.quantity and a.adjustment_id not in cancelled_ids:
            quantity_names.add(name)
        if a.kind not in {"merger_receipt", "spinoff_receipt"}:
            continue
        source = _receipt_source(a, source_rows, actions_next, t_i, t_next)
        if a.quantity:
            quantity_names.add(source)
        receiver = marks_next.get(name)
        if receiver is None or receiver.mark_price is None:
            raise ValueError(f"{name} {t_i} to {t_next}: {a.kind} receiver has no mark_price")
        value = (a.quantity or 0.0) * receiver.mark_price
        receipts[source] = receipts.get(source, 0.0) + value
        received[name] = received.get(name, 0.0) + value
    live_fills = [
        f
        for f in journal.fills
        if f.fill.superseded_by is None
        and f.fill.known_at <= k_next
        and t_i < _local(f.fill.filled_at) <= t_next
    ]
    total = 0.0
    untradable: list[str] = []
    trued_up: list[str] = []
    for name, residue in residues.items():
        mark_i = marks_i[name]
        rows = [a for a in period_rows if a.security_id == name]
        has_fill = any(f.security_id == name for f in live_fills)
        if has_fill and name in quantity_names:
            raise ValueError(f"{name} {t_i} to {t_next}: fill with quantity-bearing period row")
        mark_next = marks_next.get(name)
        if mark_next is not None and mark_next.position_side == "short":
            raise ValueError(f"{name} {t_i} to {t_next}: short residue")
        if (
            mark_next is None
            and not has_fill
            and not any(a.quantity and a.adjustment_id not in cancelled_ids for a in rows)
        ):
            raise ValueError(f"{name} {t_i} to {t_next}: unexplained missing mark")
        if mark_i.tradable is not True or (
            mark_next is not None and mark_next.tradable is not True
        ):
            untradable.append(name)
        value_next = mark_next.value if mark_next is not None else 0.0
        if has_fill:
            try:
                frozen = json.loads(window.frozen_json)
                if not isinstance(frozen, dict):
                    raise ValueError("frozen settings are not an object")
                tolerance = float(
                    frozen.get(
                        "risk.reconcile_quantity_tolerance",
                        RiskConfig().reconcile_quantity_tolerance,
                    )
                )
                held = from_journal(
                    [
                        f
                        for f in journal.fills
                        if f.fill.superseded_by is None
                        and f.fill.known_at <= k_next
                        and _local(f.fill.filled_at) <= t_i
                    ],
                    journal.orders,
                    [
                        a
                        for a in journal.adjustments
                        if a.window_id == window_id and a.session <= t_next and a.known_at <= k_next
                    ],
                    actions_next,
                    None,
                    window.starting_cash,
                    t_next,
                    window_id=window_id,
                    quantity_tolerance=tolerance,
                )
                if mark_next is None or mark_next.mark_price is None:
                    raise ValueError("no next mark_price")
                value_next = held.positions.get(name, 0.0) * mark_next.mark_price
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{name} {t_i} to {t_next}: ledger replay: {exc}") from exc
        if mark_i.value is None or value_next is None:
            raise ValueError(f"{name} {t_i} to {t_next}: missing mark value")
        period_ids = {a.adjustment_id for a in rows}
        if any(
            (
                a.kind in {"auto_true_up", "owner_true_up"}
                and a.adjustment_id not in reversed_ids
                and reversed_adjustment_id(a) is None
            )
            or ((target := reversed_adjustment_id(a)) is not None and target not in period_ids)
            for a in rows
        ):
            trued_up.append(name)
        ordinary_cash = math.fsum((a.cash or 0.0) for a in rows if a.kind != "dividend_cash")
        dividend_cash = 0.0
        for row in rows:
            if row.kind != "dividend_cash":
                continue
            fraction = (
                _dividend_fraction(
                    row,
                    journal,
                    actions,
                    window,
                    window_id,
                    t_i,
                    t_next,
                    k_next,
                    residue,
                    rebalance_sessions,
                )
                if has_fill
                else residue / mark_i.quantity
            )
            dividend_cash += fraction * (row.cash or 0.0)
        total += (
            residue
            / mark_i.quantity
            * (
                value_next
                - mark_i.value
                + ordinary_cash
                + receipts.get(name, 0.0)
                - received.get(name, 0.0)
            )
        )
        total += dividend_cash
    # A late cash or stock receipt uses the fraction at the exit mark.
    late_flows: dict[str, float] = dict(receipts)
    for row in period_rows:
        name = row.security_id
        if name is not None and name not in marks_i and row.kind == "dividend_cash":
            had_residue = any(
                name in _residues_at(journal, actions, window_id, day)
                for day in rebalance_sessions
                if day < t_i and any(m.session == day for m in journal.positions_daily)
            )
            if had_residue:
                fraction = _dividend_fraction(
                    row,
                    journal,
                    actions,
                    window,
                    window_id,
                    t_i,
                    t_next,
                    k_next,
                    None,
                    rebalance_sessions,
                )
                total += fraction * (row.cash or 0.0)
            continue
        if name is None or name in marks_i or row.kind != "corporate_action_cash" or row.quantity:
            continue
        try:
            details = json.loads(row.explanation_json or "{}")
        except ValueError:
            details = {}
        if isinstance(details, dict) and (details.get("delisting_cash") is True or _merger_id(row)):
            late_flows[name] = late_flows.get(name, 0.0) + (row.cash or 0.0)
    for name, flow in late_flows.items():
        if name in marks_i or not flow:
            continue
        exit_start = next(
            (
                start
                for start, end in reversed(list(pairwise(rebalance_sessions)))
                if end <= t_i
                and any(
                    m.security_id == name and m.session == start and m.known_at <= k_next
                    for m in journal.positions_daily
                )
                and not any(
                    m.security_id == name and m.session == end and m.known_at <= k_next
                    for m in journal.positions_daily
                )
            ),
            None,
        )
        if exit_start is None:
            # No held exit period means there was no residue to allocate.
            continue
        exit_mark = next(
            m
            for m in journal.positions_daily
            if m.security_id == name and m.session == exit_start and m.known_at <= k_next
        )
        if exit_mark.quantity <= 0:
            raise ValueError(f"{name} {t_i} to {t_next}: late cash has no positive exit quantity")
        fraction = (
            _residues_at(journal, actions, window_id, exit_start).get(name, 0.0)
            / exit_mark.quantity
        )
        total += fraction * flow
    return total, tuple(sorted(untradable)), tuple(sorted(trued_up))


def compare_periods(
    window: PaperWindowRow,
    trial: TrialPeriods,
    journal: Journal,
    actions: pl.DataFrame,
    prices: PriceOf,
    stop_session: date | None,
) -> PeriodComparison:
    """The req 10 tracking comparison, every term per period (module docstring).

    `actions` is the raw `corporate_actions` rows the window's lifetime could
    ever need (not pre-cut to one as-of instant): `compare_periods` applies its
    own per-period cutoffs, close(T_i) for the residue term and close(T_{i+1})
    for the dividend and split terms, since no single cutoff serves every
    period. `window.window_id` must be set.

    `prices` serves only the fill-timing term. Residues use the journal marks.
    """
    if window.window_id is None:
        raise ValueError("the window has no window_id")
    tracking_k, tracking_rule = _frozen_paper(window)
    live_fills = [item for item in journal.fills if item.fill.superseded_by is None]
    periods: list[PeriodRow] = []
    failing: date | None = None
    for t_i, t_next in zip(trial.sessions, trial.sessions[1:], strict=False):
        if stop_session is not None and t_next >= stop_session:
            continue
        if t_i not in trial.equity or t_next not in trial.equity:
            raise ValueError(f"trial has no equity for {t_i} or {t_next}")
        if t_i not in trial.cost_paid:
            raise ValueError(f"trial has no cost_paid for {t_i}")
        paper_equity_i = equity_at(journal.positions_daily, t_i)
        paper_equity_next = equity_at(journal.positions_daily, t_next)
        paper_return = paper_equity_next / paper_equity_i - 1
        trial_return = trial.equity[t_next] / trial.equity[t_i] - 1
        raw = paper_return - trial_return

        actions_as_of_next = _actions_as_of(actions, session_close(t_next))
        short_dividends, short_fee = _short_terms(window, journal, actions_as_of_next, t_i, t_next)

        dividend_term = (
            _dividend_term(
                window,
                actions_as_of_next,
                journal.adjustments,
                journal.positions_daily,
                t_i,
                t_next,
            )
            / paper_equity_i
        )
        fill_timing_term = _fill_timing_term(live_fills, prices, t_i, t_next) / paper_equity_i
        residual = raw + dividend_term + fill_timing_term
        residue_sum, residue_untradable, residue_trued_up = _residue_term(
            journal, actions, window, window.window_id, t_i, t_next, trial.sessions
        )
        residue_term = residue_sum / paper_equity_i
        modelled_cost = trial.cost_paid[t_i] / trial.equity[t_i]

        missed = any(
            event.rebalance_session == t_i and event.status == _MISSED
            for event in journal.rebalance_events
        )
        override = any(
            d.rebalance_session == t_i and d.decision == _OVERRIDE for d in journal.decisions
        )
        skip_names = tuple(
            sorted(
                {
                    d.security_id
                    for d in journal.decisions
                    if d.rebalance_session == t_i and d.decision.startswith(_SKIP_PREFIX)
                }
            )
        )

        excluded = missed or (tracking_rule == _RESIDUAL and override)
        value = residual if tracking_rule == _RESIDUAL else raw
        threshold = tracking_k * modelled_cost
        period_passed = excluded or abs(value) <= threshold
        if not period_passed and failing is None:
            failing = t_i

        periods.append(
            PeriodRow(
                rebalance_session=t_i,
                next_session=t_next,
                raw=raw,
                dividend_term=dividend_term,
                fill_timing_term=fill_timing_term,
                residual=residual,
                residue_term=residue_term,
                modelled_cost=modelled_cost,
                missed=missed,
                override=override,
                skip_names=skip_names,
                excluded=excluded,
                passed=period_passed,
                short_dividend_term=short_dividends / paper_equity_i,
                short_borrow_fee_term=short_fee / paper_equity_i,
                short_book=json.loads(window.frozen_json).get("portfolio.side") == "long_short",
                residue_untradable=residue_untradable,
                residue_trued_up=residue_trued_up,
                paper_return=paper_return,
                trial_return=trial_return,
            )
        )

    return PeriodComparison(
        tracking_rule=tracking_rule,
        tracking_k=tracking_k,
        periods=tuple(periods),
        passed=all(m.passed for m in periods),
        failing_period=failing,
    )


# --- Cumulative economic fidelity (#3180; report only) -----------------------------

FidelityVerdict = Literal["consistent", "divergent", "too_few_periods"]
_BPS = 10_000.0


@dataclass(frozen=True)
class Fidelity:
    """The window's cumulative paper return against the tracking trial's (#3180).

    Report only: no check, exit code or stored row reads it, and it never changes a
    per-period verdict of the `PeriodComparison` it is computed from. Both returns
    compound every compared period, excluded ones included (a compounded return
    cannot skip a period), and `excluded` names each excluded period with its reason
    (`missed`, or `override` under the `residual` rule), so none is silently dropped.
    """

    paper_return: float
    trial_return: float
    #: (paper_return - trial_return) x 10,000.
    gap_bps: float
    periods: int
    excluded: tuple[tuple[date, str], ...]
    max_gap_bps: float
    min_periods: int
    verdict: FidelityVerdict

    @property
    def report_lines(self) -> tuple[str, ...]:
        """The `paper report` lines: the cumulative line, then any excluded periods."""
        head = (
            f"  fidelity (report only): cumulative paper {self.paper_return:.6f} trial "
            f"{self.trial_return:.6f} gap {self.gap_bps:+.1f} bp over {self.periods} "
            f"period(s); {self.verdict.replace('_', ' ')} (max {self.max_gap_bps:g} bp, "
            f"min {self.min_periods} periods)"
        )
        if not self.excluded:
            return (head,)
        listed = ", ".join(f"{session} ({reason})" for session, reason in self.excluded)
        return (head, f"  fidelity excluded periods, kept in the cumulative: {listed}")


def economic_fidelity(
    comparison: PeriodComparison, *, max_gap_bps: float, min_periods: int
) -> Fidelity:
    """The cumulative fidelity line over `comparison.periods` (#3180), pure.

    `verdict` is `too_few_periods` below `min_periods` compared periods, else
    `consistent` when |gap| <= `max_gap_bps`, else `divergent`. The thresholds are
    the caller's live `paper.fidelity_*` keys, never frozen: the line is a
    diagnostic, not a rule. Raises `ValueError` for a row without both period
    returns or with a non-finite one."""
    paper_growth = 1.0
    trial_growth = 1.0
    excluded: list[tuple[date, str]] = []
    for period in comparison.periods:
        if period.paper_return is None or period.trial_return is None:
            raise ValueError(f"period {period.rebalance_session} has no paper or trial return")
        if not (math.isfinite(period.paper_return) and math.isfinite(period.trial_return)):
            raise ValueError(f"period {period.rebalance_session} return is not finite")
        paper_growth *= 1 + period.paper_return
        trial_growth *= 1 + period.trial_return
        if period.excluded:
            reason = _MISSED if period.missed else _OVERRIDE
            excluded.append((period.rebalance_session, reason))
    paper_return = paper_growth - 1
    trial_return = trial_growth - 1
    gap_bps = (paper_return - trial_return) * _BPS
    count = len(comparison.periods)
    verdict: FidelityVerdict
    if count < min_periods:
        verdict = "too_few_periods"
    elif abs(gap_bps) <= max_gap_bps:
        verdict = "consistent"
    else:
        verdict = "divergent"
    return Fidelity(
        paper_return=paper_return,
        trial_return=trial_return,
        gap_bps=gap_bps,
        periods=count,
        excluded=tuple(excluded),
        max_gap_bps=max_gap_bps,
        min_periods=min_periods,
        verdict=verdict,
    )


# --- Target comparison (spec req 10, last paragraph; plan T65b) --------------------

_WEIGHT_TOLERANCE = 1e-9
#: "Any bar, action or filing" (spec req 10): the fact tables a late-ingested row
#: can live in, each with `known_at`/`ingested_at` (module docstring, "Definitions").
_LATE_DATA_TABLES: tuple[str, ...] = ("prices_daily", "corporate_actions", "facts")
_EXECUTION_FILL_PRICE = "execution.fill_price"
Difference = Literal["override", "late_data", "bug"]


@dataclass(frozen=True)
class TargetRow:
    """One name whose paper target differed from the tracking trial's at one
    fill session (spec req 10's target comparison). `paper_weight` is the
    decisions' `target_weight` at `rebalance_session` (None when paper named no
    target for it there); `trial_weight` is the trial's `trial_weights` at the
    matching fill session (None when the trial named no target for it there)."""

    rebalance_session: date
    security_id: str
    paper_weight: float | None
    trial_weight: float | None
    difference: Difference


@dataclass(frozen=True)
class TargetComparison:
    """Every differing name across the tracking trial's sessions (empty when
    paper's targets matched the trial's `trial_weights` everywhere, within
    `_WEIGHT_TOLERANCE`)."""

    rows: tuple[TargetRow, ...]


def _weight_or_zero(weight: float | None) -> float:
    return 0.0 if weight is None else weight


def _trial_weights_at(
    store: duckdb.DuckDBPyConnection, trial_id: int
) -> dict[tuple[date, str], float]:
    """`{(fill_session, security_id): target_weight}` for `trial_id`'s base-level
    `trial_weights` (targets are identical across cost levels, backtest spec
    "Data / interfaces")."""
    rows = store.execute(
        "SELECT fill_session, security_id, target_weight FROM trial_weights WHERE trial_id = ?",
        [trial_id],
    ).fetchall()
    return {(fill, security_id): float(weight) for fill, security_id, weight in rows}


def _latest_plan(plans: Sequence[PaperPlanRow], rebalance_session: date) -> PaperPlanRow | None:
    """The latest (by `known_at`) `paper_plans` row planning `rebalance_session`,
    or None when it was never planned."""
    candidates = [p for p in plans if p.rebalance_session == rebalance_session]
    return max(candidates, key=lambda p: p.known_at) if candidates else None


def _late_data(
    store: duckdb.DuckDBPyConnection,
    security_id: str,
    cutoff: datetime,
    max_ingested_at: datetime,
) -> bool:
    """Whether `security_id` has a `prices_daily`, `corporate_actions` or `facts`
    row known by `cutoff` (close(T_i)) but ingested after `max_ingested_at` (the
    plan's `store_max_ingested_at`): the tracking trial saw a row the paper plan
    could not (spec req 10)."""
    for table in _LATE_DATA_TABLES:
        row = store.execute(
            f"SELECT 1 FROM {table} WHERE security_id = ? AND known_at <= ? "
            "AND ingested_at > ? LIMIT 1",
            [security_id, cutoff, max_ingested_at],
        ).fetchone()
        if row is not None:
            return True
    return False


def compare_targets(
    window: PaperWindowRow,
    trial: TrialPeriods,
    journal: Journal,
    store: duckdb.DuckDBPyConnection,
) -> TargetComparison:
    """The req 10 target comparison: per fill session F_i =
    `schedule.fill_session(T_i)`, the decisions' `target_weight` at rebalance
    session T_i against the tracking trial's `trial_weights` at F_i (module
    docstring's last paragraph). A differing name (beyond `_WEIGHT_TOLERANCE`,
    absent on either side counted as weight 0) is reported `override` when its
    decision at T_i is an `override`; else `late_data` when `_late_data` finds a
    late-ingested row for it; else `bug` (a look-ahead or determinism fault).
    Equal weights are not reported, so an empty `TargetComparison` is "every
    fill session passed".

    `store` is a read-only connection: `trial_weights` and the fact tables are
    read directly (there is no registry reader for `trial_weights`, and the
    fact tables are read once per differing name, not materialised whole).
    Raises `ValueError` only when `trial.trial_id` is None (the caller must
    have read it from a real `trials` row). A rebalance session never planned
    at all (a `missed` run, or one not yet due) is skipped, not raised on
    (quant-auditor finding on PR #525): there is nothing paper decided there
    to compare. A session that was planned but whose `paper_plans` row lacks
    `store_max_ingested_at` has no cutoff for the late-data check, so a
    differing name there defaults to `bug` rather than raising.

    `trial.sessions[-1]` is never compared: like `compare_periods`'s
    `zip(sessions, sessions[1:])`, the trial's last rebalance session has no
    further session to fill into inside this trial, so the engine never
    planned it (`trial_weights` carries no row at `fill_session(sessions[-1])`)
    — comparing it would flag every one of paper's names there `bug` for no
    reason (quant-auditor finding on PR #525)."""
    if trial.trial_id is None:
        raise ValueError("the trial has no trial_id")
    trial_weights = _trial_weights_at(store, trial.trial_id)
    rows: list[TargetRow] = []
    for t_i in trial.sessions[:-1]:
        f_i = fill_session(t_i, trial.cadence)
        session_decisions = {
            d.security_id: d for d in journal.decisions if d.rebalance_session == t_i
        }
        names = set(session_decisions) | {sid for fs, sid in trial_weights if fs == f_i}
        if not names:
            continue
        # A rebalance session never planned at all (a `missed` run, or one still
        # pending) has nothing paper decided to compare: skip it rather than
        # raise (quant-auditor finding on PR #525 — `paper report` must not
        # crash on a window with a missed or not-yet-due rebalance). When a
        # session WAS planned but its row lacks `store_max_ingested_at` (a data
        # anomaly, not a missed run), the late-data check below has no cutoff
        # to use and a differing name there defaults to `bug`.
        plan = _latest_plan(journal.plans, t_i)
        if plan is None:
            continue
        max_ingested_at = plan.store_max_ingested_at
        cutoff = session_close(t_i)
        for security_id in sorted(names):
            decision = session_decisions.get(security_id)
            paper_weight = decision.target_weight if decision is not None else None
            trial_weight = trial_weights.get((f_i, security_id))
            if (
                abs(_weight_or_zero(paper_weight) - _weight_or_zero(trial_weight))
                <= _WEIGHT_TOLERANCE
            ):
                continue
            difference: Difference
            if decision is not None and decision.decision == _OVERRIDE:
                difference = "override"
            elif max_ingested_at is not None and _late_data(
                store, security_id, cutoff, max_ingested_at
            ):
                difference = "late_data"
            else:
                difference = "bug"
            rows.append(
                TargetRow(
                    rebalance_session=t_i,
                    security_id=security_id,
                    paper_weight=paper_weight,
                    trial_weight=trial_weight,
                    difference=difference,
                )
            )
    return TargetComparison(rows=tuple(rows))


# --- `paper report` (spec req 10; plan T65b) ---------------------------------------


@dataclass(frozen=True)
class Report:
    """What `report()` computed and wrote: the two req 10 comparisons and the
    `paper_reports` row it appended."""

    comparison: PeriodComparison
    targets: TargetComparison
    paper_report: PaperReportRow
    #: Per-fill slippage against the session open (#1733); None only in canned test reports.
    slippage: Slippage | None = None
    #: Why `slippage` is None when the computation raised (#1741): `paper report`
    #: prints `slippage n/a (<reason>)` and the `paper_reports` row is still written.
    slippage_note: str | None = None
    #: Set when the window was capped short of the last completed rebalance session
    #: because the book has no marks there (a halted session, #2448).
    window_note: str | None = None
    #: The report-only cumulative fidelity line (#3180); None only in canned test reports.
    fidelity: Fidelity | None = None


class MarksMissing(ValueError):
    """A rebalance session inside the report window has no `positions_daily` mark
    (#2448), or has one that cannot be read (#2470: no cash, a non-finite value).
    `report` raises it before any trial opens, so nothing is written."""


#: The tracking trial's Sharpe needs two period returns, and N rebalance sessions give
#: N - 1 of them, so a report needs three sessions (#2468).
_MIN_REBALANCE_SESSIONS = 3


class NothingToCompareYet(Exception):
    """A book with fewer than three rebalance sessions through the last completed one
    has too few periods to compare (#1923, #2468). `report` raises it before any trial opens, so
    nothing is written: no refused `in_sample` row, no failed tracking row."""


def _local_date(at: datetime) -> date:
    return at.astimezone(_NEW_YORK).date()


def _last_completed_rebalance_session(now: datetime, cadence: Cadence) -> date:
    """The latest rebalance session at `cadence` whose close is at or before `now`:
    `paper report`'s "last completed T" (spec req 10)."""
    today = _local_date(now)
    sessions = rebalance_sessions(today - _REBALANCE_SEARCH, today, cadence)
    return next(t for t in reversed(sessions) if session_close(t) <= now)


def _stop_session_of(stops: Sequence[PaperWindowStopRow]) -> date | None:
    """The stop session (`plan.stop_session`) of the window's `requested` stop, or
    None when the window was never asked to stop (still open, or abandoned with
    no `requested` row of its own kind read here)."""
    requested = [s for s in stops if s.state == "requested"]
    return stop_session_of_request(min(s.at for s in requested)) if requested else None


def _frozen_fill_price(window: PaperWindowRow) -> Literal["close", "open"]:
    """`execution.fill_price` from `window.frozen_json` (req 14 amendment, #366 Q20,
    owner): the tracking trial's fill-timing term and the `prices` callable
    it binds use the convention frozen at `paper start`, never live
    `Settings` (`config.FROZEN_EXECUTION_KEYS`). The residue term is unaffected
    by this freeze (#606): it always reads through a separate `closes`
    accessor pinned to `close`, so a window frozen with `fill_price = "open"`
    still prices residues at the close, like the marks."""
    try:
        parsed = json.loads(window.frozen_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"window {window.window_id} frozen_json is not JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"window {window.window_id} frozen_json is not an object")
    value = parsed.get(_EXECUTION_FILL_PRICE)
    if value not in ("close", "open"):
        raise ValueError(f"window {window.window_id} {_EXECUTION_FILL_PRICE} is {value!r}")
    return cast(Literal["close", "open"], value)


def _price_of(
    store: duckdb.DuckDBPyConnection, fill_price_key: Literal["close", "open"]
) -> PriceOf:
    """A `PriceOf` reading `fill_price_key`'s raw bar for `(security_id, session)`,
    known as of close(`session`) (ADR 0003 rule 2: a late bar is stamped at the
    session close, so this is exactly the cutoff a same-day read would see). An
    id with no bar of its own there reads its repair successor's bar of the
    session (`slippage.repair_successors`, #4155): `repair-resolution` moved
    it there while the journal keeps the old id."""
    successor_of = repair_successors(store)

    def read(security_id: str, session: date) -> float | None:
        frame = prices_as_of(store, session_close(session), [security_id]).filter(
            pl.col("session") == session
        )
        if frame.is_empty():
            return None
        return float(frame[fill_price_key][0])

    def price(security_id: str, session: date) -> float | None:
        own = read(security_id, session)
        if own is not None:
            return own
        successor = successor_of(security_id, session)
        return None if successor is None else read(successor, session)

    return price


def _journal_for(conn: duckdb.DuckDBPyConnection, window_id: int) -> Journal:
    """The full `Journal` of `window_id`'s rows, through `store.journal`'s single
    readers (module docstring, "Journal not initialised" pattern aside: this
    assumes the journal is already initialised, as it must be for an open or
    closed window to exist)."""
    with_events = store_journal.decisions_for(conn, window_id)
    return Journal(
        positions_daily=store_journal.positions_daily_for(conn, window_id),
        adjustments=store_journal.adjustments_for(conn, window_id),
        decisions=tuple(d.decision for d in with_events),
        decision_events=tuple(e for d in with_events for e in d.events),
        orders=store_journal.orders_for(conn, window_id=window_id),
        fills=store_journal.fills_for(conn, window_id=window_id),
        runs=tuple(rw.run for rw in store_journal.runs_for(conn, window_id)),
        rebalance_events=store_journal.rebalance_events_for(conn, window_id),
        plans=store_journal.plans_for(conn, window_id),
    )


def _trial_periods(
    conn: duckdb.DuckDBPyConnection, trial_id: int, cadence: Cadence
) -> TrialPeriods:
    """`TrialPeriods` for `trial_id`'s base cost level (backtest spec: "targets are
    identical across levels"; `trial_id` carried so `compare_targets` can read
    `trial_weights` itself), at the window's `cadence` (#1286: one period per
    rebalance period of that cadence, an ISO week at `week_end`).

    `sessions` is `schedule.rebalance_sessions(start, end, cadence)` over the trial's own
    window, never every `trial_equity` row: that table carries one row per
    calendar session (the daily equity curve `engine.run` marks through), not
    one per rebalance, so reading its `session` column directly would hand
    `compare_periods` the wrong, far denser set of periods."""
    found = conn.execute(
        "SELECT hypothesis_id, start_session, end_session FROM trials WHERE trial_id = ?",
        [trial_id],
    ).fetchone()
    if found is None:
        raise ValueError(f"no trial {trial_id}")
    hypothesis_id, start_session, end_session = found
    hypothesis = registry.get_hypothesis_by_id(conn, hypothesis_id)
    base_level = float(frozen_values(hypothesis)[registry.BASE_COST_KEY])
    sessions = tuple(rebalance_sessions(start_session, end_session, cadence))
    equity_rows = conn.execute(
        "SELECT session, equity FROM trial_equity "
        "WHERE trial_id = ? AND series = 'strategy' AND cost_per_side_bps = ?",
        [trial_id, base_level],
    ).fetchall()
    equity = {session: float(value) for session, value in equity_rows}
    cost_rows = conn.execute(
        "SELECT session, cost_paid FROM trial_rebalances "
        "WHERE trial_id = ? AND cost_per_side_bps = ?",
        [trial_id, base_level],
    ).fetchall()
    cost_paid = {session: float(value) for session, value in cost_rows}
    return TrialPeriods(
        sessions=sessions,
        equity={session: equity[session] for session in sessions if session in equity},
        cost_paid=cost_paid,
        trial_id=trial_id,
        cadence=cadence,
    )


def _before(session: date, cadence: Cadence) -> date:
    """The last rebalance session at `cadence` strictly before `session` (spec req 15:
    "a closed window is checked through its last completed rebalance session before
    the stop session")."""
    last = session - timedelta(days=1)
    return rebalance_sessions(last - _REBALANCE_SEARCH, last, cadence)[-1]


def _slippage_for_report(
    conn: duckdb.DuckDBPyConnection, window_id: int
) -> tuple[Slippage | None, str | None]:
    """The report's slippage summary, or `(None, reason)` when the computation
    raises (#1741). A missing bar, a session that is not a trading session, or any
    other slip failure is a diagnostic, never the `paper_reports` row's price:
    only the `window_slippage` call is wrapped, so a bug in the comparisons above
    still raises. `reason` names the exception's type, not just its message."""
    now = utc_now()
    try:
        return window_slippage(conn, window_id, now), None
    except Exception as exc:  # a slippage diagnostic never blocks the report row
        message = str(exc)
        return None, f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def report(settings: Settings, connect: Connect, book_id: str | None = None) -> Report:
    """`paper report --book <book>` (spec req 10; ADR 0017 B.7): opens a
    `kind=tracking` trial over `[T_0, last completed T]` on the real store with
    the frozen parameters of the hypothesis of **the book's** latest window
    (`run.run_hypothesis`, `store_path=settings.store.path`), runs both
    comparisons against that window's journal and appends a `paper_reports` row
    naming that window. `book_id` defaults to `paper.book_id` (the spec's
    `--book` default; `ValueError` outside the token grammar); another book's
    window, hypothesis or journal is never read (`store.journal.latest_window`
    is per book).

    `connect` opens one short-lived read-only connection per step, as
    `StoreProvider`'s does (backtest spec "Interfaces"); the write (appending
    `paper_reports`) and the tracking trial's own writes go through `settings`
    directly (`run_hypothesis`, then `store.db.open_for_write`), never held open
    at the same time as a `connect()` read (DuckDB allows one connection mode
    per file per process). Raises `ValueError` when no window is open, when the
    frozen `execution.fill_price` is missing or invalid (read and validated up
    front, before the tracking trial runs, so a bad freeze fails fast rather
    than after paying for a trial run; quant-auditor finding on PR #525; `paper
    start` writes it since #526, so only a window started earlier lacks it), or
    when the tracking trial does not finish `ok`. Raises `NothingToCompareYet`, with
    nothing written, when fewer than three rebalance sessions fall in `[T_0, last
    completed T]` (#1923, #2468): the engine needs two period returns, so three, and a refused or
    failed trial row is noise in the registry.

    "Last completed T" is capped strictly before the window's stop session
    (req 15), when it has one: a stopped window's `last completed T` is never
    one paper could still have rebalanced at, so a session at or after the
    stop is never asked of the tracking trial (quant-auditor finding on PR
    #525 — this also keeps `compare_targets` from ever being asked about a
    session the window stopped before planning).
    """
    book = resolve_book(settings, book_id)
    with connect() as conn:
        window = store_journal.latest_window(conn, book)
        if window is None:
            raise ValueError(f"no paper window exists for book {book!r}")
        if window.window_id is None:
            raise ValueError("the window has no window_id")
        window_id = window.window_id
        fill_price_key = _frozen_fill_price(window)
        hypothesis = registry.get_hypothesis_by_id(conn, window.hypothesis_id)
        cadence = window_cadence(conn, window)
        t0 = window.first_rebalance_session
        last_t = _last_completed_rebalance_session(utc_now(), cadence)
        stop_session = _stop_session_of(store_journal.window_stops_for(conn, window_id))
        while stop_session is not None and last_t >= stop_session:
            last_t = _before(last_t, cadence)
        mark_rows = store_journal.positions_daily_for(conn, window_id)
        marked = {m.session for m in mark_rows}

    #: The window ends at the last rebalance session the book has marks for (#2448):
    #: a session the kill switch halted has none, and asking the comparison for its
    #: equity would raise after the trial opened. Reported, never silent.
    completed_t = last_t
    last_marked = max(marked) if marked else None
    while last_t >= t0 and (last_marked is None or last_t > last_marked):
        last_t = _before(last_t, cadence)
    window_note: str | None = None
    if last_t != completed_t:
        window_note = (
            f"report ends at {last_t}, not the last completed rebalance {completed_t}: "
            f"the book has no marks after {last_marked} (halted or not yet marked)"
        )

    if last_t < t0 or len(rebalance_sessions(t0, last_t, cadence)) < _MIN_REBALANCE_SESSIONS:
        raise NothingToCompareYet(
            f"paper report: nothing to compare yet for book {book!r}; a report needs at "
            f"least three rebalances (two period returns) and the first is {t0} "
            f"(last marked rebalance: {last_t})"
        )

    missing = [t for t in rebalance_sessions(t0, last_t, cadence) if t not in marked]
    if missing:
        raise MarksMissing(
            f"paper report: no marks for rebalance session(s) {', '.join(map(str, missing))} "
            f"of book {book!r}; nothing was written"
        )
    for t in rebalance_sessions(t0, last_t, cadence):
        try:
            equity_at(mark_rows, t)
        except UnreadableMarkError as exc:
            raise MarksMissing(
                f"paper report: the mark for rebalance session {t} of book {book!r} "
                f"cannot be read ({exc}); nothing was written"
            ) from exc

    outcome = run_hypothesis(
        hypothesis.slug,
        t0,
        last_t,
        Flags(),
        synthetic=False,
        store_path=settings.store.path,
        run_by="paper_report",
        kind="tracking",
    )
    if outcome.status != "ok":
        raise ValueError(f"tracking trial {outcome.trial_id} did not run ({outcome.status})")

    with connect() as conn:
        trial = _trial_periods(conn, outcome.trial_id, cadence)
        journal = _journal_for(conn, window_id)
        actions = conn.execute("SELECT * FROM corporate_actions").pl()
        prices = _price_of(conn, fill_price_key)
        comparison = compare_periods(window, trial, journal, actions, prices, stop_session)
        targets = compare_targets(window, trial, journal, conn)
        fidelity = economic_fidelity(
            comparison,
            max_gap_bps=settings.paper.fidelity_max_gap_bps,
            min_periods=settings.paper.fidelity_min_periods,
        )
        fill_slippage, slippage_note = _slippage_for_report(conn, window_id)

    now = utc_now()
    paper_report_row = PaperReportRow(
        window_id=window_id,
        trial_id=outcome.trial_id,
        through_session=last_t,
        run_at=now,
        known_at=now,
        ingested_at=now,
    )
    with open_for_write(settings) as write_conn:
        store_journal.append(write_conn, paper_report_row)

    return Report(
        comparison=comparison,
        targets=targets,
        paper_report=paper_report_row,
        slippage=fill_slippage,
        slippage_note=slippage_note,
        window_note=window_note,
        fidelity=fidelity,
    )
