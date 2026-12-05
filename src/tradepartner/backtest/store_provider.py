"""The store-backed `DataProvider` (backtest spec req 1, plan T38).

`StoreProvider` answers every `DataProvider` method from the as-of API
(`store.asof`, `store.master`, `store.delistings`, `universe.universe_as_of`,
`gap.survivorship_gap`), passing the trial's **frozen** `Settings` into every
call. One setting still escapes: `tradepartner.calendar` reads `calendar.*`
from the live environment (`get_settings()`), and the calendar bounds feed
the dividend adjustment and the gap's session counts. Until the calendar
takes settings, construction refuses frozen settings whose `calendar`
differs from the live one, so a changed calendar cannot silently change a
run; it fails it instead. It never touches an
adapter: nothing under `backtest/` imports `tradepartner.adapters` (tested).
Reads are restricted to the ids the engine passes (members, holdings and
benchmarks), never the whole store.

**One short-lived read-only connection per step.** A step is one read time
`t` (the engine reads everything for step i at close(T_{i+1})). The first
read at a new `t` closes the previous step's connection and opens a new one
from `connect`; `end_step()` releases the current one early, and `close()`
(or leaving the `with` block) releases the last. So a long run never holds
the store between steps. If a writer (the ingest job) holds the lock when a
step opens, the open is retried until `store.lock_retry_seconds` of the
frozen settings has passed, so a write between steps delays the next step
instead of failing it. The step's universe is built once on its connection
and shared by `universe(t)` and the gap's side categories (#1305); it ends
with the step.

**The handle.** Construction takes a `TrialHandle` (a plain id is refused:
ADR 0005, no id, no run) and checks it once against `registry_connect`
(default `connect`, with the same lock retry): the handle's `trials` row
must be in that store and have no result row yet. T40
passes a truncated data store as `connect` and the untruncated fixture
store as `registry_connect`.

**Duplicate dividends (#3015).** Every dividend-including `adjusted_prices` read and
every `dropped_dividends` read passes the packaged reviewed list
(`store.dividend_reviews.reviewed_groups`, read once at construction) as
`dividend_reviews`, so a payment the vendor stored twice is never summed twice whether
or not `health` ran first: a listed `duplicate` not yet repaired applies once, and an
equal-amount group the list does not explain, on a name the read asks for, is left
unapplied and reported by `dropped_dividends` as `unexplained_duplicate`, which the
engine counts in the trial's `n_dropped_dividends` like any other dropped dividend
(per record, so a held unexplained pair adds 2).

**Frames** are the as-of functions' own frames, read with `traded_only=True`
(#787): a zero-volume bar is missing, not a price, so it can be neither a
fill, a mark nor a signal anchor. Two reads have no
single as-of function and are built from `store.asof` reads:

- `late_dividends(t_prev, t, ids)`: dividend keys known at `t` but not at
  `t_prev`, with an ex-date on or before `t_prev`'s session, at their latest
  revision as of `t` (`security_id`, `ex_date`, `ratio_or_amount`,
  `known_at`). A revision of a dividend already known at `t_prev` is not late.
- `late_splits(t_prev, t, ids)` (#3096): per `(security_id, ex_date)` with an
  ex-date on or before `t_prev`'s session, the live split factor at `t` over the
  one at `t_prev` (`universe._split_factors` on each side, the list the marking
  frame applies), kept when it is not 1: a split first known late, or one a
  re-date or cancellation moved off that ex-date. A predecessor's splits at
  `t_prev` are keyed by the successor known at `t`.
- `late_spin_offs(t_prev, t, ids)`: the same rule for `spinoff` rows, selected
  and reported by their **parent** (`source_action_id`, #1894 item 2), so a
  `spinoff` whose `known_at` lands after the rebalance that owned its ex-date
  is counted late (T211e).
- `static_listing_count(t, ids)`: ids whose current listing at `t`'s session
  (latest `valid_from` on or before it, among rows known at `t`) is a
  `snapshot_static` row.

`benchmark_ids(t, through)` maps each frozen `benchmarks` name (`SPY`,
`MTUM`) to its security **by symbol** (#840, owner decision 2026-10-04):
`store.benchmarks.benchmark_security_ids` over `[session(t), through]`,
not through the point-in-time listing gate, and refusing a missing,
ambiguous or reused symbol by name. The bars stay point-in-time: they are
read like any others, through `adjusted_prices` and `raw_prices` at `t`.

`statement_facts(t, ids)` is `store.asof.statement_facts_as_of` kept to
`STATEMENT_FACT_NAMES` (the `profitability` family's two names), and
`sics(t, ids)` is `store.classify.classifications_as_of`'s `sic` per id
(`None` for an id with no row known at `t`, or no SIC). Both read through
the step's connection like every other method (backtest spec amendment
#720, plan T85c).

`rates(t, series)` is `store.asof.rates_as_of(conn, t, series)` on the step's connection
(backtest spec amendment #1498, plan T170b): rows with `known_at <= t`, latest revision
per observation date, unchanged.

The exit-evidence reads (spec amendment #2670, plan T328b), each read once per run
at the data cutoff and only under a delisting failure-return policy other than
`none`: `delisting_reasons(t, ids)` is
`store.delisting_reasons.delisting_reasons_as_of` kept to its
`DELISTING_REASON_COLUMNS`; `merger_exits(t, ids)` is `store.asof.mergers_as_of`
kept to rows whose acquiree is in `ids`, left-joined to the acquirer's raw
`prices_as_of(traded_only=True)` bar on `effective_date` (null when that bar is
absent: no earlier-close fallback, and a zero-volume bar is missing, as above). An
acquirer that is a chained predecessor in a chain known at `t` is read under its
successor's id, where `prices_as_of` keys its bars (#821, #2949);
`acquirer_security_id` stays the stored id, and a chain known only after `t` is not
followed.

`turnover_inputs(t, ids, sessions_from)` (backtest spec amendment #1358,
plan T165b) is three reads on the step's connection with the frozen
`Settings`: `prices_as_of(traded_only=True)` kept to `[sessions_from,
session(t)]` (after the as-of read, so the latest revision is chosen as in
an unbounded read), `universe.shares_as_of`'s raw picks, and the splits
`universe._split_factors` takes from `live_actions_as_of`, the same split
list rule 7's age and the gap read.

A security's **current listing** is the one with the latest `valid_from` on
or before `t`'s session; between two rows with the same `valid_from` the
first in `listings_as_of` order wins, the same rule `universe_as_of` uses,
so the static count agrees with the universe.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack
from datetime import date, datetime
from types import TracebackType
from typing import Any, Final, Self
from zoneinfo import ZoneInfo

import duckdb
import polars as pl

from tradepartner import gap as gap_module
from tradepartner.backtest.delisting_value import merger_exit_frame
from tradepartner.backtest.provider import (
    DELISTING_REASON_COLUMNS,
    LATE_SPLIT_COLUMNS,
    STATEMENT_FACT_NAMES,
    TURNOVER_BAR_COLUMNS,
    GapReading,
    TurnoverInputs,
    check_sessions_from,
    check_t,
)
from tradepartner.calendar import last_completed_session
from tradepartner.config import Settings, get_settings
from tradepartner.store import registry
from tradepartner.store.asof import (
    _ACTION_IDENTITY_PARTITION,
    ForkedChainError,
    _chains_registered,
    _latest_as_of,
    adjusted_prices_as_of,
    dropped_dividends_as_of,
    listings_as_of,
    live_actions_as_of,
    live_chains,
    marking_changed_ids_as_of,
    prices_as_of,
    rates_as_of,
    statement_facts_as_of,
    symbol_changes_as_of,
    unvalued_spin_offs_as_of,
)
from tradepartner.store.asof import (
    refuse_forked_chains as refuse_forks_at,
)
from tradepartner.store.benchmarks import benchmark_security_ids
from tradepartner.store.classify import classifications_as_of
from tradepartner.store.db import StoreLockedError
from tradepartner.store.delisting_reasons import delisting_reasons_as_of
from tradepartner.store.delistings import DELISTED, listing_ends_as_of
from tradepartner.store.dividend_reviews import reviewed_groups
from tradepartner.store.jump_guard import flagged_days_as_of, jump_name_months
from tradepartner.universe import Universe, _split_factors, shares_as_of, universe_as_of

Connect = Callable[[], AbstractContextManager[duckdb.DuckDBPyConnection]]

#: The exchange clock a selection stamp is dated on (listing `valid_from` is an NYSE date).
_NEW_YORK: Final = ZoneInfo("America/New_York")
_ACTION_KEY: Final = ("security_id", "action_type", "ex_date")
_LATE_COLUMNS: Final = ("security_id", "ex_date", "ratio_or_amount", "known_at")
#: `late_splits`' frame (`LATE_SPLIT_COLUMNS`, #3096).
_LATE_SPLIT_SCHEMA: Final = dict(
    zip(LATE_SPLIT_COLUMNS, (pl.Utf8, pl.Date, pl.Float64), strict=True)
)
#: Two split factors this close are one: `r1 * r2 / r1 / r2` on one ex-date is 1 up to
#: rounding, never a re-base.
_SAME_FACTOR: Final = 1e-12


def _rekeyed_splits(
    actions: pl.DataFrame, successor: Mapping[str, str], session: date
) -> list[tuple[tuple[str, date], float]]:
    """`((security_id, ex_date), ratio)` of the live splits in `actions` with an ex-date
    on or before `session`, each re-keyed to its successor, one per action identity
    (#108: the source's id, else the ex-date): when a predecessor and its successor
    both carry one identity, the successor's own row is kept, the rule
    `live_actions_as_of` applies under a chain (#821)."""
    kept: dict[tuple[str, str, date | None], tuple[bool, date, float]] = {}
    for row in actions.iter_rows(named=True):
        if row["action_type"] != "split" or row["ex_date"] > session:
            continue
        sid = row["security_id"]
        key = successor.get(sid, sid)
        source_id = row["source_action_id"] or ""
        identity = (key, source_id, None if source_id else row["ex_date"])
        own = key == sid
        if identity not in kept or (own and not kept[identity][0]):
            kept[identity] = (own, row["ex_date"], row["ratio_or_amount"])
    return [((key, ex_date), ratio) for (key, _, _), (_, ex_date, ratio) in kept.items()]


def _successors(chains: Sequence[tuple[str, str]]) -> dict[str, str]:
    """Each chained predecessor's last live successor, stopping before a cycle."""
    step: dict[str, str] = {}
    for pred, succ in chains:
        if pred in step and step[pred] != succ:
            raise ForkedChainError(f"{pred}: more than one live successor chain")
        step[pred] = succ
    out: dict[str, str] = {}
    for pred in step:
        seen, current = {pred}, step[pred]
        while current in step and step[current] not in seen:
            seen.add(current)
            current = step[current]
        out[pred] = current
    return out


#: `late_spin_offs`'s frame while it is read: the child in `security_id` (the action's
#: own key), the parent re-keyed, so the two children of one parent on one ex-date stay
#: two rows and a late second one is not swallowed by the first.
_LATE_SPIN_OFF_SCHEMA: Final[dict[str, Any]] = {
    "child": pl.Utf8,
    "security_id": pl.Utf8,
    "ex_date": pl.Date,
    "ratio_or_amount": pl.Float64,
    "known_at": pl.Datetime("us", "UTC"),
}
_RETRY_POLL_SECONDS: Final = 0.25


def _latest_spin_offs(
    conn: duckdb.DuckDBPyConnection, at: datetime, parents: Sequence[str]
) -> pl.DataFrame:
    """The latest-revision `spinoff` rows as of `at` whose **parent** is in `parents`, one
    row per action identity, the child kept in `child` and the parent re-keyed into
    `security_id` (spec amendment #1894, item 2: a `spinoff` row's `security_id` is the
    child, its parent is in `source_action_id`). Rows are keyed by
    `_ACTION_IDENTITY_PARTITION` and a cancelled revision is dropped, exactly as
    `adjusted_prices_as_of` reads the table, so a re-dated or cancelled row cannot count
    twice; the two children of one parent on one ex-date are two rows. `parents` empty
    selects nothing, as `_security_filter` gives."""
    if not parents:
        return pl.DataFrame(schema=_LATE_SPIN_OFF_SCHEMA)
    return conn.execute(
        f"""
        SELECT security_id AS child, source_action_id AS security_id, ex_date,
               ratio_or_amount, known_at
        FROM (
            SELECT *, ROW_NUMBER() OVER (
                PARTITION BY {_ACTION_IDENTITY_PARTITION} ORDER BY known_at DESC
            ) AS _rn
            FROM corporate_actions
            WHERE known_at <= ? AND action_type = 'spinoff'
              AND source_action_id IN (SELECT unnest(?))
        )
        WHERE _rn = 1 AND NOT cancelled
        ORDER BY security_id, ex_date, child
        """,
        [at, list(parents)],
    ).pl()


def _ids(ids: Sequence[str]) -> list[str]:
    if isinstance(ids, str) or not isinstance(ids, Sequence):
        raise TypeError(f"ids must be a sequence of security_id strings, got {ids!r}")
    return list(ids)


def resolve_tickers_as_of(
    conn: duckdb.DuckDBPyConnection, t: datetime, tickers: Sequence[str], settings: Settings
) -> dict[str, str]:
    """The security id bearing each ticker as of `t` (#3912 item 1), from facts known
    at `t` only: each security's ticker is its latest listing with `valid_from` on or
    before `t`'s New York date, replaced by a later known rename (`symbol_changes`,
    process date on or before that date). A ticker borne by no security, by more than
    one, or by a security whose current ticker is itself ambiguous is left out: the
    caller reports it unresolved, never a guess. A security whose current listing
    rows all ended (delisted, `listing_ends_as_of` known at `t`) before that date no
    longer bears its ticker, so a ticker reused by a new listing resolves to the new
    holder. A rename on the stamp's own date applies from that date (announced before
    the open). Note `symbol_changes` starts 2020-06, so an earlier rename is seen only
    through a new listing row."""
    t = check_t(t)
    day = t.astimezone(_NEW_YORK).date()
    listings = listing_ends_as_of(conn, t, settings)
    changes = symbol_changes_as_of(conn, t)
    current: dict[str, tuple[date, set[str]]] = {}
    live: dict[str, tuple[date, bool]] = {}
    for sid, ticker, valid_from, status, end in listings.select(
        "security_id", "ticker", "valid_from", "status", "end_session"
    ).iter_rows():
        if valid_from > day:
            continue
        open_row = not (status == DELISTED and end is not None and end < day)
        if sid not in current or valid_from > current[sid][0]:
            current[sid] = (valid_from, {ticker})
            live[sid] = (valid_from, open_row)
        elif valid_from == current[sid][0]:
            current[sid][1].add(ticker)
            live[sid] = (valid_from, live[sid][1] or open_row)
    for sid in [sid for sid, (_, is_open) in live.items() if not is_open]:
        del current[sid]
    for sid, new, process_date in changes.select(
        "security_id", "new_symbol", "process_date"
    ).iter_rows():
        if sid not in current or process_date > day:
            continue
        if process_date > current[sid][0]:
            current[sid] = (process_date, {new})
        elif process_date == current[sid][0]:
            current[sid][1].add(new)
    matches: dict[str, set[str]] = {ticker: set() for ticker in tickers}
    for sid, (_, symbols) in current.items():
        if len(symbols) != 1:
            continue
        ticker = next(iter(symbols))
        if ticker in matches:
            matches[ticker].add(sid)
    return {ticker: next(iter(ids)) for ticker, ids in matches.items() if len(ids) == 1}


_log = logging.getLogger(__name__)


class StoreProvider:
    """A `DataProvider` over the store; see the module docstring."""

    def __init__(
        self,
        connect: Connect,
        handle: registry.TrialHandle,
        frozen_settings: Settings,
        registry_connect: Connect | None = None,
        *,
        refuse_forked_chains: bool = False,
        jump_guard: bool = False,
    ) -> None:
        if not isinstance(handle, registry.TrialHandle):
            raise TypeError(
                f"a StoreProvider needs a TrialHandle from registry.open_trial, got {handle!r}"
            )
        live_calendar = get_settings().calendar
        if frozen_settings.calendar != live_calendar:
            raise ValueError(
                f"the live calendar settings ({live_calendar!r}) differ from the trial's frozen "
                f"ones ({frozen_settings.calendar!r}); tradepartner.calendar reads the live "
                "ones, so this run would not use its frozen calendar"
            )
        self._connect = connect
        #: A backtest run refuses a read through a forked chain (#3323); paper
        #: planning keeps its own per-name handling and leaves this off.
        self._refuse_forks = refuse_forked_chains
        #: Research runs only (#4169): the backtest entry points pass True; paper planning
        #: and live reads leave it off, so a running book's reads are unchanged.
        self._jump_guard = jump_guard
        self.handle = handle
        self.settings = frozen_settings
        self._dividend_reviews = reviewed_groups()
        stack, conn = self._open(registry_connect or connect)
        with stack:
            registry._check_open(conn, handle)
        self._step: ExitStack | None = None
        self._step_t: datetime | None = None
        self._conn: duckdb.DuckDBPyConnection | None = None
        self._universe: Universe | None = None
        self._jump_seen: set[tuple[str, date]] = set()
        self._jump_bare: set[tuple[str, date]] = set()

    # --- connections ---------------------------------------------------------

    def _open(self, connect: Connect | None = None) -> tuple[ExitStack, duckdb.DuckDBPyConnection]:
        """A connection from `connect` (default the step factory), retried
        while a writer holds the lock, up to `store.lock_retry_seconds`."""
        factory = connect or self._connect
        deadline = time.monotonic() + self.settings.store.lock_retry_seconds
        while True:
            stack = ExitStack()
            try:
                return stack, stack.enter_context(factory())
            except StoreLockedError:
                stack.close()
                if time.monotonic() >= deadline:
                    raise
                time.sleep(_RETRY_POLL_SECONDS)

    def _at(self, t: datetime) -> duckdb.DuckDBPyConnection:
        """The connection of the step reading at `t`, opening it if `t` is new."""
        if self._conn is None or self._step_t != t:
            self.end_step()
            self._step, self._conn = self._open()
            self._step_t = t
        return self._conn

    def end_step(self) -> None:
        """Close the current step's connection (if any); the next read opens one."""
        step, self._step, self._conn, self._step_t = self._step, None, None, None
        self._universe = None
        if step is not None:
            step.close()

    def jump_months(
        self, t: datetime, ids: Sequence[str], sessions_from: date | None = None
    ) -> pl.DataFrame:
        """The flagged name-months (#4169) of `ids` from raw bars and splits known at `t`:
        `security_id`, `month`. Empty when `jump_guard.enabled` is off. Each distinct
        name-month seen is counted for the run (`jump_months_seen`, logged at close)."""
        t, wanted = check_t(t), _ids(ids)
        if not self._jump_guard:  # paper planning and live reads: never guarded (#4169)
            return pl.DataFrame(
                schema={"security_id": pl.Utf8, "month": pl.Date, "session": pl.Date}
            )
        raw = prices_as_of(
            self._at(t), t, wanted, traded_only=True, sessions_from=sessions_from
        ).select("security_id", "session", "close")
        days = flagged_days_as_of(self._at(t), t, raw, self.settings.jump_guard, wanted)
        self._jump_bare.update(
            (sid, day)
            for sid, day in days.filter(pl.col("basis") == "no_shares")
            .select("security_id", "session")
            .iter_rows()
        )
        months = jump_name_months(days)
        self._jump_seen.update(months.iter_rows())
        # `session` (the month's end) lets a shared read bound it like a price frame
        return months.with_columns(pl.col("month").dt.month_end().alias("session"))

    @property
    def jump_months_seen(self) -> int:
        """Distinct flagged name-months this run's signal reads met so far."""
        return len(self._jump_seen)

    def close(self) -> None:
        """Release the store: the same as `end_step`."""
        if self._jump_seen:
            _log.info(
                "jump guard: %d name-months met by the signal reads; %d flagged days rest on "
                "the bare integer-ratio rule (no share count on both sides)",
                len(self._jump_seen),
                len(self._jump_bare),
            )
        self.end_step()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    # --- DataProvider ------------------------------------------------------------

    def universe(self, t: datetime) -> Universe:
        t = check_t(t)
        universe = self._step_universe(t)
        self._refuse_forks_at(t, universe.members["security_id"].to_list())
        return universe

    def resolve_tickers(self, t: datetime, tickers: Sequence[str]) -> Mapping[str, str]:
        """`resolve_tickers_as_of` at `t` (a selection list's `known_at`). Reads on the
        open step's connection when `t` is not after the step's time (every read filters
        `known_at <= t`, so the step's later read limit adds nothing); otherwise opens
        a step at `t`."""
        t = check_t(t)
        step_t = self._step_t
        conn = self._conn if self._conn is not None and step_t is not None and t <= step_t else None
        return resolve_tickers_as_of(
            conn if conn is not None else self._at(t), t, tickers, self.settings
        )

    def _refuse_forks_at(self, t: datetime, ids: Sequence[str]) -> None:
        """`ForkedChainError` for a forked chain among `ids` when this provider was
        opened to refuse them (a backtest run, #3323)."""
        if self._refuse_forks:
            refuse_forks_at(self._at(t), t, ids)

    def chains(self, t: datetime) -> tuple[tuple[str, str], ...]:
        """The live successor chains known at `t` (#821, T187b): the
        `(predecessor_id, successor_id)` pairs the engine renames its books
        through before building the step's marking ids."""
        t = check_t(t)
        return live_chains(self._at(t), t)

    def adjusted_prices(
        self,
        t: datetime,
        ids: Sequence[str],
        include_dividends: bool,
        *,
        sessions_from: date | None = None,
    ) -> pl.DataFrame:
        t, wanted = check_t(t), _ids(ids)
        self._refuse_forks_at(t, wanted)
        return adjusted_prices_as_of(
            self._at(t),
            t,
            wanted,
            include_dividends=include_dividends,
            # The frozen opt-in (spec amendment #1894, item 3): every dividend-including
            # read the engine makes carries the trial's `adjust.apply_spin_offs`, the
            # signal reads and the marking reads alike. A spin-off needs dividends.
            include_spin_offs=include_dividends and self.settings.adjust.apply_spin_offs,
            settings=self.settings,
            traded_only=True,
            sessions_from=sessions_from,
            dividend_reviews=self._dividend_reviews if include_dividends else None,
        )

    def marking_changed_ids(
        self, previous_t: datetime, t: datetime, ids: Sequence[str]
    ) -> tuple[str, ...]:
        """Invalidate incremental marks from the step's own as-of connection."""
        previous_t, t = check_t(previous_t), check_t(t)
        return marking_changed_ids_as_of(self._at(t), previous_t, t, _ids(ids))

    def raw_prices(
        self, t: datetime, ids: Sequence[str], sessions_from: date | None = None
    ) -> pl.DataFrame:
        t, wanted = check_t(t), _ids(ids)
        self._refuse_forks_at(t, wanted)
        return prices_as_of(self._at(t), t, wanted, traded_only=True, sessions_from=sessions_from)

    def listing_ends(self, t: datetime, ids: Sequence[str]) -> pl.DataFrame:
        t, wanted = check_t(t), _ids(ids)
        return listing_ends_as_of(self._at(t), t, self.settings, wanted)

    def benchmark_ids(self, t: datetime, through: date | None = None) -> Mapping[str, str]:
        t = check_t(t)
        return benchmark_security_ids(
            self._at(t), self.settings.benchmarks, start=last_completed_session(t), through=through
        )

    def survivorship_gap(self, t: datetime) -> GapReading:
        t = check_t(t)
        universe = self._step_universe(t)  # opens the step's connection at `t`
        conn = self._at(t)
        reading = gap_module.survivorship_gap(conn, t, self.settings, universe=universe)
        return GapReading(count_share=reading.count_share, size_share=reading.size_share)

    def dropped_dividends(self, t: datetime, ids: Sequence[str]) -> pl.DataFrame:
        t, wanted = check_t(t), _ids(ids)
        return dropped_dividends_as_of(
            self._at(t), t, wanted, settings=self.settings, dividend_reviews=self._dividend_reviews
        )

    def late_dividends(self, t_prev: datetime, t: datetime, ids: Sequence[str]) -> pl.DataFrame:
        t, t_prev, wanted = check_t(t), check_t(t_prev, name="t_prev"), _ids(ids)
        if t_prev >= t:
            raise ValueError(f"t_prev {t_prev.isoformat()} is not before t {t.isoformat()}")
        conn = self._at(t)
        prev_session = last_completed_session(t_prev)

        def dividends(at: datetime) -> pl.DataFrame:
            with _chains_registered(conn, at) as chains:
                actions = _latest_as_of(
                    conn, "corporate_actions", _ACTION_KEY, at, wanted, chains=chains
                )
            return actions.filter(pl.col("action_type") == "dividend")

        known_before = dividends(t_prev).select("security_id", "ex_date")
        late = (
            dividends(t)
            .join(known_before, on=["security_id", "ex_date"], how="anti")
            .filter(pl.col("ex_date") <= prev_session)
        )
        return late.select(_LATE_COLUMNS).sort("security_id", "ex_date")

    def late_splits(self, t_prev: datetime, t: datetime, ids: Sequence[str]) -> pl.DataFrame:
        """The split factors on ex-dates at or before `t_prev`'s session that `t` knows
        differently from `t_prev` (#3096), each side `universe._split_factors`' live
        splits (latest revision per identity, a cancelled one dropped, #108), the list
        the marking frame's adjustment applies. A predecessor's splits read at `t_prev`
        are keyed by its successor in the chains known at `t` (#821), as `t`'s read
        keys them, one row per action identity with the successor's own row winning a
        shared one (`_rekeyed_splits`), so a chain first known in the window moves no
        factor, even for a split the vendor stored on both ids."""
        t, t_prev, wanted = check_t(t), check_t(t_prev, name="t_prev"), _ids(ids)
        if t_prev >= t:
            raise ValueError(f"t_prev {t_prev.isoformat()} is not before t {t.isoformat()}")
        conn = self._at(t)
        prev_session = last_completed_session(t_prev)
        asked = set(wanted)
        chains = live_chains(conn, t)
        relevant = set(asked)
        while True:
            predecessors = {pred for pred, succ in chains if succ in relevant}
            if predecessors <= relevant:
                break
            relevant.update(predecessors)
        self._refuse_forks_at(t, sorted(relevant))
        successor = _successors([(pred, succ) for pred, succ in chains if pred in relevant])
        before_ids = sorted(asked | {pred for pred, succ in successor.items() if succ in asked})
        factors: dict[tuple[str, date], float] = {}
        for sid, splits in _split_factors(conn, t, wanted, prev_session).items():
            for ex_date, ratio in splits:
                factors[(sid, ex_date)] = factors.get((sid, ex_date), 1.0) * ratio
        for (sid, ex_date), ratio in _rekeyed_splits(
            live_actions_as_of(conn, t_prev, before_ids), successor, prev_session
        ):
            factors[(sid, ex_date)] = factors.get((sid, ex_date), 1.0) / ratio
        rows = [
            (sid, ex_date, factor)
            for (sid, ex_date), factor in sorted(factors.items())
            if sid in asked and not math.isclose(factor, 1.0, rel_tol=_SAME_FACTOR, abs_tol=0.0)
        ]
        return pl.DataFrame(rows, schema=_LATE_SPLIT_SCHEMA, orient="row")

    def unvalued_spin_offs(self, t: datetime, ids: Sequence[str]) -> pl.DataFrame:
        """`unvalued_spin_offs_as_of` with the parent in `security_id` (it returns
        `parent`), read only under `adjust.apply_spin_offs` (spec amendment #1894,
        item 2; T211e)."""
        t, wanted = check_t(t), _ids(ids)
        frame = unvalued_spin_offs_as_of(self._at(t), t, wanted, settings=self.settings)
        return frame.rename({"parent": "security_id"})

    def late_spin_offs(self, t_prev: datetime, t: datetime, ids: Sequence[str]) -> pl.DataFrame:
        """`spinoff` rows of the parents in `ids` known at `t` but not at `t_prev`, with an
        ex-date on or before `t_prev`'s session (spec amendment #1894, item 4), the same
        rule `late_dividends` applies to dividends; the parent is in `security_id`."""
        t, t_prev, wanted = check_t(t), check_t(t_prev, name="t_prev"), _ids(ids)
        if t_prev >= t:
            raise ValueError(f"t_prev {t_prev.isoformat()} is not before t {t.isoformat()}")
        conn = self._at(t)
        prev_session = last_completed_session(t_prev)
        key = ["child", "security_id", "ex_date"]
        known_before = _latest_spin_offs(conn, t_prev, wanted).select(key)
        late = (
            _latest_spin_offs(conn, t, wanted)
            .join(known_before, on=key, how="anti")
            .filter(pl.col("ex_date") <= prev_session)
        )
        return late.select(_LATE_COLUMNS).sort("security_id", "ex_date")

    def static_listing_count(self, t: datetime, ids: Sequence[str]) -> int:
        t, wanted = check_t(t), _ids(ids)
        current = self._current_listings(self._at(t), t, wanted)
        return sum(1 for row in current.values() if row["provenance"] == "snapshot_static")

    def statement_facts(self, t: datetime, ids: Sequence[str]) -> pl.DataFrame:
        t, wanted = check_t(t), _ids(ids)
        frame = statement_facts_as_of(self._at(t), t, wanted)
        return frame.filter(pl.col("fact_name").is_in(STATEMENT_FACT_NAMES))

    def sics(self, t: datetime, ids: Sequence[str]) -> Mapping[str, int | None]:
        t, wanted = check_t(t), _ids(ids)
        rows = classifications_as_of(self._at(t), t, wanted)
        known: dict[str, int | None] = dict(rows.select("security_id", "sic").iter_rows())
        return {sid: known.get(sid) for sid in wanted}

    def rates(self, t: datetime, series: str) -> pl.DataFrame:
        t = check_t(t)
        return rates_as_of(self._at(t), t, series)

    def delisting_reasons(self, t: datetime, ids: Sequence[str]) -> pl.DataFrame:
        t, wanted = check_t(t), _ids(ids)
        frame = delisting_reasons_as_of(self._at(t), t, wanted)
        return frame.select(DELISTING_REASON_COLUMNS)

    def merger_exits(self, t: datetime, ids: Sequence[str]) -> pl.DataFrame:
        t, wanted = check_t(t), _ids(ids)
        return merger_exit_frame(self._at(t), t, wanted, self._refuse_forks_at)

    def turnover_inputs(
        self, t: datetime, ids: Sequence[str], sessions_from: date
    ) -> TurnoverInputs:
        t, wanted = check_t(t), _ids(ids)
        sessions_from = check_sessions_from(sessions_from)
        conn, session = self._at(t), last_completed_session(t)
        bars = (
            prices_as_of(conn, t, wanted, traded_only=True, sessions_from=sessions_from)
            .filter(pl.col("session").is_between(sessions_from, session))
            .select(TURNOVER_BAR_COLUMNS)
            .sort("security_id", "session")
        )
        shares = shares_as_of(conn, t, wanted, self.settings).shares
        splits = _split_factors(conn, t, wanted, session)
        return TurnoverInputs(
            t=t,
            bars=bars,
            shares={sid: shares[sid] for sid in wanted if sid in shares},
            splits={sid: tuple(sorted(splits[sid])) for sid in wanted if splits.get(sid)},
        )

    # --- helpers --------------------------------------------------------------------

    def _step_universe(self, t: datetime) -> Universe:
        """`universe_as_of` at `t` on the step's connection, built once per step:
        `universe` and the gap's side categories share it (#1305)."""
        conn = self._at(t)  # a new `t` ends the step, and its universe with it
        if self._universe is None:
            self._universe = universe_as_of(conn, t, self.settings)
        return self._universe

    @staticmethod
    def _current_listings(
        conn: duckdb.DuckDBPyConnection, t: datetime, ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        """Each id's listing with the latest `valid_from` on or before `t`'s
        session, among rows known at `t`."""
        session: date = last_completed_session(t)
        current: dict[str, dict[str, Any]] = {}
        for row in listings_as_of(conn, t, ids).iter_rows(named=True):
            if row["valid_from"] > session:
                continue
            seen = current.get(row["security_id"])
            if seen is None or row["valid_from"] > seen["valid_from"]:
                current[row["security_id"]] = row
        return current
