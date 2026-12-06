"""Backfill and resume (spec req 9, open question 2; plan T17).

`backfill(settings, prices=..., filings=..., since=...)` fills the store
from `since` to the expected session (`ingest.expected_session`), source by
source, `edgar` then `alpaca`, halting at the first chunk that is not `ok`:

- **`edgar`** is one chunk over **full history** whatever `since` is: the
  filing index and Forms 25/25-NSE are never limited (spec req 3 and open
  question 2), and the builders need every filing to stamp `known_at`
  right. Shares facts are not limited either: a fact filed before `since`
  can be the latest one known at a T inside the window (universe rule 7).
  It reuses the single-session chunk (`ingest._ingest_filings`).
- **`alpaca`** is one chunk per **calendar month** (`month_windows`), each
  fetching bars and actions for its window. The store is read through a
  short-lived read-only connection, the source is called with no
  connection open, and the write lock is taken only to commit the month:
  another process can use the store between chunks and while a month is
  being fetched. The store is read as of the clock when the month starts,
  and rows are stamped with the clock once its fetch returns. A month is
  stale if the reference symbol lacks a bar on any of its sessions, or if
  more than `ingest.max_missing_share` of the listed benchmark names and
  common names on one of `universe.exchanges` live through the month have
  no bar in it. A common name whose every listing live in the month is
  `snapshot_static` and that has no bar in it is named in the run message
  with its own count, not counted (#784); so is any other name with no bar
  in this month or the previous one (bars already committed), unless it is
  a benchmark or first listed this month, or the store has no bar at all in
  the previous month. The names so reported (dark plus snapshot-only) make
  the month stale when they are more than `ingest.max_dark_share` of the
  listed names (#796).

The EDGAR chunk is fetched with no store connection open (a recording
pass) and committed in one short write transaction.

Each chunk writes one `ingestion_runs` row with mode `backfill`. A month's
`chunk_cursor` is `since=<since>;through=<last day of the window>`, so a
re-run with the same `since` **resumes** the day after the latest `ok`
chunk: a failed month is fetched again, committed months are not. Rows are
written by `ingest`'s rules (only what changes an as-of read), so a
repeated window, or a daily run over a backfilled session, adds nothing.
Resume freezes committed months: a listing a later EDGAR run adds for an
earlier month (a better snapshot match, #35) gets its bars only from a
backfill with a new, earlier `since`, or from `fill_holes`.

**Holes** (#831). `fill_holes(settings, prices=..., since=...)` refetches
the committed months of the backfill for `since` (before `_resume_from`)
where a security the code now counts as fetched in the month
(`_window_names` at the clock, so a corrected listing end or a new listing
row counts) has no bar known at the clock: a stale listing end once kept
the backfill from fetching it (KKR 2018-08..2019-07). A dry run lists
those (security, month) holes and fetches nothing. A real run takes the
months in order, re-reading the holes as of the clock when each starts,
and fetches only that month's holes plus the reference symbol, through the
same chunk as the backfill: the store read before the fetch with no
connection open, the reference-gap and missing-share staleness rules
(over the stored bars and the fetched ones together), rows written by
`ingest`'s rules (a first-seen bar keeps the timing rule's `known_at`, the
fetch's clock is `ingested_at`, an unchanged bar adds nothing, absence is
never a withdrawal) and the month's rows committed in one transaction. Each
month it fetches writes its own `ingestion_runs` row: mode `holes`, cursor
`holes;since=<since>;through=<last day>` (never a resume point for
`backfill`), status `filled` when committed. `filled` is never `ok`, so a
hole fill never counts as a fresh ingest for health, the cockpit or
execution. It halts at the first month that is not `filled`. A re-run reads
the holes again: filled months drop out, a hole the source still cannot
fill is fetched again.

A hole counts only if a fetched bar could land on it (#876): the store's
resolver (`repair.store_resolver` at the clock the holes are read, the
resolver an ingest run builds) holds the id on some session of the month
under a ticker that is an Alpaca symbol (`alpaca_symbol`). The others are
not fetched, and are counted per reason (`UNASSIGNED`, `NOT_ALPACA`): on
the dry run's summary and in each month's run message. A ticker that only
leads to the id (a rename lead, #843) counts, as it does for the bars
(#891).

**Lead gaps** (#891). A month in which a security has stored bars is also
a hole when a rename lead (or, #974, a first-span lead;
`ListingResolver.lead`, under an Alpaca symbol) assigns the security a
session of it with no bar known at the clock and none later on a session
the lead assigns it: the gap from the old symbol's last bar to the first
cover page naming the new one starts or ends inside a month (FB -> META,
June and July 2022). A missing session the old symbol traded after (a halt
inside the lead window) is no rename gap: the new symbol has no bar there
to fill it. The whole month is refetched like any hole, with the old and
the new symbol (`symbols`); `parse_bars` takes a new-symbol row only where
the security has no row of its own that session, and `ingest`'s rules add
nothing for an unchanged stored bar, so no session is stored twice and
each bar keeps its session-close `known_at`. A gap with no lead (a session
after the cover page) is no hole, as before. `securities` limits the holes
to the named ids (a targeted refetch, the cursor, status and halt rules
unchanged); a named id with no hole to fetch is listed with why
(`NamedSecurity`), never an error. A named fill also reads the months past
the backfill cursor up to the store's last bar known at the clock, as
whole months by the same hole rules (#4102: a live name the resolver gave
to no one has no bar since, and the daily runs leave per-name holes to the
backfill); an unnamed fill reads only their retracted sessions (#3431).

**First-span lead months** (#974). Every month (a backfill or a fill)
reads the store's resolver (`repair.store_resolver`) and fetches, besides
the listed names, every security whose first-span lead assigns it a
session of the month under an Alpaca symbol, before its first
ticker-bearing listing row, when that row passes `_fetched` (an OTC or
skipped-type first span is not fetched). `since` bounds the fetch as for
every month, so the lead reaches the backfill start at most. Such a
security is never in the staleness denominator there: no listing of it
is known in the month. `fill_holes` lists its empty months as holes and
the partial month at the lead's end as a lead gap, either kind of lead
counting (`Hole.rename_gap`). With `alpaca.first_span_lead` off nothing
changes.

**One benchmark** (#840): `backfill_benchmark(settings, prices=...,
symbol=..., since=...)` is the owner's one-off for a configured benchmark
the store lacks (MTUM is in no EDGAR snapshot, so the master never seeds
it). It refuses a symbol outside `benchmarks` and
`index_check.check_only_symbols` (RSP, #1598). If no benchmark security
lists the symbol it seeds one first, from the owner's `BenchmarkSeed`
(cik, name, exchange): `BENCH:<symbol>`, `benchmark = TRUE`, source
`config`, a `snapshot_static` listing from the calendar's first session
and an `etf` classification (rule `benchmark_config`), all stamped at the
clock, like the master's own benchmark rows (`store.classify` builds only
from the master, which never holds this one). It refuses a `since` that
leaves no session to fetch, before writing anything, and it refuses
when another security holds the ticker or `BENCH:<symbol>` is taken.
Then it fetches that one security's bars and actions month by month
from `since` to the expected session, written by `ingest`'s rules (bars
keep their session-close `known_at`; a repeat adds nothing). A month with
any session lacking a bar is stale and halts the run with nothing written
for it. It writes **no** `ingestion_runs` row: an `ok` row is read as a
fresh store by the paper-run and dashboard freshness checks, and this run
refreshes one series only; its outcome is printed instead.
"""

from __future__ import annotations

import re
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import duckdb

from tradepartner.adapters.alpaca_prices import ListingResolver, alpaca_symbol
from tradepartner.adapters.filings import FilingSource
from tradepartner.adapters.prices import ActionType, CorporateAction, PriceSource
from tradepartner.calendar import is_session, next_session
from tradepartner.config import Settings
from tradepartner.ingest import (
    FAILED,
    LOCKED,
    OK,
    SOURCES,
    STALE,
    STATIC,
    IngestResult,
    SourceRun,
    _add_actions,
    _add_rows,
    _bar_row,
    _clean,
    _counted,
    _dark_stale,
    _fetched,
    _ingest_13d_chunk,
    _ingest_filings,
    _may_count,
    _prefetch,
    _read,
    _record_only,
    _Recorded,
    _replay_actions,
    _replay_plan,
    _reported_note,
    _run_source,
    _Stale,
    _staleness,
    _types_known,
    _unwrap,
    _with_frames,
    _write_run,
    expected_session,
)
from tradepartner.repair import _held_tickers, bar_owners, store_resolver
from tradepartner.store.asof import bar_spans, last_bar_session, listings_as_of, session_volumes
from tradepartner.store.benchmarks import (
    BenchmarkIdentityError,
    benchmark_candidates,
    ticker_holders,
)
from tradepartner.store.classify import EQUITY, classifications_as_of, listing_kind
from tradepartner.store.db import StoreLockedError, insert_row, open_for_write, utc_now
from tradepartner.store.delistings import DELISTED, LISTED, TRANSFERRED, listing_ends_as_of
from tradepartner.store.dividend_reviews import REVIEWED_IDENTITIES
from tradepartner.store.master import first_session, securities_as_of
from tradepartner.store.registry import open_release
from tradepartner.store.schema import init_schema
from tradepartner.timeutil import ensure_tz_aware_utc
from tradepartner.universe import alpaca_listed_symbols, listed_on_alpaca, on_list_ids

BACKFILL = "backfill"
#: `fill_holes`' run mode, and the status of a month it committed (never `ok`).
HOLES = "holes"
FILLED = "filled"
#: Why a hole is not fetched (#876): no session of the month on which the
#: resolver assigns the id anything, or only tickers with no Alpaca symbol.
UNASSIGNED = "the resolver assigns it no session"
NOT_ALPACA = "held only under a ticker that is not an Alpaca symbol"
#: Why a named security (`securities`) has no hole to fetch.
UNKNOWN = "unknown id: no listing known"
NO_HOLE = "no hole in a committed month"


def month_windows(start: date, end: date) -> list[tuple[date, date]]:
    """`[start, end]` cut at calendar-month boundaries, dropping windows
    with no XNYS session."""
    windows: list[tuple[date, date]] = []
    first = start
    while first <= end:
        after = date(first.year + first.month // 12, first.month % 12 + 1, 1)
        last = min(after - timedelta(days=1), end)
        if is_session(first) or next_session(first) <= last:
            windows.append((first, last))
        first = after
    return windows


def backfill(
    settings: Settings,
    *,
    prices: PriceSource,
    filings: FilingSource,
    since: date,
    source: str = "all",
    clock: Callable[[], datetime] = utc_now,
) -> IngestResult:
    """Backfill from `since` (see the module docstring); resumes a previous
    backfill with the same `since` after its last committed month."""
    if source not in ("all", *SOURCES):
        raise ValueError(f"source must be 'all' or one of {SOURCES}, got {source!r}")
    if isinstance(since, datetime) or not isinstance(since, date):
        raise TypeError(f"since must be a date, got {since!r}")
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    runs: list[SourceRun] = []
    if source in ("all", "edgar"):
        recorded = _Recorded(filings)
        run = _run_source(
            "edgar",
            lambda conn, run_id: _ingest_filings(conn, settings, recorded, clock, run_id),
            settings,
            now,
            clock,
            f"since={since.isoformat()}",
            dry_run=False,
            mode=BACKFILL,
            prepare=lambda: _prefetch(recorded, settings, dry_run=False),
            after_commit=getattr(_unwrap(filings), "record_failures", None),
        )
        runs.append(run)
        if run.status != OK:
            return IngestResult(tuple(runs))
    if source in ("all", "alpaca"):
        try:
            start = _resume_from(settings, since)
        except StoreLockedError as exc:
            run = SourceRun(
                "alpaca", LOCKED, 0, f"since={since.isoformat()}", _clean(str(exc), settings)
            )
            return IngestResult((*runs, run))
        for window in month_windows(start, expected_session(now, settings)):
            chunk = _price_chunk(settings, prices, since, window, clock)
            if chunk is None:  # only a hole fill skips a month
                continue
            runs.append(chunk)
            if chunk.status != OK:
                break
    if (
        source in ("all", "edgar")
        and settings.events.sec_forms_enabled
        and all(run.status != LOCKED for run in runs)
    ):
        runs.append(
            _ingest_13d_chunk(
                settings,
                filings,
                now,
                clock,
                f"since={since.isoformat()}",
                dry_run=False,
                fenced=recorded.fenced,
            )
        )
    return IngestResult(tuple(runs))


@dataclass(frozen=True)
class Hole:
    """A month in which `security_id` is fetched but the store has no bar,
    or (`rename_gap`, #891) has bars but none on a session a lead assigns
    it: a lead gap, of either kind (a rename lead, #843, or a first-span
    lead, #974, whose partial month at the window's end is one).

    `ticker` is its listing's on the month's last day (else its first);
    `between` is whether it has a stored bar before and after the month;
    `handover` (#1314, rule 8) is a month meeting a rule-8 window of it
    (`ListingResolver.handovers`), refetched with its own `asof` request
    and landed on it (`ListingResolver.fill_resolve`)."""

    security_id: str
    ticker: str | None
    window: tuple[date, date]
    between: bool
    rename_gap: bool = False
    handover: bool = False  # #1314: a month meeting a rule-8 window of it


@dataclass(frozen=True)
class NamedSecurity:
    """A security named to `fill_holes` that it fetched no hole of, and why
    (`UNKNOWN`, `NO_HOLE`, `HALTED`, or its holes not fetched per reason)."""

    security_id: str
    reason: str


@dataclass(frozen=True)
class HoleFill:
    """`fill_holes`' outcome: the holes a dry run found, or the runs of a
    real one (one per month fetched, halted after one not `filled`); the
    holes not fetched, per reason (`UNASSIGNED`, `NOT_ALPACA`); and the
    named securities with no hole fetched."""

    holes: tuple[Hole, ...]
    runs: tuple[SourceRun, ...]
    dry_run: bool
    dropped: tuple[tuple[str, int], ...] = ()
    named: tuple[NamedSecurity, ...] = ()
    spans: int = 0  # #4218: hole spans a named fill listed (dry run) or fetched

    @property
    def exit_code(self) -> int:
        """0 when every month fetched was `filled` (or none was), else 1."""
        return 0 if all(run.status == FILLED for run in self.runs) else 1

    def summary(self) -> str:
        """One line: how many holes, over how many securities and months."""
        securities = {hole.security_id for hole in self.holes}
        months = {hole.window for hole in self.holes}
        between = [hole for hole in self.holes if hole.between]
        gaps = sum(hole.rename_gap for hole in self.holes)
        renamed = f"; {gaps} of them lead gaps in a month with stored bars" if gaps else ""
        return (
            f"{len(self.holes)} holes (security, month) over {len(securities)} securities "
            f"in {len(months)} months; {len(between)} of them between a security's stored "
            f"bars ({len({hole.security_id for hole in between})} securities)"
            f"{renamed}{self.dropped_note()}{self._spans_note()}"
        )

    def _spans_note(self) -> str:
        return f"; {self.spans} hole spans" if self.spans else ""

    def spans_line(self) -> str:
        """`"N hole spans fetched"` for a named fill, else `""` (#4218)."""
        return f"{self.spans} hole spans fetched" if self.spans and not self.dry_run else ""

    def dropped_note(self) -> str:
        """`"; N holes the resolver cannot assign, not fetched (...)"`, the
        count per reason, or `""` when none was dropped."""
        return _dropped_note(dict(self.dropped))

    def lines(self) -> list[str]:
        """One line per security, months grouped into runs of consecutive
        months; those with holes between stored bars first."""
        by_security: dict[str, list[Hole]] = defaultdict(list)
        for hole in self.holes:
            by_security[hole.security_id].append(hole)

        def order(sid: str) -> tuple[int, str]:
            return (-sum(hole.between for hole in by_security[sid]), sid)

        out = []
        for sid in sorted(by_security, key=order):
            holes = sorted(by_security[sid], key=lambda hole: hole.window)
            spans: list[list[date]] = []
            for hole in holes:
                month = hole.window[0].replace(day=1)
                if spans and _next_month(spans[-1][-1]) == month:
                    spans[-1].append(month)
                else:
                    spans.append([month])
            shown = ", ".join(
                _month(span[0]) if len(span) == 1 else f"{_month(span[0])}..{_month(span[-1])}"
                for span in spans
            )
            between = sum(hole.between for hole in holes)
            gaps = sum(hole.rename_gap for hole in holes)
            renamed = f", {gaps} lead gaps" if gaps else ""
            out.append(
                f"  {sid} {holes[0].ticker or '-'}: {shown} ({len(holes)} months, "
                f"{between} between its stored bars{renamed})"
            )
        out.extend(f"  {named.security_id}: not fetched, {named.reason}" for named in self.named)
        return out


HALTED = "not filled: the fill halted first"


_RETRACTED_MARK = "with a retracted session no id holds"
_SPAN_MARK = re.compile(r"span=(\d{4}-\d\d-\d\d)\.\.(\d{4}-\d\d-\d\d)")


def _retracted_note(retr: Collection[str]) -> str:
    return f"; {len(retr)} {_RETRACTED_MARK}" if retr else ""


def _dropped_note(dropped: dict[str, int]) -> str:
    if not dropped:
        return ""
    reasons = ", ".join(f"{n} {reason}" for reason, n in sorted(dropped.items()))
    return f"; {sum(dropped.values())} holes the resolver cannot assign, not fetched ({reasons})"


@dataclass
class _Tally:
    """The securities whose holes a fill listed (dry run) or committed (a
    `filled` month), and the holes it dropped per security and reason."""

    fetched: set[str] = field(default_factory=set)
    dropped: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))

    def add(self, fetched: Collection[str], dropped: dict[str, str]) -> None:
        self.fetched.update(fetched)
        for sid, reason in dropped.items():
            self.dropped[sid][reason] += 1

    def totals(self) -> tuple[tuple[str, int], ...]:
        total: Counter[str] = Counter()
        for reasons in self.dropped.values():
            total.update(reasons)
        return tuple(sorted(total.items()))


def _named(
    only: frozenset[str] | None, known: set[str], tally: _Tally, *, halted: bool
) -> tuple[NamedSecurity, ...]:
    """The named ids `tally` fetched no hole of, each with why."""
    out = []
    for sid in sorted(only or ()):
        if sid in tally.fetched:
            continue
        if sid not in known:
            reason = UNKNOWN
        elif reasons := tally.dropped.get(sid):
            shown = ", ".join(f"{n} {reason}" for reason, n in sorted(reasons.items()))
            reason = f"{sum(reasons.values())} holes not fetched ({shown})"
        else:
            reason = HALTED if halted else NO_HOLE
        out.append(NamedSecurity(sid, reason))
    return tuple(out)


def _month_end(month: date) -> date:
    return _next_month(month) - timedelta(days=1)


def _next_month(month: date) -> date:
    return date(month.year + month.month // 12, month.month % 12 + 1, 1)


def _month(month: date) -> str:
    return month.strftime("%Y-%m")


@dataclass
class _Resolvers:
    """The store's resolver for a hole fill's months (#3234), rebuilt only
    when a month could read a different one: the `store_resolver` at
    `started`, as `_price_chunk` read it, is the one read at an earlier
    `at` of the same day while the store file and its WAL are byte-for-byte
    the same files (no commit since, by this process or another) and no
    stored row of a table with `known_at` became known in between (a row
    stored before the read but known only after it). Its inputs are rows
    filtered on `known_at <= at` and `at`'s day, so those are every way two
    reads can differ. `drop` forgets it after this process writes."""

    settings: Settings
    resolver: ListingResolver | None = None
    at: datetime | None = None
    stamp: tuple[object, ...] | None = None
    builds: int = 0

    def get(self, conn: duckdb.DuckDBPyConnection, at: datetime) -> ListingResolver:
        """The resolver as of `at` over `conn` (a read of the store)."""
        if self.resolver is not None and self._reusable(conn, at):
            return self.resolver
        self.stamp = _store_stamp(self.settings)  # before the read: a later write rebuilds
        self.resolver = store_resolver(conn, at, self.settings)
        self.at = at
        self.builds += 1
        return self.resolver

    def drop(self) -> None:
        """Forget the resolver: the next `get` builds one."""
        self.resolver = None

    def _reusable(self, conn: duckdb.DuckDBPyConnection, at: datetime) -> bool:
        if self.at is None or at < self.at or at.date() != self.at.date():
            return False
        if _store_stamp(self.settings) != self.stamp:
            return False
        return not _known_between(conn, self.at, at)


def _store_stamp(settings: Settings) -> tuple[object, ...]:
    """The store file's and its WAL's identity, size and change times: any
    commit changes one of them."""
    out: list[object] = []
    for path in (Path(settings.store.path), Path(f"{settings.store.path}.wal")):
        try:
            st = path.stat()
        except FileNotFoundError:
            out.append(None)
            continue
        out.append((st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    return tuple(out)


def _known_between(conn: duckdb.DuckDBPyConnection, after: datetime, through: datetime) -> bool:
    """True when a row of any store table with a `known_at` column has
    `after < known_at <= through`."""
    tables = [
        str(row[0])
        for row in conn.execute(
            "SELECT DISTINCT c.table_name FROM duckdb_columns() c "
            "JOIN duckdb_tables() t ON t.table_name = c.table_name "
            "AND t.schema_name = c.schema_name "
            "WHERE c.column_name = 'known_at' AND c.schema_name = 'main' ORDER BY 1"
        ).fetchall()
    ]
    for table in tables:
        quoted = '"' + table.replace('"', '""') + '"'
        hit = conn.execute(
            f"SELECT 1 FROM {quoted} WHERE known_at > ? AND known_at <= ? LIMIT 1",
            [after, through],
        ).fetchone()
        if hit is not None:
            return True
    return False


def fill_holes(
    settings: Settings,
    *,
    prices: PriceSource,
    since: date,
    clock: Callable[[], datetime] = utc_now,
    dry_run: bool = False,
    securities: Collection[str] | None = None,
    progress: Callable[[str], None] | None = None,
) -> HoleFill:
    """Refetch the holes in the committed months of the backfill for
    `since` (the module docstring's **Holes**), only those of `securities`
    when given; with `dry_run`, list them and fetch nothing. A real fill
    hands `progress` one line per month as it ends (#3234)."""
    if isinstance(since, datetime) or not isinstance(since, date):
        raise TypeError(f"since must be a date, got {since!r}")
    if isinstance(securities, str):
        raise TypeError("securities must be a collection of ids, not one string")
    only = None if securities is None else frozenset(securities)
    if only is not None and not only:
        raise ValueError("securities, when given, must name at least one id")
    cursor = f"{HOLES};since={since.isoformat()}"
    try:
        end = _resume_from(settings, since)
    except StoreLockedError as exc:
        run = SourceRun("alpaca", LOCKED, 0, cursor, _clean(str(exc), settings))
        return HoleFill((), (run,), dry_run)
    windows = month_windows(since, end - timedelta(days=1)) if end > since else []
    try:
        tail = _tail_windows(_retracted_at(settings, clock), since, end)
        frontier = None if only is None else _frontier(settings, clock)
    except StoreLockedError as exc:
        run = SourceRun("alpaca", LOCKED, 0, cursor, _clean(str(exc), settings))
        return HoleFill((), (run,), dry_run)
    past = frontier is not None and frontier >= max(since, end)
    if frontier is not None and past:
        # #4102: named ids are also filled past the backfill cursor, up to the
        # store's last bar, as whole months (their retracted sessions included).
        windows += month_windows(max(since, end), frontier)
        tail = []
    windows += tail
    tally = _Tally()
    resolvers = _Resolvers(settings)
    # #4218: a named fill reads session-level hole spans, not the months of history.
    months = windows if only is None else [w for w in windows if w in tail]
    bounds = None
    if only is not None and (body := [w for w in windows if w not in tail]):
        bounds = (max(since, body[0][0]), max(w[1] for w in body))
        if frontier is not None and past:
            bounds = (bounds[0], min(bounds[1], frontier))
    if dry_run:
        try:
            t = ensure_tz_aware_utc(clock(), field_name="clock()")
            holes, known = _holes(settings, months, t, only, tally, frozenset(tail))
            found: list[tuple[str, tuple[date, date]]] = []
            if only is not None and bounds is not None and bounds[0] <= bounds[1]:
                found, listed = _named_spans(settings, t, only, bounds, tally, resolvers)
                known |= listed
                holes += _span_holes(settings, t, found, resolvers)
        except StoreLockedError as exc:
            run = SourceRun("alpaca", LOCKED, 0, cursor, _clean(str(exc), settings))
            return HoleFill((), (run,), dry_run)
        tally.fetched.update(hole.security_id for hole in holes)
        named = _named(only, known, tally, halted=False)
        return HoleFill(tuple(holes), (), dry_run, tally.totals(), named, len(found))
    known = set()
    found = []
    if only is not None:
        try:
            with _read(settings) as conn:
                at = ensure_tz_aware_utc(clock(), field_name="clock()")
                known = set(listings_as_of(conn, at)["security_id"].to_list())
            if bounds is not None and bounds[0] <= bounds[1]:
                found, _ = _named_spans(settings, at, only, bounds, tally, resolvers)
        except StoreLockedError as exc:
            run = SourceRun("alpaca", LOCKED, 0, cursor, _clean(str(exc), settings))
            return HoleFill((), (run,), dry_run)
    runs: list[SourceRun] = []
    halted = False
    jobs: list[tuple[tuple[date, date], str | None]] = [(w, None) for w in months]
    jobs = [(span, sid) for sid, span in found] + jobs
    fetched = 0
    for n, (window, span_of) in enumerate(jobs, start=1):
        began = time.monotonic()
        chunk = _price_chunk(
            settings,
            prices,
            since,
            window,
            clock,
            fill=True,
            only=only,
            tally=tally,
            resolvers=resolvers,
            tail=window in tail and span_of is None,
            span_of=span_of,
        )
        if progress is not None:
            progress(_progress_line(window, n, len(jobs), chunk, time.monotonic() - began, span_of))
        if chunk is None:
            continue
        resolvers.drop()  # this span wrote (bars, or its run row): read the store again
        runs.append(chunk)
        fetched += span_of is not None
        if chunk.status != FILLED:
            halted = True
            break
    named = _named(only, known, tally, halted=halted)
    return HoleFill((), tuple(runs), dry_run, tally.totals(), named, fetched)


def _named_spans(
    settings: Settings,
    t: datetime,
    only: frozenset[str],
    bounds: tuple[date, date],
    tally: _Tally,
    resolvers: _Resolvers,
) -> tuple[list[tuple[str, tuple[date, date]]], set[str]]:
    """The hole spans of the named ids over `bounds`, as of `t` (#4218): per
    security the runs of consecutive trading-calendar sessions that make a hole
    by `_month_holes`' rules at session level, each `(id, (first, last))`; and the
    ids with a listing known at `t`. A session is a hole when the store's resolver
    at `t` assigns it to the id under an Alpaca symbol (`_lands`) and: its calendar
    month holds no bar of the id known at `t` (`_assignable`'s empty month); or it
    lies strictly between the id's traded bars with none of its own (#1721, so
    one missing session inside a month with bars counts); or a lead assigns it
    and no later lead session has a bar (`_rename_gaps`); or a rule-8 window of
    the id covers it (`_handed_over`). An id no listing at `t` assigns an Alpaca
    symbol and with no bar is counted in `tally` as dropped, as for months."""
    sessions = _sessions_in(bounds)
    fetch = timedelta(days=settings.alpaca.rename_lead_days)
    spans: list[tuple[str, tuple[date, date]]] = []
    with _read(settings) as conn:
        listed = listings_as_of(conn, t)
        known = set(listed["security_id"].to_list())
        first_listed: dict[str, date] = {}
        for sid_, start in listed.select("security_id", "valid_from").iter_rows():
            first_listed[sid_] = min(start, first_listed.get(sid_, start))
        resolver = resolvers.get(conn, t)
        fetched, *_ = _window_names(conn, t, bounds, settings, resolver)
        retracted: dict[str, set[date]] = defaultdict(set)  # #3431: a retracted bar's receiver
        marked = [
            (sid, day) for sid, day in _retracted_sessions(conn, t) if bounds[0] <= day <= bounds[1]
        ]
        for day in sorted({day for _, day in marked}):
            for receiver in _retracted_holes(conn, resolver, t, (day, day), fetched, only, marked):
                retracted[receiver].add(day)
        for sid in sorted(only & known):
            rows = session_volumes(conn, sid, t)
            stored = [session for session, _ in rows]
            traded = [session for session, volume in rows if volume is not None and volume > 0]
            have, active = set(stored), set(traded)
            months_with = {(day.year, day.month) for day in stored}
            tickers = [tk for tk in resolver.symbols(sid, *bounds) if alpaca_symbol(tk) is not None]
            if not tickers and not stored:
                held = bool(resolver.symbols(sid, *bounds))
                tally.add((), {sid: NOT_ALPACA if held else UNASSIGNED})
                continue
            if sid not in fetched:
                if not stored:
                    tally.add((), {sid: UNASSIGNED})  # a hole no fetch could fill
                continue
            lo, hi = (traded[0], traded[-1]) if traded else (None, None)
            holes: set[date] = set()
            before = _before_listing(resolver, sid, first_listed.get(sid))
            lead_taken: bool | None = None
            assigned_months: set[tuple[int, int]] = set()
            for day in sessions:
                led = any(resolver.lead(tk, day) == sid for tk in tickers)
                if not (led or any(resolver.resolve(tk, day) == sid for tk in tickers)):
                    continue
                if before is not None and day < before[0]:
                    # No listing yet: fetched only by a lead that `_window_names` takes
                    # (its first listing row passes `_fetched`), judged on the first such month.
                    if not before[1](day):
                        continue
                    if lead_taken is None:
                        span = (max(day.replace(day=1), bounds[0]), _month_end(day))
                        lead_taken = sid in _window_names(conn, t, span, settings, resolver)[0]
                    if not lead_taken:
                        continue
                assigned_months.add((day.year, day.month))
                empty_month = (day.year, day.month) not in months_with
                inside = lo is not None and hi is not None and lo < day < hi
                if empty_month or (inside and day not in active):
                    holes.add(day)
                elif led and day not in have:
                    later = next((s for s in stored if s > day), None)
                    if (
                        later is None
                        or later > day + fetch
                        or not any(resolver.lead(tk, later) == sid for tk in tickers)
                    ):
                        holes.add(day)
            for handover in resolver.handovers(sid):
                if alpaca_symbol(handover.ticker) is not None:
                    holes.update(d for d in sessions if handover.start <= d < handover.end)
            for month in sorted({(d.year, d.month) for d in sessions}):
                # A month between its first and last bar with no bar and no session
                # the resolver gives it: not fetched, counted as before (`_assignable`).
                first = date(*month, 1)
                if (
                    _month_end(first) >= first_listed.get(sid, first)
                    and month not in months_with | assigned_months
                    and (
                        (stored and first < stored[-1])
                        or resolver.symbols(sid, first, _month_end(first))
                    )
                ):
                    tally.add((), _assignable(resolver, [sid], (first, _month_end(first)))[1])
            retr = retracted.get(sid, set()) - holes
            for run in _session_runs(sorted(holes | retr), sessions):
                # A retracted session is answered by the run row of the span that fetched
                # it (`through=` the span's last session): judge it over its whole run.
                days = {day for day in retr if run[0] <= day <= run[1]}
                if days and sid not in _retracted_holes(
                    conn, resolver, t, run, fetched, only, marked
                ):
                    retr -= days
            holes |= retr
            spans.extend((sid, span) for span in _session_runs(sorted(holes), sessions))
    return spans, known


def _before_listing(
    resolver: ListingResolver, sid: str, first: date | None
) -> tuple[date, Callable[[date], bool]] | None:
    """`(first, led)` for an id whose first listing row starts on `first`: a session
    before it is fetched only if `led(day)`, a first-span lead (#974, `_led`) or a
    rule-9 chain window (`_chained`) under an Alpaca symbol gives it to the id; the
    fetch set `_window_names` builds takes no other session before a listing."""
    if first is None:
        return None
    lead = resolver.first_span_lead(sid)
    chains = [c for c in resolver.chain_windows(sid) if alpaca_symbol(c.ticker) is not None]

    def led(day: date) -> bool:
        first = lead is not None and alpaca_symbol(lead.ticker) is not None and day < lead.end
        if first and lead is not None and resolver.lead(lead.ticker, day) == sid:
            return True
        return any(c.start <= day < c.end for c in chains)

    return first, led


def _session_runs(holes: Sequence[date], sessions: Sequence[date]) -> list[tuple[date, date]]:
    """`holes` (sessions of `sessions`, sorted) as runs of consecutive sessions
    of the trading calendar: `(first, last)` each, never across a session between."""
    at = {day: i for i, day in enumerate(sessions)}
    runs: list[tuple[date, date]] = []
    for day in holes:
        if runs and at[runs[-1][1]] + 1 == at[day]:
            runs[-1] = (runs[-1][0], day)
        else:
            runs.append((day, day))
    return runs


def _span_holes(
    settings: Settings,
    t: datetime,
    found: Sequence[tuple[str, tuple[date, date]]],
    resolvers: _Resolvers,
) -> list[Hole]:
    """A dry run's `Hole` per named span (#4218), its window the span."""
    if not found:
        return []
    out: list[Hole] = []
    with _read(settings) as conn:
        resolver = resolvers.get(conn, t)
        tickers: dict[str, list[tuple[date, str]]] = defaultdict(list)
        for row in listings_as_of(conn, t).iter_rows(named=True):
            tickers[row["security_id"]].append((row["valid_from"], row["ticker"]))
        spans = bar_spans(conn, sorted({sid for sid, _ in found}), t)
        for sid, span in found:
            rows = sorted(tickers.get(sid, []))
            live = [ticker for start, ticker in rows if start <= span[1]]
            ticker = live[-1] if live else (rows[0][1] if rows else None)
            lo, hi = spans.get(sid, (None, None))
            between = lo is not None and hi is not None and lo < span[0] and hi > span[1]
            handed = bool(_handed_over(resolver, [sid], span))
            out.append(Hole(sid, ticker, span, between, False, handed))
    return out


def _frontier(settings: Settings, clock: Callable[[], datetime]) -> date | None:
    """The last session with a bar known at the clock (#4102: how far a named
    fill reaches past the backfill cursor); `None` with no store or no bar."""
    if not Path(settings.store.path).exists():
        return None
    t = ensure_tz_aware_utc(clock(), field_name="clock()")
    with _read(settings) as conn:
        return last_bar_session(conn, t)


def _retracted_at(settings: Settings, clock: Callable[[], datetime]) -> list[tuple[str, date]]:
    """`_retracted_sessions` as of the clock; none when the store is absent."""
    if not Path(settings.store.path).exists():
        return []
    t = ensure_tz_aware_utc(clock(), field_name="clock()")
    with _read(settings) as conn:
        return _retracted_sessions(conn, t)


def _progress_line(
    window: tuple[date, date],
    n: int,
    of: int,
    run: SourceRun | None,
    seconds: float,
    span_of: str | None = None,
) -> str:
    """`alpaca holes 2019-06 (3/130): filled, 46 rows, 2.1 s`, or `no hole`; a
    named fill's span (#4218): `alpaca holes span <id> 2026-02-27..2026-02-27 (1/1): ...`."""
    where = (
        _month(window[0])
        if span_of is None
        else (f"span {span_of} {window[0].isoformat()}..{window[1].isoformat()}")
    )
    head = f"alpaca holes {where} ({n}/{of}): "
    if run is None:
        return f"{head}no hole, {seconds:.1f} s"
    return f"{head}{run.status}, {run.rows_added} rows, {seconds:.1f} s"


def _sessions_in(window: tuple[date, date]) -> list[date]:
    first, last = window
    days = (first + timedelta(days=n) for n in range((last - first).days + 1))
    return [day for day in days if is_session(day)]


def _assignable(
    resolver: ListingResolver, sids: list[str], window: tuple[date, date]
) -> tuple[list[str], dict[str, str]]:
    """`sids` split into those a fetched bar could land on in `window` and
    the rest with why: kept when on some session one of the id's tickers
    resolves to it or leads to it (a rename lead, #843/#891: bars take the
    lead, `ListingResolver.holds`) and that ticker is an Alpaca symbol (else
    the fetch never sends it, `alpaca_symbol`)."""
    sessions = _sessions_in(window)
    keep: list[str] = []
    dropped: dict[str, str] = {}
    for sid in sids:
        reason: str | None = UNASSIGNED
        if resolver.symbols(sid, window[0], window[1]):
            for day in sessions:
                held = [t for t in resolver.symbols(sid, day, day) if _lands(resolver, t, sid, day)]
                if any(alpaca_symbol(t) is not None for t in held):
                    reason = None
                    break
                if held:
                    reason = NOT_ALPACA
        if reason is None:
            keep.append(sid)
        else:
            dropped[sid] = reason
    return keep, dropped


def _lands(resolver: ListingResolver, ticker: str, sid: str, day: date) -> bool:
    """True when a bar of `ticker` on `day` is assigned `sid`: it resolves
    to it, or it leads to it (#843)."""
    return resolver.resolve(ticker, day) == sid or resolver.lead(ticker, day) == sid


def _handed_over(
    resolver: ListingResolver, sids: Collection[str], window: tuple[date, date]
) -> set[str]:
    """Those of `sids` with a rule-8 window (#1314) meeting `window` under
    a ticker that is an Alpaca symbol: a hole of the security, as if rule 8
    had not cut its span (spec rule 8, "Store holes"). By construction it
    has no bar there."""
    first, last = window
    return {
        sid
        for sid in sids
        if any(
            h.start <= last and first < h.end and alpaca_symbol(h.ticker) is not None
            for h in resolver.handovers(sid)
        )
    }


def _rename_gaps(
    conn: duckdb.DuckDBPyConnection,
    resolver: ListingResolver,
    t: datetime,
    window: tuple[date, date],
    sids: Collection[str],
    horizon: int,
) -> set[str]:
    """Those of `sids` (each with a bar known at `t` in `window`) with a
    rename gap in `window` (#891): a session on which a rename lead (#843)
    assigns it a bar of a ticker that is an Alpaca symbol, with no bar of
    it known at `t` and none later on a session the lead assigns it -- the
    run from the old symbol's last bar to the first cover page naming the
    new one. A missing session the old symbol traded after (a halt, a
    no-trade day) is none: the new symbol has no bar there to fill it.
    `horizon` (`alpaca.rename_lead_days`, the longest a lead runs) bounds
    the search for the next bar."""
    sessions = _sessions_in(window)
    led: dict[str, tuple[list[str], set[date]]] = {}
    for sid in sids:
        tickers = [tk for tk in resolver.symbols(sid, *window) if alpaca_symbol(tk) is not None]
        days = {day for day in sessions if any(resolver.lead(tk, day) == sid for tk in tickers)}
        if days:
            led[sid] = (tickers, days)
    if not led:
        return set()
    stored: dict[str, list[date]] = defaultdict(list)
    for sid, session in conn.execute(
        "SELECT DISTINCT security_id, session FROM prices_daily "
        "WHERE session BETWEEN ? AND ? AND known_at <= ? AND security_id IN (SELECT unnest(?)) "
        "ORDER BY session",
        [window[0], window[1] + timedelta(days=horizon), t, sorted(led)],
    ).fetchall():
        stored[sid].append(session)
    gaps: set[str] = set()
    for sid, (tickers, days) in led.items():
        have = stored[sid]
        for day in sorted(days - set(have)):
            later = next((session for session in have if session > day), None)
            if later is None or not any(resolver.lead(tk, later) == sid for tk in tickers):
                gaps.add(sid)
                break
    return gaps


def _interior_gaps(
    conn: duckdb.DuckDBPyConnection,
    resolver: ListingResolver,
    t: datetime,
    window: tuple[date, date],
    sids: Collection[str],
) -> set[str]:
    """Those of `sids` (each with a bar known at `t` in `window`) with a
    session in `window` that the resolver assigns it (by span, or by a lead
    under an Alpaca symbol: `_assignable`'s test), with no traded bar
    (volume above zero) known at `t`, and that lies strictly between two of
    its traded bars (any month): a mid-month gap, or a first-day gap inside
    a lead (#1721). A session before its first traded bar or after its
    last (a delisting tail) is none: a refetch could not fill it. Where the
    source has no bar either (a halt) the month is listed again every run
    and counted as a hole the source cannot fill."""
    if not sids:
        return set()
    sessions = _sessions_in(window)
    ordered = sorted(sids)
    spans = {
        sid: (lo, hi)
        for sid, lo, hi in conn.execute(
            "SELECT security_id, min(session), max(session) FROM prices_daily "
            "WHERE known_at <= ? AND volume > 0 AND security_id IN (SELECT unnest(?)) GROUP BY ALL",
            [t, ordered],
        ).fetchall()
    }
    traded: dict[str, set[date]] = defaultdict(set)
    for sid, session in conn.execute(
        "SELECT DISTINCT security_id, session FROM prices_daily "
        "WHERE session BETWEEN ? AND ? AND known_at <= ? AND volume > 0 "
        "AND security_id IN (SELECT unnest(?))",
        [window[0], window[1], t, ordered],
    ).fetchall():
        traded[sid].add(session)
    gaps: set[str] = set()
    for sid, (lo, hi) in spans.items():
        for day in sessions:
            if not lo < day < hi or day in traded[sid]:
                continue
            held = (tk for tk in resolver.symbols(sid, day, day) if _lands(resolver, tk, sid, day))
            if any(alpaca_symbol(tk) is not None for tk in held):
                gaps.add(sid)
                break
    return gaps


def _month_holes(
    conn: duckdb.DuckDBPyConnection,
    resolver: ListingResolver,
    t: datetime,
    window: tuple[date, date],
    ids: Collection[str],
    only: frozenset[str] | None,
    horizon: int,
) -> tuple[list[str], set[str], set[str], dict[str, str], set[str]]:
    """The holes of `window` as of `t` among the fetched `ids` (of `only`,
    when given): the ids to fetch, sorted; those of them that are rename
    gaps (`_rename_gaps`) or interior gaps (`_interior_gaps`, #1721); the
    ids with a bar known at `t` in `window`; the ids with no bar that no
    fetched bar could land on, with why (`_assignable`); and those with a
    rule-8 window in it (#1314, `_handed_over`), holes whatever they store."""
    stored = _with_bars(conn, t, window)
    named = [sid for sid in ids if only is None or sid in only]
    handed = _handed_over(resolver, named, window)
    empty, dropped = _assignable(resolver, [sid for sid in named if sid not in stored], window)
    dropped = {sid: why for sid, why in dropped.items() if sid not in handed}
    with_bars = [sid for sid in named if sid in stored]
    gaps = _rename_gaps(conn, resolver, t, window, with_bars, horizon)
    gaps |= _interior_gaps(conn, resolver, t, window, with_bars)
    return sorted({*empty, *gaps, *handed}), gaps, stored, dropped, handed


def _retracted_sessions(conn: duckdb.DuckDBPyConnection, t: datetime) -> list[tuple[str, date]]:
    """The (security_id, session) bars the open release retracted by `t`
    (`retracted_rows`, ADR 0029) and has not restored, sorted; none without an
    open release or a `retracted_rows` table (#3431). `retracted_at <= t`: a fill
    as of `t` knows no later retraction."""
    tables = {row[0] for row in conn.execute("SHOW TABLES").fetchall()}
    if "retracted_rows" not in tables:
        return []
    release = open_release(conn)
    if release is None:
        return []
    rows = conn.execute(
        "SELECT DISTINCT row_key[1], CAST(row_key[2] AS DATE) FROM retracted_rows "
        "WHERE table_name = 'prices_daily' AND release = ? AND restored_at IS NULL "
        "AND retracted_at <= ? ORDER BY 1, 2",
        [release.name, t],
    ).fetchall()
    return [(str(sid), day) for sid, day in rows]


def _retracted_holes(
    conn: duckdb.DuckDBPyConnection,
    resolver: ListingResolver,
    t: datetime,
    window: tuple[date, date],
    ids: Collection[str],
    only: frozenset[str] | None,
    retracted: Collection[tuple[str, date]],
) -> set[str]:
    """Those of `ids` (of `only`, when given) that a bar retracted in `window`
    (`_retracted_sessions`) now belongs to by the resolver at `t` and that hold no
    bar known at `t` on that session: a hole whatever the id stores in the rest of
    the month or the backfill cursor says (#3431). The retracted bar's ticker is
    its security's listing live on the session; a session whose ticker is not an
    Alpaca symbol, or that the resolver (rename lead included) gives to no id, is
    none: a fetched bar could not land on it."""
    first, last = window
    days = [(sid, day) for sid, day in retracted if first <= day <= last]
    if not days:
        return set()
    tickers_of = _held_tickers(conn, t)
    held = {
        (str(sid), day): (o, c, ingested)
        for sid, day, o, c, ingested in conn.execute(
            "SELECT security_id, session, arg_max(open, known_at), arg_max(close, known_at), "
            "max(ingested_at) FROM prices_daily "
            "WHERE session BETWEEN ? AND ? AND known_at <= ? GROUP BY security_id, session",
            [first, last, t],
        ).fetchall()
    }
    was = _retracted_prices(conn, t, window)
    answers = conn.execute(
        "SELECT finished_at, chunk_cursor, message FROM ingestion_runs WHERE source = 'alpaca' "
        "AND mode = ? AND status = ? AND finished_at <= ? AND message LIKE ?",
        [HOLES, FILLED, t, f"%{_RETRACTED_MARK}%"],
    ).fetchall()

    def answered_at(session: date) -> datetime | None:
        """When a fill that carried the retracted mark last covered `session`: a month
        run ending on `last`, or a named span (#4218, `span=a..b` in its message)."""
        times = []
        for finished, cursor, message in answers:
            span = _SPAN_MARK.search(message)
            month = (cursor or "").endswith(f";through={last.isoformat()}")
            if month or (span and span[1] <= session.isoformat() <= span[2]):
                times.append(finished)
        return max(times, default=None)

    fetched = set(ids)
    out: set[str] = set()
    for sid, day in days:
        tickers = [tk for tk in tickers_of(sid, day) if alpaca_symbol(tk) is not None]

        def holds(owner: str, session: date, sid: str = sid) -> bool:
            # An owner with its own bar there takes no refetch (#3455); a foreign
            # bar (the retracted line under the receiver) is still a hole.
            have = held.get((owner, session))
            return have is not None and not _foreign(
                have, was.get((sid, session)), answered_at(session)
            )

        owners = bar_owners(resolver, tickers, day, holds)
        # The id's own bar goes back to it only where no other id receives it (a
        # mixed-ticker id whose other ticker is owned elsewhere drops itself).
        for receiver in sorted((owners - {sid}) or owners):
            if receiver in fetched and (only is None or receiver in only):
                out.add(receiver)
    return out


def _retracted_prices(
    conn: duckdb.DuckDBPyConnection, t: datetime, window: tuple[date, date]
) -> dict[tuple[str, date], tuple[float, float, datetime]]:
    """The (open, close, retracted_at) of each bar the open release retracted by
    `t` in `window` (the newest revision of a key)."""
    release = open_release(conn)
    if release is None:
        return {}
    rows = conn.execute(
        "SELECT row_key[1], CAST(row_key[2] AS DATE), "
        "arg_max(CAST(row_values['open'] AS DOUBLE), retracted_at), "
        "arg_max(CAST(row_values['close'] AS DOUBLE), retracted_at), max(retracted_at) "
        "FROM retracted_rows WHERE table_name = 'prices_daily' AND release = ? "
        "AND restored_at IS NULL AND retracted_at <= ? "
        "AND CAST(row_key[2] AS DATE) BETWEEN ? AND ? GROUP BY ALL",
        [release.name, t, *window],
    ).fetchall()
    return {(str(sid), day): (o, c, at) for sid, day, o, c, at in rows}


def _foreign(
    have: tuple[float, float, datetime],
    was: tuple[float, float, datetime] | None,
    answered: datetime | None,
) -> bool:
    """True when the bar a receiver holds on a retracted session is not the
    retracted line's: a different open or close (a vendor revision keeps both,
    #3432) that was fetched before the retraction, so no fill has answered it yet
    (#3431: a foreign line under the id that trades every session). A month a
    retracted-session fill finished after the retraction has answered it: the vendor
    may serve the same bar again, which writes nothing."""
    if was is None or (answered is not None and answered > was[2]):
        return False
    close = 1e-6
    same = abs(have[0] - was[0]) <= close * max(1.0, abs(was[0])) and abs(have[1] - was[1]) <= (
        close * max(1.0, abs(was[1]))
    )
    return not same and have[2] < was[2]


def _tail_windows(
    retracted: Collection[tuple[str, date]], since: date, end: date
) -> list[tuple[date, date]]:
    """The months from `end` (the day after the last committed backfill month)
    holding a retracted session on or after `since`: each from the month's first
    day (or `end`) to its last retracted session, so a fetch stops at a session
    that has a bar (#3431)."""
    last: dict[date, date] = {}
    for _, day in retracted:
        if day >= max(since, end):
            month = day.replace(day=1)
            last[month] = max(day, last.get(month, day))
    return [(max(month, end), last[month]) for month in sorted(last)]


def _holes(
    settings: Settings,
    windows: list[tuple[date, date]],
    t: datetime,
    only: frozenset[str] | None = None,
    tally: _Tally | None = None,
    tail: frozenset[tuple[date, date]] = frozenset(),
) -> tuple[list[Hole], set[str]]:
    """Every hole in `windows` as of `t` that a fetched bar could land on
    (of the `only` ids, when given), a short read per month; the dropped
    ones are added to `tally`. A `tail` window (past the backfill cursor) lists
    only the holes of retracted sessions (#3431). Also the ids with a listing known at `t`."""
    if not windows and only is None:
        return [], set()
    with _read(settings) as conn:
        tickers: dict[str, list[tuple[date, str]]] = defaultdict(list)
        for row in listings_as_of(conn, t).iter_rows(named=True):
            tickers[row["security_id"]].append((row["valid_from"], row["ticker"]))
        if not windows:
            return [], set(tickers)
        resolver = store_resolver(conn, t, settings)
        spans = {
            sid: (lo, hi)
            for sid, lo, hi in conn.execute(
                "SELECT security_id, min(session), max(session) FROM prices_daily "
                "WHERE known_at <= ? GROUP BY ALL",
                [t],
            ).fetchall()
        }
    holes: list[Hole] = []
    for window in windows:
        first, last = window
        with _read(settings) as conn:
            ids, *_ = _window_names(conn, t, window, settings, resolver)
            retr = _retracted_holes(
                conn, resolver, t, window, ids, only, _retracted_sessions(conn, t)
            )
            gaps: set[str]
            dropped: dict[str, str]
            handed: set[str]
            if window in tail:
                kept, gaps, dropped, handed = sorted(retr), set(), {}, set()
            else:
                kept, gaps, _, dropped, handed = _month_holes(
                    conn, resolver, t, window, ids, only, settings.alpaca.rename_lead_days
                )
                kept = sorted({*kept, *retr})
        if tally is not None:
            tally.add((), dropped)
        for sid in kept:
            rows = sorted(tickers.get(sid, []))
            live = [ticker for start, ticker in rows if start <= last]
            ticker = live[-1] if live else (rows[0][1] if rows else None)
            lo, hi = spans.get(sid, (None, None))
            between = lo is not None and hi is not None and lo < first and hi > last
            holes.append(Hole(sid, ticker, window, between, sid in gaps, sid in handed))
    return holes, set(tickers)


def _with_bars(conn: duckdb.DuckDBPyConnection, t: datetime, window: tuple[date, date]) -> set[str]:
    """Securities with a bar known at `t` on a session in `window`."""
    return {
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT security_id FROM prices_daily "
            "WHERE session BETWEEN ? AND ? AND known_at <= ?",
            [*window, t],
        ).fetchall()
    }


def _cursor(since: date, through: date) -> str:
    return f"since={since.isoformat()};through={through.isoformat()}"


def _resume_from(settings: Settings, since: date) -> date:
    """The day after the latest `ok` backfill month for `since`, else `since`."""
    if not Path(settings.store.path).exists():
        return since
    prefix = f"since={since.isoformat()};through="
    with _read(settings) as conn:
        tables = {row[0] for row in conn.execute("SHOW TABLES").fetchall()}
        if "ingestion_runs" not in tables:
            return since
        row = conn.execute(
            "SELECT max(chunk_cursor) FROM ingestion_runs WHERE source = 'alpaca' "
            "AND mode = ? AND status = ? AND starts_with(chunk_cursor, ?)",
            [BACKFILL, OK, prefix],
        ).fetchone()
    if row is None or row[0] is None:
        return since
    return date.fromisoformat(row[0].removeprefix(prefix)) + timedelta(days=1)


def _price_chunk(
    settings: Settings,
    prices: PriceSource,
    since: date,
    window: tuple[date, date],
    clock: Callable[[], datetime],
    *,
    fill: bool = False,
    only: frozenset[str] | None = None,
    tally: _Tally | None = None,
    resolvers: _Resolvers | None = None,
    tail: bool = False,
    span_of: str | None = None,
) -> SourceRun | None:
    """One month (with `span_of`, #4218, one hole span of that named id: `window`
    is the span and the id the only hole, `_named_spans` having judged it).
    The store is read as of the clock when the month starts
    (after the EDGAR chunk committed) and rows are stamped with the clock
    after the fetch returns, so a revision is never dated before it was
    fetched. With `fill` (a hole fill), only the holes then (of the `only`
    ids, when given: `_month_holes`, the store's resolver then) are
    fetched, with the reference; the dropped ones are counted in the message and `tally`; the
    stored bars count toward the staleness share; and a month with no hole
    to fetch is skipped (`None`). `resolvers` (a fill's, #3234) serves the
    store's resolver at the month's start, reusing the last one read when
    the store cannot have changed since (`_Resolvers`). A hole fill also fetches
    the ids a retracted session of the open release now belongs to and that hold
    no bar on it (#3431); with `tail` (a month past the backfill cursor) only
    those."""
    first, last = window
    mode, done = (HOLES, FILLED) if fill else (BACKFILL, OK)
    cursor = f"{HOLES};{_cursor(since, last)}" if fill else _cursor(since, last)
    run_id = uuid.uuid4().hex
    started = ensure_tz_aware_utc(clock(), field_name="clock()")

    def outcome(status: str, rows: int, message: str) -> SourceRun:
        return SourceRun("alpaca", status, rows, cursor, _clean(message, settings))

    try:
        with _read(settings) as conn:
            resolver = (
                store_resolver(conn, started, settings)
                if resolvers is None
                else resolvers.get(conn, started)
            )
            ids, listed, static_only, may_count, reference = _window_names(
                conn, started, window, settings, resolver
            )
            holes: list[str] = []
            renames: set[str] = set()
            stored: set[str] = set()
            dropped: dict[str, str] = {}
            handed: set[str] = set()
            windows8: dict[str, list[tuple[date, date]]] = {}
            retr: set[str] = set()
            if fill:
                retr = _retracted_holes(
                    conn, resolver, started, window, ids, only, _retracted_sessions(conn, started)
                )
                if span_of is not None:
                    retr &= {span_of}  # its retracted sessions answer on this run's row
                    stored = _with_bars(conn, started, window)
                    handed = _handed_over(resolver, [span_of], window)
                    holes = [span_of] if span_of in ids else []
                elif tail:
                    stored = _with_bars(conn, started, window)
                else:
                    holes, renames, stored, dropped, handed = _month_holes(
                        conn, resolver, started, window, ids, only, settings.alpaca.rename_lead_days
                    )
                holes = sorted({*holes, *retr})
                windows8 = {
                    sid: [(h.start, h.end) for h in resolver.handovers(sid)] for sid in handed
                }
        if fill:
            if tally is not None:
                tally.add((), dropped)
            if not holes:
                return None
            ids = sorted({*holes, *([reference] if reference is not None else [])})
        symbol = settings.ingest.reference_symbol
        if reference is None:
            raise LookupError(f"reference symbol {symbol} has no listing in {first}..{last}")
        bars = [b for b in prices.bars(ids, first, last) if first <= b.session <= last]
        actions = prices.corporate_actions(ids, first, last)
        with _read(settings) as conn:
            plan = _replay_plan(conn, actions, window)
        # A re-dated id's replay, fetched with no store connection open.
        actions, covered = _replay_actions(prices, actions, window, plan)
        ingested_at = ensure_tz_aware_utc(clock(), field_name="clock()")
        have = {bar.session for bar in bars if bar.security_id == reference}
        days = (first + timedelta(days=n) for n in range((last - first).days + 1))
        gaps = [day for day in days if is_session(day) and day not in have]
        if gaps:
            shown = ", ".join(day.isoformat() for day in gaps[:10])
            raise _Stale(f"reference symbol {symbol} ({reference}) has no bar for {shown}")
        with_bars = {bar.security_id for bar in bars} | stored
        counted, missing, reported = _staleness(listed, with_bars, static_only, may_count)
        share = len(missing) / len(counted) if counted else 0.0
        limit = settings.ingest.max_missing_share
        if share > limit:
            raise _Stale(
                f"{len(missing)} of {len(counted)} listed names ({share:.1%}, over {limit:.1%}) "
                f"have no bar in {first}..{last}: {', '.join(missing[:10])}"
                f"{_reported_note(reported)}"
            )
        if stale := _dark_stale(listed, reported, settings, f"in {first}..{last}"):
            raise _Stale(stale)
        with open_for_write(settings) as conn:
            init_schema(conn)
            added = _add_rows(
                conn,
                "prices_daily",
                [_bar_row(bar, ingested_at) for bar in bars],
                ingested_at=ingested_at,
                current=True,
                where="AND session BETWEEN ? AND ?",
                params=[first, last],
            )
            action_counts: dict[str, int] = {}
            added += _add_actions(
                conn, actions, window, ingested_at=ingested_at, covered=covered, stats=action_counts
            )
            renamed = f" and {len(renames)} with a lead gap" if renames else ""
            # #1314 rule 8: a rule-8 hole whose refetch landed nothing on its window.
            landed = {
                bar.security_id
                for bar in bars
                if any(lo <= bar.session < hi for lo, hi in windows8.get(bar.security_id, []))
            }
            empty8 = len(handed - landed)
            renamed += f"; {empty8} rule8_window holes with nothing stored" if empty8 else ""
            filled = (
                f"holes of {len(set(holes) - renames - retr - (handed & stored))} names with no "
                f"stored bar{renamed}{_retracted_note(retr)}"
                f"{_dropped_note(dict(Counter(dropped.values())))}: "
                if fill
                else ""
            )
            message = (
                f"{filled}{len(bars)} bars and {len(actions)} actions for {len(ids)} names; "
                f"{len(missing)} of {len(counted)} listed names without a bar"
                f"{_reported_note(reported)}"
            )
            if resolution := prices.resolution_summary():
                message += f"; {resolution}"
            for key, value in sorted(action_counts.items()):
                message += f"; {key}={value}"
            if span_of is not None:  # at the front: a long message is cut at its end
                message = f"span={first.isoformat()}..{last.isoformat()}; {message}"
            run = outcome(done, added, message)
            _write_run(conn, run_id, started, clock(), run, mode)
        if fill and tally is not None:
            tally.fetched.update(holes)  # committed: a halted month's names stay listed
        return run
    except StoreLockedError as exc:
        return outcome(LOCKED, 0, str(exc))
    except _Stale as exc:
        run = outcome(STALE, 0, str(exc))
    except Exception as exc:  # any source or parse failure halts with a run row
        run = outcome(FAILED, 0, _with_frames(f"{type(exc).__name__}: {exc}", exc, settings))
    return _record_only(settings, run_id, started, clock, run, mode)


def _window_names(
    conn: duckdb.DuckDBPyConnection,
    t: datetime,
    window: tuple[date, date],
    settings: Settings,
    resolver: ListingResolver,
) -> tuple[list[str], list[str], set[str], set[str] | None, str | None]:
    """From listings known at `t`: securities with a `_fetched` listing
    live at some point in `window` that a fetched bar could land on (#875:
    an equity row by `listing_kind`, not superseded before the window by a
    later row of its security; benchmarks exempt), and the reference (to
    fetch), the
    benchmark names and the common names
    on one of `universe.exchanges` listed through the whole window,
    including any delisted only later (the staleness denominator), those
    of them (benchmarks never) whose every listing live in the window is
    `snapshot_static`, `_may_count` over the previous calendar month, and
    the reference symbol's `security_id`.

    A listing counts from its `valid_from`; a delisted or transferred one
    still counts while its end session (last bar known) or `effective_on`
    is inside or after the window, or while no end is known yet. For the
    fetch, as for the price resolver, a row also ends where the security's
    next later row starts: a row superseded on or before the window's first
    day fetches nothing, whatever its own status (an older listing on
    another exchange with no end, #875). The staleness denominator is not
    changed by either rule.

    (#974) The fetch also takes every security whose first-span lead
    (`resolver`, the store's at `t`) assigns it a session of `window`
    under an Alpaca symbol, before its first ticker-bearing listing row,
    when that row passes `_fetched` (an OTC or skipped-type first span is
    not fetched); never the staleness denominator, since no listing of it
    is known in the window.
    """
    first, last = window
    kinds = {
        row["security_id"]: row["security_type"]
        for row in classifications_as_of(conn, t).iter_rows(named=True)
    }
    benchmarks = {
        row["security_id"]
        for row in securities_as_of(conn, t).iter_rows(named=True)
        if row["benchmark"]
    }
    types = _types_known(conn, t)
    ids: set[str] = set()
    listed: set[str] = set()
    filed: set[str] = set()  # with a filing-based listing live in the window
    reference = None
    earliest: dict[str, date] = {}
    listed_rows = list(listing_ends_as_of(conn, t, settings).iter_rows(named=True))

    # A secondary-quote row (`NYSE_CHICAGO`, `NYSETX`) is on the list while its
    # security has a row live on it (universe rule 2; #2937).
    def in_window(row: Mapping[str, Any]) -> bool:
        """A row of a status the fetch reads that no end put before the window."""
        end, effective = row["end_session"], row["effective_on"]
        gone = row["status"] in (DELISTED, TRANSFERRED) and (
            end is not None and end < first and (effective is None or effective < first)
        )
        return row["status"] in (LISTED, DELISTED, TRANSFERRED) and not gone

    on_list = on_list_ids(listed_rows, settings.universe.exchanges, last, live=in_window)
    alpaca = (
        alpaca_listed_symbols(conn, t, settings.universe.exchanges)
        if any(not (row["exchange"] or "") or row["exchange"] == "NONE" for row in listed_rows)
        else frozenset()
    )  # #4103
    rows = [
        {
            **row,
            "on_listed_exchange": row["security_id"] in on_list,
            "alpaca_listed": listed_on_alpaca(row, alpaca, settings.alpaca.class_symbols),
        }
        for row in listed_rows
    ]
    starts: dict[str, set[date]] = defaultdict(set)
    for row in rows:
        starts[row["security_id"]].add(row["valid_from"])
    for row in rows:
        sid, status = row["security_id"], row["status"]
        earliest[sid] = min(row["valid_from"], earliest.get(sid, row["valid_from"]))
        if row["valid_from"] > last:
            continue
        end, effective = row["end_session"], row["effective_on"]
        ended = status in (DELISTED, TRANSFERRED) and (
            end is not None and end < first and (effective is None or effective < first)
        )
        if ended or status not in (LISTED, DELISTED, TRANSFERRED):
            continue
        superseded = any(row["valid_from"] < start <= first for start in starts[sid])
        assignable = sid in benchmarks or (
            listing_kind(row["ticker"], row["class_title"]) == EQUITY and not superseded
        )
        if assignable and _fetched(sid, row, benchmarks, types, settings):
            ids.add(sid)
        if row["provenance"] != STATIC:
            filed.add(sid)
        live = status == LISTED or (status == TRANSFERRED and (end is None or end >= last))
        through = live or (status == DELISTED and effective is not None and effective > last)
        if (
            through
            and row["valid_from"] <= first
            and _counted(sid, row, benchmarks, kinds, settings)
        ):
            listed.add(sid)  # today's status must not drop a name delisted later
        if live and row["ticker"] == settings.ingest.reference_symbol:
            reference = sid
    ids.update(_led(resolver, rows, ids, window, benchmarks, types, settings))
    ids.update(_chained(resolver, rows, ids, window, benchmarks, types, settings))
    if reference is not None:
        ids.add(reference)
    static_only = listed - filed - benchmarks
    before = first - timedelta(days=1)
    may_count = _may_count(conn, t, (before.replace(day=1), before), earliest, benchmarks)
    return sorted(ids), sorted(listed), static_only, may_count, reference


def _chained(
    resolver: ListingResolver,
    rows: list[dict[str, Any]],
    ids: Collection[str],
    window: tuple[date, date],
    benchmarks: set[str],
    types: Mapping[str, set[str]],
    settings: Settings,
) -> set[str]:
    """The securities not in `ids` whose rule-9 window (#821, T187b,
    `resolver.chain_windows`) meets `window` under an Alpaca symbol, when the
    listing row at the window's end passes `_fetched`: a chained successor's
    sessions between its predecessor's span end and its first listing row,
    which today resolve to nobody and are the successor's hole."""
    by_security: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for listing_row in rows:
        by_security[listing_row["security_id"]].append(listing_row)
    sessions = _sessions_in(window)
    out: set[str] = set()
    for sid in by_security:
        if sid in ids:
            continue
        for chain in resolver.chain_windows(sid):
            if alpaca_symbol(chain.ticker) is None:
                continue
            row = next(
                (r for r in by_security[sid] if r["valid_from"] == chain.end),
                None,
            )
            if row is None or not _fetched(sid, row, benchmarks, types, settings):
                continue
            if any(chain.start <= day < chain.end for day in sessions):
                out.add(sid)
    return out


def _led(
    resolver: ListingResolver,
    rows: list[dict[str, Any]],
    ids: Collection[str],
    window: tuple[date, date],
    benchmarks: set[str],
    types: Mapping[str, set[str]],
    settings: Settings,
) -> set[str]:
    """The securities not in `ids` that a first-span lead (#974) assigns a
    session of `window` under an Alpaca symbol, before the start of their
    first span (`resolver.first_span_lead`, #1122: the resolver's own
    span, never a raw listing row recomputed here -- an unreadable ticker
    read as another string (#844) or a same-day typo dropped (#819) can
    move which row the resolver treats as the first, so recomputing it
    from `rows` directly could disagree with the resolver and either miss
    or wrongly grant a lead), when that ticker is an Alpaca symbol (else
    the fetch never sends it, as `_assignable` checks for an ordinary
    span) and the listing row at that start passes `_fetched`. A rename
    lead (#843) runs only after a security's first span, so a session
    before its start is the first-span lead's."""
    by_security: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for listing_row in rows:
        by_security[listing_row["security_id"]].append(listing_row)
    sessions = _sessions_in(window)
    out: set[str] = set()
    for sid, sid_rows in by_security.items():
        if sid in ids:
            continue
        lead = resolver.first_span_lead(sid)
        if lead is None or alpaca_symbol(lead.ticker) is None:
            continue
        row: dict[str, Any] | None = next(
            (r for r in sid_rows if r["valid_from"] == lead.end), None
        )
        if row is None or not _fetched(sid, row, benchmarks, types, settings):
            continue
        before = [day for day in sessions if day < lead.end]
        if any(resolver.lead(lead.ticker, day) == sid for day in before):
            out.add(sid)
    return out


# --- one benchmark (#840) -----------------------------------------------------

_CIK = re.compile(r"\d{10}")
#: `store.classify`'s rule for a config-seeded benchmark.
_BENCH_RULE = "benchmark_config"


@dataclass(frozen=True)
class BenchmarkSeed:
    """The master facts for a benchmark the store lacks, given by the owner."""

    cik: str
    name: str
    exchange: str

    def __post_init__(self) -> None:
        if not _CIK.fullmatch(self.cik):
            raise ValueError(f"cik must be a 10-digit zero-padded string, got {self.cik!r}")
        for field_name in ("name", "exchange"):
            value = getattr(self, field_name)
            if not value.strip() or value != value.strip():
                raise ValueError(f"{field_name} must be non-blank and trimmed, got {value!r}")


@dataclass(frozen=True)
class BenchmarkBackfill:
    """`backfill_benchmark`'s outcome: the security, whether it was seeded, and one
    `SourceRun` per month fetched (none is written to `ingestion_runs`)."""

    symbol: str
    security_id: str
    seeded: bool
    runs: tuple[SourceRun, ...]

    @property
    def ok(self) -> bool:
        return all(run.status == OK for run in self.runs)

    @property
    def exit_code(self) -> int:
        """0 when every month is `ok`, else 1."""
        return 0 if self.ok else 1


def backfill_benchmark(
    settings: Settings,
    *,
    prices: PriceSource,
    symbol: str,
    since: date,
    seed: BenchmarkSeed | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> BenchmarkBackfill:
    """Seed (if missing) and backfill one configured benchmark; see the module
    docstring. Raises `ValueError` (before any fetch) for a symbol outside
    `benchmarks`, a missing benchmark with no `seed`, or a taken identity."""
    allowed = [*settings.benchmarks, *settings.index_check.check_only_symbols]
    if symbol not in allowed:
        raise ValueError(
            f"{symbol!r} is not a configured benchmark or check-only symbol ({', '.join(allowed)})"
        )
    if isinstance(since, datetime) or not isinstance(since, date):
        raise TypeError(f"since must be a date, got {since!r}")
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    if since < first_session(settings):
        raise ValueError(f"since {since} is before the calendar's first session")
    windows = month_windows(since, expected_session(now, settings))
    if not windows:
        raise ValueError(f"since {since} leaves no session to fetch")
    with open_for_write(settings) as conn:
        init_schema(conn)
        security_id, seeded = _seed_benchmark(conn, settings, symbol, seed, now)
    runs: list[SourceRun] = []
    for window in windows:
        run = _benchmark_chunk(settings, prices, security_id, since, window, clock)
        runs.append(run)
        if run.status != OK:
            break
    return BenchmarkBackfill(symbol, security_id, seeded, tuple(runs))


def _seed_benchmark(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    symbol: str,
    seed: BenchmarkSeed | None,
    now: datetime,
) -> tuple[str, bool]:
    """The one benchmark security listing `symbol`, seeded from `seed` if none does."""
    found = benchmark_candidates(conn, symbol)
    if len(found) > 1:
        raise BenchmarkIdentityError(
            f"benchmark {symbol} is ambiguous: securities {', '.join(found)} all list it"
        )
    if found:
        return found[0], False
    if seed is None:
        raise ValueError(
            f"benchmark {symbol} is not in the store; give its cik, name and exchange to seed it"
        )
    security_id = f"BENCH:{symbol}"
    start = first_session(settings)
    holders = ticker_holders(conn, symbol, start=start, through=None)
    taken = conn.execute(
        "SELECT count(*) FROM securities WHERE security_id = ?", [security_id]
    ).fetchone()
    if holders or (taken is not None and taken[0]):
        raise BenchmarkIdentityError(
            f"benchmark {symbol}: cannot seed {security_id}: "
            + (f"ticker held by {', '.join(holders)}" if holders else "the id is taken")
        )
    common = {"known_at": now, "ingested_at": now, "source": "config", "provenance": STATIC}
    insert_row(
        conn,
        "securities",
        {"security_id": security_id, "cik": seed.cik, "name": seed.name, "benchmark": True}
        | common,
    )
    insert_row(
        conn,
        "listings",
        {
            "security_id": security_id,
            "ticker": symbol,
            "exchange": seed.exchange,
            "class_title": None,
            "valid_from": start,
        }
        | common,
    )
    # As `store.classify` does for a seeded benchmark: an `etf` by config.
    insert_row(
        conn,
        "classifications",
        {"security_id": security_id, "sic": None, "security_type": "etf", "rule": _BENCH_RULE}
        | common,
    )
    return security_id, True


def _benchmark_chunk(
    settings: Settings,
    prices: PriceSource,
    security_id: str,
    since: date,
    window: tuple[date, date],
    clock: Callable[[], datetime],
) -> SourceRun:
    """One month of one benchmark: stale (nothing written) unless every session
    in `window` has a bar."""
    first, last = window
    cursor = f"benchmark={security_id};{_cursor(since, last)}"

    def outcome(status: str, rows: int, message: str) -> SourceRun:
        return SourceRun("alpaca", status, rows, cursor, _clean(message, settings))

    try:
        ids = [security_id]
        bars = [
            b
            for b in prices.bars(ids, first, last)
            if b.security_id == security_id and first <= b.session <= last
        ]
        # #1673: a spin-off is the benchmark's when it is the child or the
        # parent (`source_action_id`), as `corporate_actions` returns it.
        actions = [
            a
            for a in prices.corporate_actions(ids, first, last)
            if a.security_id in ids
            or (a.action_type is ActionType.SPINOFF and a.source_action_id in ids)
        ]
        with _read(settings) as conn:
            plan = _replay_plan(conn, actions, window)
        actions, covered = _replay_actions(prices, actions, window, plan)
        ingested_at = ensure_tz_aware_utc(clock(), field_name="clock()")
        have = {bar.session for bar in bars}
        days = (first + timedelta(days=n) for n in range((last - first).days + 1))
        gaps = [day for day in days if is_session(day) and day not in have]
        if gaps:
            shown = ", ".join(day.isoformat() for day in gaps[:10])
            return outcome(STALE, 0, f"{security_id} has no bar for {len(gaps)} sessions: {shown}")
        with open_for_write(settings) as conn:
            added = _add_rows(
                conn,
                "prices_daily",
                [_bar_row(bar, ingested_at) for bar in bars],
                ingested_at=ingested_at,
                current=True,
                where="AND session BETWEEN ? AND ?",
                params=[first, last],
            )
            added += _add_actions(conn, actions, window, ingested_at=ingested_at, covered=covered)
        return outcome(OK, added, f"{len(bars)} bars and {len(actions)} actions")
    except StoreLockedError as exc:
        return outcome(LOCKED, 0, str(exc))
    except Exception as exc:  # any source or parse failure halts the run
        return outcome(FAILED, 0, _with_frames(f"{type(exc).__name__}: {exc}", exc, settings))


#: `refetch_actions`' run mode (#3054); its committed months are `filled`, never `ok`.
ACTIONS_REFETCH = "actions_refetch"


class RefetchRefused(RuntimeError):
    """`refetch_actions` may not write: no open data release of that name."""


@dataclass(frozen=True)
class ActionsRefetch:
    """What `refetch_actions` added (or, dry, would add) per month, or over
    its one span (#3074)."""

    runs: tuple[SourceRun, ...]
    dry_run: bool
    #: Rows added (would be added) by action type, over every month run.
    added: tuple[tuple[str, int], ...] = ()
    #: Each row written (dry: that would be), `"<security> <type> <ex-date>
    #: <amount>"`, sorted: what the sitting reviews before the real run (#3074).
    rows: tuple[str, ...] = ()
    span: bool = False
    #: Collision rows (a new id on a type and ex-date the security already
    #: holds live) that no allow entry or reviewed `distinct` group covers
    #: (#3246): a real run writes none of a month holding one and fails; a
    #: dry run lists them here, not in `rows`.
    refused: tuple[str, ...] = ()
    #: With `skip_collisions` (#3484): the collision rows left unwritten (a dry
    #: run: that would be), same line format as `refused`. The stored row and
    #: its `known_at` are untouched.
    skipped: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """True when every month ran to its end (`filled`)."""
        return all(run.status == FILLED for run in self.runs)

    def summary(self) -> str:
        """One line for the terminal."""
        verb = "would add" if self.dry_run else "added"
        counts = ", ".join(f"{n} {kind}" for kind, n in self.added) or "nothing"
        unit = "span" if self.span else "month(s)"
        skips = f"; {len(self.skipped)} collision(s) skipped" if self.skipped else ""
        return f"actions refetch over {len(self.runs)} {unit}: {verb} {counts}{skips}"


def span_settings(settings: Settings, *, through: date, today: date) -> Settings:
    """`settings` with `alpaca.actions_process_lag_days` widened so a request
    for ex-dates up to `through` also asks every `process_date` up to `today`
    (#3074): never narrower than the configured lag. Alpaca filters on
    `process_date` (#101), so a record processed after `through` plus the
    configured lag (re-processed or loaded late) is in no month's answer;
    `refetch_actions(span=True)` asks with these settings. The lag only
    widens the request; the parse keeps splits and dividends by ex-date and
    stamps them by the first-seen proxy of the ex-date, as before."""
    alpaca = settings.alpaca
    lag = max(alpaca.actions_process_lag_days, (today - through).days)
    if lag == alpaca.actions_process_lag_days:
        return settings
    wide = alpaca.model_copy(update={"actions_process_lag_days": lag})
    return settings.model_copy(update={"alpaca": wide})


def refetch_actions(
    settings: Settings,
    *,
    prices: PriceSource,
    since: date,
    through: date,
    release: str,
    clock: Callable[[], datetime] = utc_now,
    dry_run: bool = False,
    securities: Collection[str] | None = None,
    span: bool = False,
    allow_collisions: Collection[tuple[str, date]] = (),
    skip_collisions: bool = False,
) -> ActionsRefetch:
    """Ask the source again for the splits and dividends of the committed
    months `since..through` (#3054), with no bars: a month the backfill
    resumed past keeps the actions its first fetch got, so an action the
    resolver of the day missed (a pre-rename symbol it never asked, before
    the alias) never arrives.

    `span` (#3074) asks once for the whole `since..through` instead of per
    month, for the named `securities` only (required: refused before any
    fetch without them), so a source built with `span_settings` (a
    process-date window reaching the run's day) answers each security's
    every symbol over the span in one request rather than the whole history
    once per month. Its run row's cursor names `span`. Writes, timing and the
    release rule are the month mode's.

    Per calendar month: the store's resolver and the window names at the
    clock (`_window_names`, the backfill's own fetch list; only `securities`
    of them when given), `prices.corporate_actions` with no store connection
    open, and `ingest._add_actions` in one write transaction, so an
    identity already stored adds nothing and every row keeps the source's
    timing rule (a first-seen row its first-seen proxy, a revision the
    clock). A real run writes only inside the open data release `release`
    (`repair.release_refusal`) and records one `ingestion_runs` row per
    month, mode `ACTIONS_REFETCH`, status `filled` (never `ok`); a dry run
    fetches the same and rolls every write and its run row back, so its
    counts are the run's. Halts at the first month that is not `filled`.

    A `collision` row (#3246: a new id on a security, type and ex-date that
    already holds a live identity, so the event would apply twice; #3304:
    also a new event that repeats a live one, same ex-date, type and amount
    or ratio, on another id of the same CIK) is
    refused unless its dividend is a `distinct` group of the reviewed list
    or an accepted recurring pair (`store.dividend_reviews`), or its `(security, ex-date)` is in
    `allow_collisions`: a dry run lists it in `ActionsRefetch.refused`; a
    real run asks every month first (a dry pass, `_refuse_ahead`, #3303) and
    refuses the whole run before writing any month, ending one `failed` run.

    `skip_collisions` (#3484): such an uncovered collision is instead left
    unwritten (the stored live row and its `known_at` stay), every other row
    writes, and each skipped row is listed in `ActionsRefetch.skipped`; no
    refusal, no pre-pass. A covered collision still writes."""
    if isinstance(since, datetime) or not isinstance(since, date):
        raise TypeError(f"since must be a date, got {since!r}")
    if isinstance(through, datetime) or not isinstance(through, date) or through < since:
        raise ValueError("through must be a date on or after since")
    if isinstance(securities, str):
        raise TypeError("securities must be a collection of ids, not one string")
    only = None if securities is None else frozenset(securities)
    if only is not None and not only:
        raise ValueError("securities, when given, must name at least one id")
    if span and only is None:
        raise ValueError("a span needs --security: it asks the whole history in one request")
    totals: Counter[str] = Counter()
    written: list[str] = []
    refused: list[str] = []
    skipped: list[str] = []
    runs: list[SourceRun] = []
    windows = [(since, through)] if span else month_windows(since, through)
    allowed = _allowed_collisions(allow_collisions)
    if not dry_run and not skip_collisions:
        # #3303: a real run asks every month first, as the dry run does, and
        # refuses the whole run before writing if any month would refuse.
        # #3312: the write reuses those answers, so each month is asked once.
        once = _AskedOnce(prices)
        asked = cast(PriceSource, once)
        early = _refuse_ahead(settings, asked, since, windows, release, clock, only, span, allowed)
        if early is not None:
            return early
        once.replay = True
        prices = asked
    for window in windows:
        run = _refetch_month(
            settings,
            prices,
            since,
            window,
            release,
            clock,
            dry_run,
            only,
            totals,
            written,
            span,
            allowed,
            refused,
            skipped if skip_collisions else None,
        )
        runs.append(run)
        if run.status != FILLED:
            break
    return ActionsRefetch(
        tuple(runs),
        dry_run,
        tuple(sorted(totals.items())),
        tuple(sorted(written)),
        span,
        tuple(sorted(refused)),
        tuple(sorted(skipped)),
    )


class _AskedOnce:
    """A `PriceSource` that remembers each `corporate_actions` answer, with
    the source's `resolution_summary()` after it, while `replay` is False
    and, once it is True, hands each remembered answer back once (then asks
    the source as before): the dry pass of a real `refetch_actions` run
    (#3303) feeds its write (#3312). `resolution_summary()` follows the last
    answer given, remembered or fresh, so each month reports its own counts.
    Every other call goes to the wrapped source."""

    def __init__(self, inner: PriceSource) -> None:
        self._inner = inner
        self._kept: dict[tuple[tuple[str, ...], date, date], tuple[list[CorporateAction], str]] = {}
        self._replayed: str | None = None
        self.replay = False

    def corporate_actions(
        self, security_ids: Sequence[str], start: date, end: date
    ) -> list[CorporateAction]:
        key = (tuple(security_ids), start, end)
        if self.replay and key in self._kept:
            got, self._replayed = self._kept.pop(key)
            return got
        self._replayed = None
        got = self._inner.corporate_actions(security_ids, start, end)
        if not self.replay:
            self._kept[key] = (list(got), self._inner.resolution_summary())
        return got

    def resolution_summary(self) -> str:
        if self.replay and self._replayed is not None:
            return self._replayed
        return self._inner.resolution_summary()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _refuse_ahead(
    settings: Settings,
    prices: PriceSource,
    since: date,
    windows: Sequence[tuple[date, date]],
    release: str,
    clock: Callable[[], datetime],
    only: frozenset[str] | None,
    span: bool,
    allowed: tuple[frozenset[tuple[str, date]], frozenset[tuple[str, date, float]]],
) -> ActionsRefetch | None:
    """The refusal of a real `refetch_actions` run, or None to go ahead (#3303).

    Skips a closed release (the real run refuses it), then runs every window
    as a dry run (every write and run row rolled back) and collects the
    collision rows no allow entry or reviewed group covers. Any: the run
    refuses before writing a month, returned as one `failed` run with the
    rows in `refused`. A window that fails otherwise (a source error) is
    left to the real run to report."""
    from tradepartner.repair import release_refusal

    with _read(settings) as conn:
        if release_refusal(conn, release) is not None:
            return None  # the real run records that refusal, before any fetch
    totals: Counter[str] = Counter()
    refused: list[str] = []
    unchecked = ""
    for window in windows:
        run = _refetch_month(
            settings,
            prices,
            since,
            window,
            release,
            clock,
            True,
            only,
            totals,
            [],
            span,
            allowed,
            refused,
        )
        if run.status != FILLED:
            unchecked = f"{run.chunk_cursor}: {run.message}"
            break
    if not refused and not unchecked:
        return None
    message = "nothing written in any month"
    if refused:
        message = (
            f"{len(refused)} collision row(s): a new id on a security, type and ex-date that "
            f"already holds a live one; {message}: {'; '.join(sorted(refused))}"
        )
    if unchecked:
        # A month that could not be asked leaves later months unchecked: refuse, don't half-write.
        message += f"; a month could not be checked ({unchecked})"
    failed = SourceRun(
        "alpaca", FAILED, 0, f"{ACTIONS_REFETCH};since={since};through={windows[-1][1]}", message
    )
    return ActionsRefetch((failed,), False, (), (), span, tuple(sorted(refused)))


def _allowed_collisions(
    allow: Collection[tuple[str, date]],
) -> tuple[frozenset[tuple[str, date]], frozenset[tuple[str, date, float]]]:
    """The collisions a refetch may write (#3246): the caller's
    `(security, ex-date)` allow entries, and the reviewed list's `distinct`
    dividend groups (two declared payments, both kept), as
    `(security, ex-date, amount)`."""
    from tradepartner.store.dividend_reviews import DISTINCT, reviewed_groups

    for entry in allow:
        sid, ex = entry
        if not sid or isinstance(ex, datetime) or not isinstance(ex, date):
            raise ValueError(f"allow_collisions entry must be (security, date), got {entry!r}")
    distinct = frozenset(g.key for g in reviewed_groups() if g.verdict == DISTINCT)
    return frozenset(allow), distinct


def _refetch_month(
    settings: Settings,
    prices: PriceSource,
    since: date,
    window: tuple[date, date],
    release: str,
    clock: Callable[[], datetime],
    dry_run: bool,
    only: frozenset[str] | None,
    totals: Counter[str],
    written: list[str],
    span: bool = False,
    allowed: tuple[frozenset[tuple[str, date]], frozenset[tuple[str, date, float]]] = (
        frozenset(),
        frozenset(),
    ),
    refused: list[str] | None = None,
    skipped: list[str] | None = None,
) -> SourceRun:
    """One month (or the one span) of `refetch_actions`; adds the rows it
    moved to `totals` and names each row written in `written`."""
    from tradepartner.repair import RepairRefused, refuse_inside_open_window, release_refusal

    prepared: dict[str, Any] = {}
    started = ensure_tz_aware_utc(clock(), field_name="clock()")

    def prepare() -> None:
        with _read(settings) as conn:
            # Refused before any fetch; checked again under the write lock.
            if not dry_run and (why := release_refusal(conn, release)) is not None:
                raise RefetchRefused(why)
            resolver = store_resolver(conn, started, settings)
            ids = _window_names(conn, started, window, settings, resolver)[0]
        wanted = sorted(set(ids) & only) if only is not None else sorted(ids)
        fetched = prices.corporate_actions(wanted, *window) if wanted else []
        # Splits and dividends only: spin-offs keep their own path (#3053 item 2).
        actions = [a for a in fetched if a.action_type in (ActionType.SPLIT, ActionType.DIVIDEND)]
        with _read(settings) as conn:
            plan = _replay_plan(conn, actions, window)
        prepared["actions"], prepared["covered"] = _replay_actions(prices, actions, window, plan)
        prepared["names"] = len(wanted)

    def write(conn: duckdb.DuckDBPyConnection, _run_id: str) -> tuple[int, str]:
        if not dry_run and (why := release_refusal(conn, release)) is not None:
            raise RefetchRefused(why)
        try:  # a refetch rewrites past reads of its months (#3330), dry runs too
            refuse_inside_open_window(conn, [a.ex_date for a in prepared["actions"]])
        except RepairRefused as exc:
            raise RefetchRefused(str(exc)) from exc
        before = _action_counts(conn)
        stats: dict[str, int] = {}
        stamp = ensure_tz_aware_utc(clock(), field_name="clock()")
        prior_stamp = conn.execute(
            "SELECT count(*) FROM corporate_actions WHERE ingested_at = ?", [stamp]
        ).fetchone()
        if skipped is not None and prior_stamp is not None and prior_stamp[0]:
            raise ValueError(
                f"refetch-actions skip-collisions stamp {stamp.isoformat()} already holds rows"
            )

        def add(actions: Sequence[CorporateAction]) -> int:
            return _add_actions(
                conn,
                actions,
                window,
                ingested_at=stamp,
                covered=prepared["covered"],
                stats=stats,
            )

        added = add(prepared["actions"])
        lines, blocked, drop = _rows_written(conn, stamp, allowed)
        if skipped is not None and blocked:
            # #3484: undo this write whole (every row it stamped), then write
            # again without the collision actions: a skipped row must not leave
            # its side effects (a cancel of a stored key) behind.
            conn.execute("DELETE FROM corporate_actions WHERE ingested_at = ?", [stamp])
            stats.clear()
            # Every revision of a skipped id goes with it (not only the one
            # that collided); an id-less action is matched by type and ex-date.
            ids = {(sid, src) for sid, _k, _e, src in drop if src}
            keys = {(sid, kind, ex) for sid, kind, ex, src in drop if not src}
            keep = [
                a
                for a in prepared["actions"]
                if (a.security_id, a.source_action_id) not in ids
                and (
                    a.source_action_id
                    or (a.security_id, a.action_type.value, a.ex_date) not in keys
                )
            ]
            added = add(keep)
            lines, again, _ = _rows_written(conn, stamp, allowed)
            if again:
                raise ValueError("a collision row survived its own removal")
            skipped.extend(blocked)
        moved = _action_counts(conn) - before
        if skipped is None and refused is not None:
            refused.extend(blocked)
        if blocked and not dry_run and skipped is None:
            raise ValueError(
                f"{len(blocked)} collision row(s): a new id on a security, type and ex-date "
                f"that already holds a live one; nothing written: {'; '.join(blocked)}"
            )
        # A dry run's refused rows would not be written: they are not "would add".
        moved.subtract(Counter(line.split()[2] for line in (blocked if skipped is None else ())))
        totals.update(+moved)
        written.extend(lines)
        by_type = ", ".join(f"{kind}={n}" for kind, n in sorted(moved.items())) or "none"
        extra = "".join(f"; {key}={value}" for key, value in sorted(stats.items()))
        message = (
            f"{window[0]}..{window[1]}: {len(prepared['actions'])} action(s) for "
            f"{prepared['names']} names; added {by_type}; release {release}{extra}"
        )
        if resolution := prices.resolution_summary():
            message += f"; {resolution}"
        return added, message

    return _run_source(
        "alpaca",
        write,
        settings,
        started,
        clock,
        f"{ACTIONS_REFETCH};{'span;' if span else ''}since={since};through={window[1]}",
        dry_run,
        mode=ACTIONS_REFETCH,
        prepare=prepare,
        success_status=FILLED,
    )


def _rows_written(
    conn: duckdb.DuckDBPyConnection,
    stamp: datetime,
    allowed: tuple[frozenset[tuple[str, date]], frozenset[tuple[str, date, float]]] = (
        frozenset(),
        frozenset(),
    ),
) -> tuple[list[str], list[str], set[tuple[str, str, date, str]]]:
    """The `corporate_actions` rows this write stamped at `stamp`, one line
    each: `"<tag> <security> <type> <ex-date> <amount> known_at=<stamp>"`
    with the exact stored amount (#3074 review). The tag is `revision` when
    the row's identity (#108: the source id, else security, type and
    ex-date) was stored before; `collision` when it is new but another live
    identity of the security already holds that type and ex-date, or (#3304)
    a live event stored before this write on another id of the same CIK
    holds that type, ex-date and amount or ratio (a source re-issuing an
    event under a new id would apply it twice); else `new`.
    Returns the lines to write, the lines refused (#3246), and the refused
    rows' source identities: a live `collision` that `allowed`
    (`_allowed_collisions`) does not cover."""
    allow_pairs, distinct = allowed
    rows = conn.execute(
        """
        WITH ident AS (
            SELECT *, CASE WHEN coalesce(source_action_id, '') <> '' THEN source_action_id
                      ELSE action_type || '|' || CAST(ex_date AS VARCHAR) END AS key
            FROM corporate_actions
        ),
        latest AS (
            SELECT * FROM ident
            QUALIFY row_number() OVER (
                PARTITION BY security_id, key ORDER BY ingested_at DESC, known_at DESC
            ) = 1
        ),
        ciks AS (
            SELECT security_id, cik FROM securities
            QUALIFY row_number() OVER (PARTITION BY security_id ORDER BY known_at DESC) = 1
        )
        SELECT w.security_id, w.action_type, w.ex_date, w.ratio_or_amount, w.cancelled,
               w.known_at, coalesce(w.source_action_id, ''),
               EXISTS (
                   SELECT 1 FROM ident o
                   WHERE o.security_id = w.security_id AND o.key = w.key
                     AND o.ingested_at < w.ingested_at
               ) AS revision,
               EXISTS (
                   SELECT 1 FROM latest l
                   WHERE l.security_id = w.security_id AND l.action_type = w.action_type
                     AND l.ex_date = w.ex_date AND l.key <> w.key AND NOT l.cancelled
               ) AS same_id,
               EXISTS (
                   SELECT 1 FROM latest l
                   JOIN ciks lc ON lc.security_id = l.security_id
                   WHERE lc.cik = (SELECT cik FROM ciks WHERE security_id = w.security_id)
                     AND l.security_id <> w.security_id AND l.action_type = w.action_type
                     AND l.ex_date = w.ex_date AND NOT l.cancelled
                     AND abs(l.ratio_or_amount - w.ratio_or_amount) < 1e-9
                     AND l.ingested_at < w.ingested_at
               ) AS same_cik,
               (
                   SELECT count(*) FROM latest l
                   WHERE l.security_id = w.security_id AND l.action_type = w.action_type
                     AND l.ex_date = w.ex_date AND NOT l.cancelled
               ) AS live
        FROM ident w WHERE w.ingested_at = ?
        ORDER BY 1, 2, 3, 6
        """,
        [stamp],
    ).fetchall()
    from tradepartner.store.asof import live_actions_as_of
    from tradepartner.store.dividend_reviews import (
        equal_amount_groups,
        recurring_pairs,
        reviewed_groups,
    )

    # Classify the complete live day after the tentative write. The same
    # as-of rule used by health checks the size, amount and start date; a
    # third identity or a different amount cannot inherit a pair's allowance.
    pair_ids = {entry.security_id for entry in recurring_pairs()}
    pair_ids.intersection_update(sid for sid, kind, *_ in rows if kind == ActionType.DIVIDEND)
    recurring_distinct = (
        {
            group.key
            for group in equal_amount_groups(
                live_actions_as_of(conn, stamp, sorted(pair_ids)), reviewed_groups()
            )
            if group.group_class == "accepted"
        }
        if pair_ids
        else set()
    )
    lines: list[str] = []
    blocked: list[str] = []
    blocked_identities: set[tuple[str, str, date, str]] = set()
    for (
        sid,
        kind,
        ex,
        amount,
        cancelled,
        known_at,
        source_id,
        revision,
        same_id,
        same_cik,
        live,
    ) in rows:
        collision = same_id or same_cik
        tag = "revision" if revision else "collision" if collision else "new"
        line = (
            f"{tag} {sid} {kind} {ex} {amount!r}{' cancelled' if cancelled else ''} "
            f"known_at={known_at.astimezone(UTC).isoformat()}"
        )
        covered = (sid, ex) in allow_pairs or (
            # A reviewed group was judged as exactly two identities: a third is not covered.
            kind == ActionType.DIVIDEND
            and (sid, ex, float(amount)) in (distinct | recurring_distinct)
            and (live <= REVIEWED_IDENTITIES or not same_id)
        )
        if tag == "collision" and not cancelled and not covered:
            blocked.append(line)
            blocked_identities.add((sid, kind, ex, source_id))
        else:
            lines.append(line)
    return lines, blocked, blocked_identities


def _action_counts(conn: duckdb.DuckDBPyConnection) -> Counter[str]:
    rows = conn.execute(
        "SELECT action_type, count(*) FROM corporate_actions GROUP BY action_type"
    ).fetchall()
    return Counter({str(kind): int(n) for kind, n in rows})
