"""`tradepartner maintain`: the unit queue, priority order, yield loop, adoption and
heartbeat (data processing v2, DP6; spec `docs/specs/data-processing-v2.md`, #4035).

A run works through stale and pending units in small batches and can be stopped at
any point: every batch commits whole (`ingest_units.run_batch`), so a rerun picks up
where the last one stopped (P2).

- **Index quarters first.** Each `(index, quarter)` unit that is pending or built
  under other index rules is read by the seed's own chunk path
  (`ingest._prepare_index` outside the lock, `ingest._write_index_state` under it),
  with its ledger row in the same transaction. A `done` quarter at today's index
  rules is current here: keeping a quarter's files fresh is the nightly's work.
- **The refusal.** With no committed index quarter the run refuses (#4067 item 4):
  `ingest_units._write` compares snapshot ids, and both are None on an unseeded store.
- **FSN refresh before any skip check** (#4067 item 3): the adapter's FSN periods are
  refreshed once, before the staleness scan, so a period published since the last
  fetch is in every scan clock of the run.
- **The scan.** `work_units.scan_index` over every CIK of `filing_index`, then
  `ingest_units.unit_digests` (one `stat` per cache file); the queue is every CIK
  whose unit is stale or pending in a selected stage (req 3, P1).
- **Priority (req 11).** Coupling components (`store.coupling`) of the queue, the
  components of `touched` CIKs first, then those holding a priced CIK
  (`store.sec_forms.priced_ciks`), then the rest, each group by least CIK.
- **Yielding (req 8, #4047).** Between batches no connection is held. A batch starts
  only when no live process waits on the store (`store.db.live_waiters`) and no
  quiet interval (`store.yielding.may_start_batch`) is open now **or opens within
  the batch's horizon** (`maintenance.batch_max_seconds`, or the longest batch this
  run has seen if longer), so a batch cannot run into an interval's start. While it
  may not start, the run waits with the heartbeat kept fresh; `--max-minutes`
  ending inside a pause stops it `paused_quiet`.
- **Disk floor (req 12).** Before each batch and quarter: below
  `ingest.min_free_disk_gb + maintenance.disk_headroom_gb` the run stops
  `paused_disk` and writes no partial unit.
- **DuckDB caps (req 12, #4067 item 6).** Every connection the run opens carries
  `maintenance`'s caps. DuckDB applies a `SET memory_limit` to the whole database
  instance of the process, so `maintain` runs only as its own command, never inside
  a daily job's process.
- **A fresh adapter every `RENEW_SOURCE_BATCHES` batches** when the caller passes
  `renew`: the adapter's per-CIK memos live as long as it does (P3).
- **The closing row.** One `edgar_units` run row (`mode = 'maintain'`) closes the
  run with its status (`ok`, `partial`, `paused_quiet`, `paused_disk`, `failed`,
  `locked`), the units by stage, peak RSS, the longest write and read holds and the
  temp bytes. It is skipped when a waiter or quiet interval is open at the end.
- **The legacy row (req 15).** When the run ends with every index quarter and every
  per-CIK unit complete at today's rules (current; or `done` with `RETRY_DIGEST`,
  #2629's every-night rules the legacy nightly applies itself; or fenced; or `failed`
  past its retry cap, #4072: one bad CIK never holds the gate, its CIK rides
  `filename_incomplete` like a `RETRY_DIGEST` one and the count is reported), and the
  legacy fingerprint gate is closed, it writes the `ok` `edgar_index` row a seed's
  final pass writes (`rule_fingerprint`, the snapshot and touch cursor), so a
  flag-off nightly finds an open gate.
- **Adoption** (`adopt`, spec "Migration" 1-3, one-time and idempotent): index
  quarters only where the store proves them (a covering `ok` row or a naming
  `partial` row whose `rule_fingerprint` equals today's hash, and stored file rows),
  every derived unit of a CIK with stored rows as `UNKNOWN_DIGEST` (stale), the rest
  pending. It writes only ledger rows a key does not have yet, and one run row.

These are current-state reads and scheduling (req 13): nothing here is read by a
backtest, and no row it writes carries a `known_at`.
"""

from __future__ import annotations

import json
import math
import re
import time
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import duckdb

from tradepartner import ingest as _ingest
from tradepartner import ingest_units as units
from tradepartner.adapters.filings import CompanySnapshotEntry, FilingSource
from tradepartner.config import Settings
from tradepartner.ingest_status import FAILED, LOCKED, OK
from tradepartner.progress import Progress, ResourceProbe, peak_rss_bytes
from tradepartner.store import coupling, work_units
from tradepartner.store.build_fingerprint import (
    build_fingerprint,
    prior_statement_digests,
    stage_rules_digests,
)
from tradepartner.store.db import (
    StoreLockedError,
    live_waiters,
    open_for_write,
    open_read_only,
    utc_now,
)
from tradepartner.store.filing_index import snapshot_id as index_snapshot_id
from tradepartner.store.registry import store_max_ingested_at
from tradepartner.store.schema import init_schema
from tradepartner.store.sec_forms import priced_ciks
from tradepartner.store.work_units import (
    PER_CIK_STAGES,
    RETRY_DIGEST,
    UNKNOWN_DIGEST,
    ScanClock,
    UnitRow,
)
from tradepartner.store.yielding import may_start_batch
from tradepartner.timeutil import ensure_tz_aware_utc

#: Every stage `maintain` runs (the SEC-forms stages are DP9's, `cross` closes a run).
STAGES: tuple[str, ...] = ("index", *PER_CIK_STAGES)
#: `ingestion_runs.mode` of a maintain run's rows, and of adoption's one row.
MODE = "maintain"
ADOPT_MODE = "adopt"
#: Run statuses beyond `ok`, `failed` and `locked` (spec "Data / interfaces").
PARTIAL = "partial"
PAUSED_QUIET = "paused_quiet"
PAUSED_DISK = units.PAUSED_DISK
REFUSED = "refused"
#: How often a paused run looks again: a waiter clears in seconds, a quiet interval
#: in hours. Polling cadence, not a limit; nothing is held while it sleeps.
WAITER_POLL_SECONDS = 5.0
QUIET_POLL_SECONDS = 60.0
#: The step at which a batch's horizon is checked against the quiet intervals: well
#: under the shortest interval a config can hold (one minute).
HORIZON_STEP_SECONDS = 30.0
#: Consecutive `locked` attempts at one batch before the run stops `locked`.
MAX_LOCKED_RETRIES = 3
#: Batches one adapter serves before `renew` replaces it: the adapter keeps per-CIK
#: memos for its whole life (`_submissions`, header text, statement keys), so one adapter
#: over 58k CIKs grows with the store. Each batch's failures are recorded at its commit,
#: so a fresh adapter loses nothing; renewing costs one FSN validator pass.
RENEW_SOURCE_BATCHES = 25


class _Stop(Exception):
    """A run-wide read phase stopped (its deadline passed while a job waited)."""

    def __init__(self, status: str) -> None:
        super().__init__(status)
        self.status = status


_QUARTER = re.compile(r"^(\d{4})Q([1-4])$")
_FINGERPRINT = re.compile(r"rule_fingerprint: ([0-9a-f]+)")


# --- connections, the clock and the edges ---------------------------------------------


def _reader(
    settings: Settings,
    probe: ResourceProbe | None = None,
    gate: Callable[[], None] | None = None,
) -> units.Connect:
    """Short, budgeted read-only connections (req 7, 12); each hold goes to `probe`.
    `gate` runs before each one opens: the run's waiter check, so a run-wide read
    phase (the scan's slices) steps aside for a daily job between connections."""
    budget = settings.maintenance

    @contextmanager
    def connect() -> Iterator[duckdb.DuckDBPyConnection]:
        if gate is not None:
            gate()
        with open_read_only(settings, retry=True) as conn:
            started = time.monotonic()
            try:
                work_units.configure_budget(
                    conn,
                    memory_limit=budget.duckdb_memory_limit,
                    threads=budget.duckdb_threads,
                    temp_limit=budget.duckdb_temp_limit,
                )
                yield conn
            finally:
                if probe is not None:
                    probe.record_hold("read", time.monotonic() - started)

    return connect


@dataclass(frozen=True)
class Edges:
    """The run's outside world, replaceable in tests: the wall clock the quiet
    intervals are read against, the waiter pids, sleeping and the monotonic clock."""

    now: Callable[[], datetime] = utc_now
    waiters: Callable[[Settings], Collection[int]] = live_waiters
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic


def yield_reason(
    now: datetime, settings: Settings, waiters: Collection[int], horizon_seconds: float
) -> str | None:
    """Why a batch may not start at `now`, or None when it may (req 8, #4047; pure
    apart from the calendar): `waiter` with a live waiter; `quiet` when a quiet
    interval is open at any point from `now` to `now + horizon_seconds`, checked at
    `HORIZON_STEP_SECONDS` steps and at the horizon's end, so a batch that runs as
    long as its horizon never runs into an interval's start."""
    if waiters:
        return "waiter"
    end = now + timedelta(seconds=max(horizon_seconds, 0.0))
    at = now
    while True:
        if not may_start_batch(at, settings, ()):
            return "quiet"
        if at >= end:
            return None
        at = min(at + timedelta(seconds=HORIZON_STEP_SECONDS), end)


# --- the result -----------------------------------------------------------------------


@dataclass
class MaintainResult:
    """One run's outcome: its status, the work it did and the closing row's text."""

    status: str
    message: str = ""
    quarters: int = 0
    batches: list[units.BatchOutcome] = field(default_factory=list)
    skipped_batches: int = 0
    queued: dict[str, int] = field(default_factory=dict)
    legacy_row: bool = False
    failed_past_cap: int = 0
    dry_run: bool = False
    scoped: str = ""

    @property
    def exit_code(self) -> int:
        """0 for a run that did its work or paused for the daily jobs, 1 otherwise."""
        return 0 if self.status in (OK, PARTIAL, PAUSED_QUIET) else 1


# --- the index quarters ---------------------------------------------------------------


def quarter_key(year: int, number: int) -> str:
    """The `index` unit key of a quarter: `2026Q4`."""
    return f"{year}Q{number}"


def quarter_digest(conn: duckdb.DuckDBPyConnection, key: str) -> str | None:
    """The `index` unit's input digest from the quarter's stored index files, or
    None when the store holds none (`work_units.quarter_digest`)."""
    found = _QUARTER.match(key)
    if found is None:
        raise ValueError(f"not a quarter key: {key!r}")
    return work_units.quarter_digest(conn, int(found.group(1)), int(found.group(2)))


def index_queue(
    conn: duckdb.DuckDBPyConnection, settings: Settings, now: datetime
) -> list[tuple[int, int]]:
    """The quarters to read, oldest first: no ledger row, a row not `done`, or one
    built under other index rules."""
    rules = stage_rules_digests(settings)["index"]
    rows = work_units.read_units(conn, "index")
    out = []
    for year, number in _ingest._index_quarters(settings.edgar.index_first_year, now):
        row = rows.get(quarter_key(year, number))
        if row is None or row.status != "done" or row.rules_digest != rules:
            out.append((year, number))
    return out


def _budget(conn: duckdb.DuckDBPyConnection, settings: Settings) -> None:
    budget = settings.maintenance
    work_units.configure_budget(
        conn,
        memory_limit=budget.duckdb_memory_limit,
        threads=budget.duckdb_threads,
        temp_limit=budget.duckdb_temp_limit,
    )


def run_quarter(
    settings: Settings,
    source: FilingSource,
    quarter: tuple[int, int],
    clock: Callable[[], datetime],
) -> _ingest.SourceRun:
    """Read one index quarter by the seed's chunk path and commit it with its
    `(index, quarter)` ledger row in one transaction (req 2): an `edgar_index`
    `partial` row in `mode = 'maintain'`, so the legacy seed's resume never reads it."""
    key = quarter_key(*quarter)
    held: dict[str, _ingest._IndexBatch] = {}
    rules = stage_rules_digests(settings)["index"]

    def prepare() -> None:
        now = ensure_tz_aware_utc(clock(), field_name="clock()")
        held["batch"] = _ingest._prepare_index(settings, source, now, quarter_filter=quarter)

    def work(conn: duckdb.DuckDBPyConnection, run_id: str) -> tuple[int, str]:
        _budget(conn, settings)
        batch = held["batch"]
        at = ensure_tz_aware_utc(clock(), field_name="clock()")
        latest = store_max_ingested_at(conn)
        if latest is not None and at <= latest:
            raise ValueError(
                f"quarter clock {at.isoformat()} is not later than the store's latest "
                f"ingested_at {latest.isoformat()}; refusing to back-date"
            )
        added, counts = _ingest._write_index_state(conn, batch, at, run_id, mode=MODE)
        digest = quarter_digest(conn, key) or UNKNOWN_DIGEST
        work_units.record_units(
            conn, [UnitRow("index", key, digest, rules, "done", added, run_id, at)]
        )
        head = _ingest._index_head(settings, batch.provenance)
        return added, f"{head}; files_read: {len(batch.files)}; {counts}"

    return _ingest._run_source(
        "edgar_index",
        work,
        settings,
        ensure_tz_aware_utc(clock(), field_name="clock()"),
        clock,
        key,
        False,
        mode=MODE,
        prepare=prepare,
        success_status=PARTIAL,
    )


# --- the scan, the queue and the priority order ---------------------------------------


def _refresh_fsn(source: object, connect: units.Connect, holds: list[float]) -> None:
    """Refresh the adapter's FSN periods once, before any skip check (#4067 item 3),
    and on every renewed adapter. The adapter reads the stored index through short
    connections; the bound stored index stands in for the full `filing_index()` walk
    `_ensure_fsn` otherwise asks for first (#4079), so no index is walked or read whole."""
    unwrapped: object = _ingest._unwrap(cast(FilingSource, source))
    ensure = getattr(unwrapped, "_ensure_fsn", None)
    if not callable(ensure):
        return
    bind = getattr(unwrapped, "use_index", None)
    if callable(bind):
        bind(
            cast(duckdb.DuckDBPyConnection, work_units.ReadProxy(connect, holds)),
            touched_ciks=frozenset(),
        )
        from_store = getattr(unwrapped, "index_from_store", None)
        if callable(from_store):
            from_store()
    ensure()


@dataclass(frozen=True)
class Scan:
    """The run's staleness scan: every CIK's digests and each stage's queue."""

    clock: ScanClock
    ciks: frozenset[str]
    digests: dict[str, dict[str, str]]
    stale: dict[str, frozenset[str]]
    #: statements units built under an earlier tag generation that carry none of the
    #: appended tags (key to the digest it was built under), counted current (#4221).
    equivalent: dict[str, str] = field(default_factory=dict)
    #: stale or pending statements units of CIKs the cached companyfacts zip has no
    #: member for: nothing to derive, so closed without a batch and not queued (#4221).
    closable: frozenset[str] = frozenset()


def _companyfacts_zip(source: object) -> Path | None:
    """The cached companyfacts zip when it is the run's only company-facts source
    (`--bulk-from-cache`), else None: an API-backed run may hold facts the zip lacks."""
    cache = getattr(source, "_cache", None)
    if not getattr(source, "_reuse_cached", False) or not isinstance(cache, Path):
        return None
    path = cache / "bulk" / "companyfacts.zip"
    return path if work_units.zip_members(path) else None


def scan(
    settings: Settings,
    source: object,
    snapshot: Sequence[CompanySnapshotEntry],
    now: datetime,
    connect: units.Connect,
    stages: Collection[str],
) -> Scan:
    """Every CIK's input digests and the stale or pending keys of each selected
    per-CIK stage (req 3); a key the scan cannot read is left out."""
    unwrapped: object = _ingest._unwrap(cast(FilingSource, source))
    clock = ScanClock(
        now,
        work_units.settled_through(now, settings.edgar.index_settle_days),
        units._fsn_starts(unwrapped),
    )
    signals = work_units.scan_index(
        connect, clock, slice_ciks=settings.maintenance.batch_ciks
    ).signals
    ciks = frozenset(signals)
    digests = units.unit_digests(settings, unwrapped, ciks, clock, signals, snapshot, connect)
    rules = stage_rules_digests(settings)
    stale: dict[str, frozenset[str]] = {}
    equivalent: dict[str, str] = {}
    zip_path = _companyfacts_zip(unwrapped) if "statements" in stages else None
    rows: dict[str, UnitRow] = {}
    with connect() as conn:
        if zip_path is not None:
            rows = work_units.read_units(conn, "statements")
    prior = prior_statement_digests(settings) if zip_path is not None else {}
    if zip_path is not None and prior:  # the zip read runs with no connection held
        accepted = {c: sig.last_accepted for c, sig in signals.items()}
        equivalent = work_units.rules_equivalent(
            rows,
            prior,
            lambda keys, tags: work_units.zip_carriers(zip_path, keys, tags, accepted),
        )
    with connect() as conn:
        for stage in PER_CIK_STAGES:
            if stage in stages:
                same = equivalent if stage == "statements" else {}
                found = work_units.stale_units(
                    conn, stage, digests[stage], rules[stage], now, same.keys()
                )
                stale[stage] = found & ciks
    closable: frozenset[str] = frozenset()
    if zip_path is not None and "statements" in stale:
        absent = units.companyfacts_absent(
            unwrapped,
            work_units.zip_members(zip_path),
            signals,
            getattr(unwrapped, "_statement_cache_path", None),
            ciks,
        )
        # A retry or failed unit is asked again by the next run that can reach the API.
        closable = frozenset(
            cik
            for cik in stale["statements"] & absent
            if (row := rows.get(cik)) is None
            or (row.status != "failed" and row.input_digest != RETRY_DIGEST)
        )
        stale["statements"] = stale["statements"] - closable
    return Scan(clock, ciks, digests, stale, equivalent, closable)


def order_components(
    found: Sequence[frozenset[str]],
    *,
    touched: Collection[str] = (),
    priced: Collection[str] = (),
) -> list[frozenset[str]]:
    """Req 11's order (pure): components holding a touched CIK, then those holding a
    priced CIK, then the rest; each group by least CIK. Nothing is dropped."""
    touched_set, priced_set = frozenset(touched), frozenset(priced)

    def rank(component: frozenset[str]) -> tuple[int, str]:
        group = 0 if component & touched_set else 1 if component & priced_set else 2
        return group, min(component)

    return sorted(found, key=rank)


def _predicted(connect: units.Connect, ciks: Collection[str]) -> dict[str, int]:
    """The queue's predicted rows: one short connection, one grouped read (#4075)."""
    with connect() as conn:
        return work_units.predicted_rows(conn, ciks)


# --- legacy completeness and its row (req 15) -----------------------------------------


def legacy_complete(
    settings: Settings,
    conn: duckdb.DuckDBPyConnection,
    digests: Mapping[str, Mapping[str, str]],
    now: datetime,
) -> bool:
    """Whether every index quarter and every per-CIK unit of `digests` is complete at
    today's rules: `done` and current, or `done` with `RETRY_DIGEST` (the legacy
    nightly re-reads those every night itself), or `fenced` and current. A pending,
    stale, adopted or backing-off unit keeps the legacy gate closed; a unit `failed`
    past its retry cap does not (#4072)."""
    if index_queue(conn, settings, now):
        return False
    rules = stage_rules_digests(settings)
    for stage in PER_CIK_STAGES:
        rows = work_units.read_units(conn, stage)
        for cik, digest in digests[stage].items():
            row = rows.get(cik)
            if row is None or row.rules_digest != rules[stage]:
                return False
            if row.status == "done" and row.input_digest in (digest, RETRY_DIGEST):
                continue
            if row.status == "fenced" and row.input_digest == digest:
                continue
            if work_units.failed_past_cap(row):  # #4072: counted, never blocking
                continue
            return False
    return True


def failed_past_cap_ciks(conn: duckdb.DuckDBPyConnection) -> set[str]:
    """The CIKs with a per-CIK unit `failed` past its retry cap (#4072)."""
    return {cik for stage in PER_CIK_STAGES for cik in work_units.failed_past_cap_keys(conn, stage)}


def legacy_gate_open(conn: duckdb.DuckDBPyConnection, settings: Settings) -> bool:
    """Whether today's (flag-off) nightly gate would open on this store."""
    try:
        _ingest._index_gate_conn(conn, settings)
    except ValueError:
        return False
    return True


def _legacy_cursor(
    settings: Settings, source: FilingSource, now: datetime, retry: Collection[str]
) -> str:
    """The cursor a seed's final `ok` row carries: the last quarter, the snapshot
    values and the touch state the flag-off nightly diffs against."""
    unwrapped = _ingest._unwrap(source)
    state = _ingest._index_touch_state(
        settings, unwrapped, now, None, {}, SimpleNamespace(listings=())
    )
    touch: dict[str, Any] = {
        key: state[key]
        for key in ("failures", "fsn_periods", "lag_start", "filename_incomplete")
        if key in state
    }
    # Every `RETRY_DIGEST` CIK is re-asked by the flag-off nightly too (a superset of
    # the filename-incomplete CIKs: only ever more touched, never fewer).
    touch = _ingest._touch_after_build(settings, unwrapped, touch, sorted(retry))
    quarters = _ingest._index_quarters(settings.edgar.index_first_year, now)
    last = quarter_key(*quarters[-1]) if quarters else ""
    snapshot = _ingest._snapshot_values(list(source.companies_snapshot()))
    return _ingest._index_run_cursor(settings, last, snapshot, touch)


def store_version(conn: duckdb.DuckDBPyConnection) -> tuple[str | None, int | None]:
    """The index snapshot id and writer version (`ingest_units._write`'s check)."""
    return index_snapshot_id(conn), _ingest._writer_version(conn)


def write_legacy_row(
    settings: Settings,
    source: FilingSource,
    clock: Callable[[], datetime],
    digests: Mapping[str, Mapping[str, str]],
    version: tuple[str | None, int | None],
) -> bool:
    """Write the legacy-compatible `ok` `edgar_index` row (req 15) when every unit is
    complete and the legacy gate is closed; re-checked under the write lock, where
    the index snapshot id and writer version must still be `version`, the ones read
    before the scan that built `digests` (else another writer moved the store and
    the digests may miss its rows). Returns whether a row was written."""
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    with _reader(settings)() as conn:
        retry = {
            row.unit_key
            for stage in PER_CIK_STAGES
            for row in work_units.read_units(conn, stage).values()
            if row.input_digest == RETRY_DIGEST
        } | failed_past_cap_ciks(conn)  # #4072: asked again by the flag-off nightly
    cursor = _legacy_cursor(settings, source, now, retry)
    with open_for_write(settings) as conn:
        _budget(conn, settings)
        if store_version(conn) != version:
            return False
        if not failed_past_cap_ciks(conn) <= retry:  # one failed since the cursor was built
            return False
        if legacy_gate_open(conn, settings) or not legacy_complete(settings, conn, digests, now):
            return False
        run = _ingest.SourceRun(
            "edgar_index",
            OK,
            0,
            cursor,
            _ingest._index_run_message(settings, "units complete", 0),
        )
        _ingest.write_run(conn, uuid.uuid4().hex, now, clock(), run, MODE)
    return True


# --- the run --------------------------------------------------------------------------


def _eta(done: int, total: int, seconds: float) -> str:
    if done <= 0 or seconds <= 0:
        return "?"
    left = (total - done) * seconds / done
    return str(timedelta(seconds=round(left)))


@dataclass
class _Run:
    """One run's mutable state: the edges, the deadline and the measurements."""

    settings: Settings
    edges: Edges
    probe: ResourceProbe
    progress: Progress
    echo: Callable[[str], None]
    deadline: float | None
    started: float
    horizon: float
    done: int = 0
    total: int = 0
    units_by_stage: dict[str, int] = field(default_factory=dict)
    renew: Callable[[], FilingSource] | None = None
    renewed: list[FilingSource] = field(default_factory=list)

    def expired(self) -> bool:
        return self.deadline is not None and self.edges.monotonic() >= self.deadline

    def wait_for_waiters(self) -> None:
        """Before each read connection of a run-wide phase: sleep while a daily job
        waits on the store; raise `_Stop` when the deadline passes meanwhile."""
        while self.edges.waiters(self.settings):
            if self.expired():
                raise _Stop(PAUSED_QUIET)
            self.progress.tick(self.done, self.total)
            self.edges.sleep(WAITER_POLL_SECONDS)

    def wait_turn(self, resume: str = "batches") -> str | None:
        """Block until a batch may start (None), or return the status that stops the
        run: `partial` when the deadline passed first, `paused_quiet` when it passed
        during a pause. No connection is held while it waits."""
        paused = False
        while True:
            if self.expired():
                return PAUSED_QUIET if paused else PARTIAL
            reason = yield_reason(
                self.edges.now(), self.settings, self.edges.waiters(self.settings), self.horizon
            )
            if reason is None:
                if paused:
                    self.progress.phase(resume, self.done, self.total)
                return None
            if not paused:
                self.progress.phase(f"paused ({reason})", self.done, self.total)
                self.echo(f"maintain: paused ({reason})")
                paused = True
            self.progress.tick(self.done, self.total)  # keeps the heartbeat fresh
            self.edges.sleep(QUIET_POLL_SECONDS if reason == "quiet" else WAITER_POLL_SECONDS)

    def heartbeat(self, label: str, ciks: int, outcome: str, seconds: float) -> None:
        """One #4005 line per batch: done/total, rate and ETA."""
        elapsed = self.edges.monotonic() - self.started
        rate = self.done / elapsed * 3600 if elapsed > 0 else 0.0
        self.echo(
            f"maintain: {label}: {ciks} ciks {outcome} in {seconds:.1f}s; "
            f"{self.done}/{self.total} ciks, {rate:.0f} ciks/h, "
            f"eta {_eta(self.done, self.total, elapsed)}"
        )
        self.progress.tick(self.done, self.total)


def _disk_stop(settings: Settings) -> str | None:
    """The `paused_disk` reason, failing closed when free disk cannot be read."""
    try:
        return units.disk_pause(settings)
    except OSError as exc:
        return f"could not read free disk ({type(exc).__name__}); rerun resumes"


def _closing_row(
    settings: Settings,
    clock: Callable[[], datetime],
    started_at: datetime,
    result: MaintainResult,
    run: _Run,
) -> None:
    """The run's closing `edgar_units` row (spec "Data / interfaces")."""
    by_stage = ", ".join(f"{s}={n}" for s, n in sorted(run.units_by_stage.items())) or "none"
    queued = ", ".join(f"{s}={n}" for s, n in sorted(result.queued.items())) or "none"
    message = (
        f"{result.message}; units: {by_stage}; queued: {queued}; quarters: {result.quarters}; "
        f"batches: {len(result.batches)}; skipped_batches: {result.skipped_batches}; "
        f"legacy_row: {str(result.legacy_row).lower()}; "
        f"failed_past_cap: {result.failed_past_cap}; "
        + (f"{result.scoped}; " if result.scoped else "")
        + run.probe.fields()
    )
    status = result.status if result.status != REFUSED else FAILED
    row = _ingest.SourceRun(units.SOURCE, status, 0, "", _ingest._clean(message, settings))
    with open_for_write(settings) as conn:
        _budget(conn, settings)
        init_schema(conn)
        _ingest.write_run(conn, uuid.uuid4().hex, started_at, clock(), row, MODE)


def _index_phase(
    settings: Settings,
    source: FilingSource,
    clock: Callable[[], datetime],
    run: _Run,
    quarters: Sequence[tuple[int, int]],
    result: MaintainResult,
) -> str | None:
    """Read the queued quarters; return the status that stops the run, or None."""
    run.progress.phase("index", 0, len(quarters))
    locked = 0
    position = 0
    while position < len(quarters):
        if (stop := run.wait_turn()) is not None:
            return stop
        if (reason := _disk_stop(settings)) is not None:
            result.message = reason
            return PAUSED_DISK
        quarter = quarters[position]
        started = run.edges.monotonic()
        with run.probe.hold("write"):
            done = run_quarter(settings, source, quarter, clock)
        seconds = run.edges.monotonic() - started
        run.horizon = max(run.horizon, seconds)
        if done.status == LOCKED and locked < MAX_LOCKED_RETRIES:
            locked += 1
            continue
        if done.status != PARTIAL:
            result.message = f"index {quarter_key(*quarter)}: {done.status}: {done.message}"
            return LOCKED if done.status == LOCKED else FAILED
        locked = 0
        position += 1
        result.quarters += 1
        run.units_by_stage["index"] = run.units_by_stage.get("index", 0) + 1
        run.echo(
            f"maintain: index {quarter_key(*quarter)}: {done.rows_added} rows in {seconds:.1f}s; "
            f"{position}/{len(quarters)} quarters"
        )
        run.progress.tick(position, len(quarters))
    return None


def _moved_stop(run: _Run, result: MaintainResult) -> str:
    """Another writer moved the store since the scan: the scan's digests may be out of
    date, so the run stops `partial` with nothing more written; a rerun scans again."""
    result.message = "the store moved during the scan; scoped statements not applied, rerun"
    run.echo(f"maintain: {result.message}")
    return PARTIAL


#: Statements units a closing write commits at once: a short hold, never one batch's.
CLOSE_CHUNK_UNITS = 5000


def _apply_scoped(
    settings: Settings,
    source: FilingSource,
    clock: Callable[[], datetime],
    run: _Run,
    found: Scan,
    version: tuple[str | None, int | None],
    result: MaintainResult,
) -> str | None:
    """Write the two ledger moves the scan found (#4221); return the stop status or None.

    - Units built under an earlier tag generation whose CIK carries no appended tag
      move to today's `statements` digest (a relabel; their rows stay as stored).
    - Stale or pending units of CIKs with no companyfacts member are closed `done`
      under their absent-CIK input digest, with no derive. A later zip that carries
      the CIK changes that digest, so the unit is stale again.

    Each write re-checks the index snapshot id and writer version read before the scan
    (as `write_legacy_row` does): if another writer moved the store the scan's digests
    may be out of date, so nothing is written and the next run redoes the scan.
    """
    rules = stage_rules_digests(settings)["statements"]
    unwrapped: object = _ingest._unwrap(source)
    zip_path = _companyfacts_zip(unwrapped)
    built = work_units.zip_built_at(zip_path) if zip_path is not None else None
    dated = built.date().isoformat() if built is not None else "unknown"
    if found.equivalent:
        with run.probe.hold("write"), open_for_write(settings) as conn:
            _budget(conn, settings)
            if store_version(conn) != version:
                return _moved_stop(run, result)
            work_units.relabel_rules(conn, "statements", found.equivalent, rules)
        run.echo(
            f"maintain: statements: {len(found.equivalent)} units built under earlier tag "
            "lists carry none of the appended tags; counted current"
        )
    keys = sorted(found.closable)
    run.progress.phase("closing absent statements units", 0, len(keys))
    for start in range(0, len(keys), CLOSE_CHUNK_UNITS):
        if (stop := run.wait_turn(resume="closing")) is not None:
            return stop
        chunk = keys[start : start + CLOSE_CHUNK_UNITS]
        now = ensure_tz_aware_utc(clock(), field_name="clock()")
        note = f"no companyfacts member in the zip dated {dated}"
        with run.probe.hold("write"), open_for_write(settings) as conn:
            _budget(conn, settings)
            if store_version(conn) != version:
                return _moved_stop(run, result)
            run_id = uuid.uuid4().hex
            work_units.record_units(
                conn,
                [
                    UnitRow(
                        "statements",
                        cik,
                        found.digests["statements"][cik],
                        rules,
                        "done",
                        0,
                        run_id,
                        now,
                        last_error=note,
                    )
                    for cik in chunk
                ],
            )
            message = f"closed {len(chunk)} statements units: {note}"
            _ingest.write_run(
                conn,
                run_id,
                now,
                now,
                _ingest.SourceRun(units.SOURCE, OK, 0, "", message),
                MODE,
            )
        # Our own run row moved the version: the next chunk's baseline is the committed one.
        with open_for_write(settings) as conn:
            version = store_version(conn)
        run.progress.tick(start + len(chunk), len(keys))
    if keys:
        run.echo(f"maintain: statements: closed {len(keys)} units with no companyfacts member")
    return None


def _batch_phase(
    settings: Settings,
    source: FilingSource,
    clock: Callable[[], datetime],
    run: _Run,
    ordered: Sequence[frozenset[str]],
    predicted: Mapping[str, int],
    snapshot: Sequence[CompanySnapshotEntry],
    result: MaintainResult,
) -> str | None:
    """Run the batches in order; return the status that stops the run, or None."""
    budget = settings.maintenance
    cap = units.RowCap(budget.batch_max_rows, budget.batch_max_lock_seconds)
    stream = iter(ordered)
    carry: frozenset[str] | None = None
    retry: list[frozenset[str]] | None = None
    exhausted = False
    locked = 0
    number = 0
    served = 0
    run.progress.phase("batches", run.done, run.total)
    while True:
        if retry is not None:
            batch, retry = retry, None
        else:
            if exhausted:
                return None
            batch, carry = units._next_batch(stream, predicted, cap.cap, budget.batch_ciks, carry)
            if not batch:
                return None
            exhausted = carry is None
            number += 1
        if (stop := run.wait_turn()) is not None:
            return stop
        if (reason := _disk_stop(settings)) is not None:
            result.message = reason
            return PAUSED_DISK
        ciks = frozenset().union(*batch)
        started = run.edges.monotonic()
        try:
            current = units._current(settings, source, ciks, clock, snapshot, None)
        except StoreLockedError as exc:
            if locked >= MAX_LOCKED_RETRIES:
                result.message = f"batch {number}: locked: {exc}"
                return LOCKED
            locked += 1  # a daily job holds the store: yield, then look again
            retry = batch
            continue
        if current:
            result.skipped_batches += 1
            run.done += len(ciks)
            run.heartbeat(f"batch {number}", len(ciks), "current, skipped", 0.0)
            continue
        outcome = units.run_batch(settings, source, ciks, clock, mode=MODE, snapshot=snapshot)
        seconds = run.edges.monotonic() - started
        run.horizon = max(run.horizon, seconds)
        for hold in outcome.read_holds:
            run.probe.record_hold("read", hold)
        if outcome.status == LOCKED and locked < MAX_LOCKED_RETRIES:
            locked += 1  # a daily job took the store during prepare: yield, then retry
            retry = batch
            continue
        result.batches.append(outcome)
        if outcome.status != OK:
            result.message = f"batch {number}: {outcome.status}: {outcome.message}"
            return LOCKED if outcome.status == LOCKED else FAILED
        locked = 0
        run.probe.record_hold("write", outcome.lock_seconds)
        cap.observe(outcome.lock_seconds)
        run.done += len(ciks)
        for stage in PER_CIK_STAGES:
            run.units_by_stage[stage] = run.units_by_stage.get(stage, 0) + len(outcome.ciks)
        run.heartbeat(f"batch {number}", len(outcome.ciks), "ok", seconds)
        served += 1
        if run.renew is not None and served >= RENEW_SOURCE_BATCHES:
            source = _renewed(run, source)
            _refresh_fsn(source, _reader(settings, run.probe, gate=run.wait_for_waiters), [])
            served = 0


def _renewed(run: _Run, old: FilingSource) -> FilingSource:
    """A fresh adapter from `run.renew`; the old one is closed when this run made it."""
    assert run.renew is not None
    if old in run.renewed:
        run.renewed.remove(old)
        close = getattr(old, "close", None)
        if callable(close):
            close()
    fresh = run.renew()
    run.renewed.append(fresh)
    return fresh


def run_maintain(
    settings: Settings,
    source: FilingSource,
    *,
    clock: Callable[[], datetime] = utc_now,
    stages: Collection[str] = STAGES,
    max_minutes: float | None = None,
    dry_run: bool = False,
    touched: Collection[str] = (),
    edges: Edges | None = None,
    echo: Callable[[str], None] = print,
    renew: Callable[[], FilingSource] | None = None,
) -> MaintainResult:
    """Work through the selected stages' stale and pending units (module docstring).

    `dry_run` reports the queue (quarters, units by stage, components, batches) and
    writes nothing to the store; the FSN refresh is skipped. Returns the run's result;
    the closing row is written unless the run was a dry run or a daily job holds the
    store's turn at the end."""
    chosen = tuple(stage for stage in STAGES if stage in set(stages))
    unknown = set(stages) - set(STAGES)
    if unknown or not chosen:
        raise ValueError(f"--stage must be among {', '.join(STAGES)}; got {sorted(stages)}")
    if max_minutes is not None and not (math.isfinite(max_minutes) and max_minutes > 0):
        raise ValueError(f"--max-minutes must be positive, got {max_minutes}")
    edges = edges or Edges()
    store = Path(settings.store.path)
    probe = ResourceProbe([store.parent / f"{store.name}.tmp"])
    started_at = ensure_tz_aware_utc(clock(), field_name="clock()")
    with Progress("maintain", settings, probe) as progress:
        mono = edges.monotonic()
        run = _Run(
            settings,
            edges,
            probe,
            progress,
            echo,
            None if max_minutes is None else mono + 60 * max_minutes,
            mono,
            settings.maintenance.batch_max_seconds,
        )
        run.renew = renew
        try:
            result = _maintain(settings, source, clock, chosen, run, dry_run, touched)
        finally:
            for made in run.renewed:  # the caller closes `source`; these are this run's
                close = getattr(made, "close", None)
                if callable(close):
                    close()
        result.dry_run = dry_run
        if result.exit_code != 0:
            progress.fail()
    if not dry_run and result.status not in (REFUSED,):
        end = edges.now()
        if yield_reason(end, settings, edges.waiters(settings), 0.0) is None:
            try:
                _closing_row(settings, clock, started_at, result, run)
            except Exception as exc:  # the batches are committed; only the row is lost
                text = _ingest._clean(f"{type(exc).__name__}: {exc}", settings)
                echo(f"maintain: closing row not written: {text}")
        else:
            echo("maintain: closing row skipped (a daily job holds the store's turn)")
    echo(
        f"maintain: {result.status}; quarters {result.quarters}, batches {len(result.batches)}, "
        f"skipped {result.skipped_batches}, peak_rss_bytes {peak_rss_bytes()}"
        + (f"; {result.message}" if result.message else "")
    )
    return result


def _maintain(
    settings: Settings,
    source: FilingSource,
    clock: Callable[[], datetime],
    stages: tuple[str, ...],
    run: _Run,
    dry_run: bool,
    touched: Collection[str],
) -> MaintainResult:
    result = MaintainResult(OK)
    try:
        return _phases(settings, source, clock, stages, run, dry_run, touched, result)
    except _Stop as stop:
        result.status = stop.status
        return result


def _phases(
    settings: Settings,
    source: FilingSource,
    clock: Callable[[], datetime],
    stages: tuple[str, ...],
    run: _Run,
    dry_run: bool,
    touched: Collection[str],
    result: MaintainResult,
) -> MaintainResult:
    connect = _reader(settings, run.probe, gate=run.wait_for_waiters)
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    if "index" in stages:
        with connect() as conn:
            quarters = index_queue(conn, settings, now)
        result.queued["index"] = len(quarters)
        if dry_run:
            echo_quarters = ", ".join(quarter_key(*q) for q in quarters[:8])
            more = f" (+{len(quarters) - 8} more)" if len(quarters) > 8 else ""
            run.echo(f"maintain: index: {len(quarters)} quarters to read {echo_quarters}{more}")
        elif (stop := _index_phase(settings, source, clock, run, quarters, result)) is not None:
            result.status = stop
            return result
    per_cik = tuple(stage for stage in stages if stage in PER_CIK_STAGES)
    if not per_cik:
        return result
    holds: list[float] = []
    # The scan is hundreds of short reads: start it only when a batch could start, and
    # step aside between its connections for a waiting daily job (`connect`'s gate).
    if (stop := run.wait_turn(resume="scan")) is not None:
        result.status = stop
        return result
    with connect() as conn:
        seeded = index_snapshot_id(conn) is not None
    if not seeded:
        result.status = REFUSED
        result.message = "EDGAR index has no committed quarter; run maintain --stage index first"
        return result
    if not dry_run:
        run.progress.phase("fsn refresh")
        _refresh_fsn(source, connect, holds)
    run.progress.phase("scan")
    snapshot = list(source.companies_snapshot())
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    with connect() as conn:
        version = store_version(conn)
    found = scan(settings, source, snapshot, now, connect, per_cik)
    result.scoped = (
        f"statements scoped: {len(found.closable)} closed without a derive "
        f"(no companyfacts member), {len(found.equivalent)} kept current "
        "(earlier tag lists, no appended tag)"
    )
    if found.closable or found.equivalent:
        run.echo(f"maintain: {result.scoped}")
        if (
            not dry_run
            and (stop := _apply_scoped(settings, source, clock, run, found, version, result))
            is not None
        ):
            result.status = stop
            return result
    queue = frozenset().union(*found.stale.values()) if found.stale else frozenset()
    for stage, keys in found.stale.items():
        result.queued[stage] = len(keys)
    # The edges are read on the connection; closing them over the queue is pure
    # Python and runs after it is released, so the hold is the reads alone (#4075).
    with connect() as conn:
        edges = coupling.coupling_edges(conn, settings, at=now) if queue else []
        priced = priced_ciks(conn)
    components = coupling.close(queue, edges) if queue else []
    ordered = order_components(components, touched=touched, priced=priced)
    predicted = _predicted(connect, queue)
    budget = settings.maintenance
    planned = (
        units.size_batches(
            ordered, predicted, max_rows=budget.batch_max_rows, max_ciks=budget.batch_ciks
        )
        if ordered
        else []
    )
    run.total = sum(len(c) for c in ordered)
    run.echo(
        "maintain: queue: "
        + ", ".join(f"{s} {result.queued.get(s, 0)}" for s in per_cik)
        + f"; {len(queue)} ciks in {len(ordered)} components, about {len(planned)} batches; "
        f"largest component {coupling.largest_component(ordered)}"
    )
    if dry_run:
        return result
    if ordered:
        stop = _batch_phase(settings, source, clock, run, ordered, predicted, snapshot, result)
        if stop is not None:
            result.status = stop
            return result
    if set(stages) == set(STAGES):
        if (stop := run.wait_turn(resume="legacy check")) is not None:
            result.status = stop
            return result
        run.progress.phase("legacy check")
        now = ensure_tz_aware_utc(clock(), field_name="clock()")
        with connect() as conn:
            version = store_version(conn)
        final = scan(settings, source, snapshot, now, connect, ())
        result.legacy_row = write_legacy_row(settings, source, clock, final.digests, version)
        with connect() as conn:
            result.failed_past_cap = len(failed_past_cap_ciks(conn))
        if result.failed_past_cap:
            run.echo(f"maintain: {result.failed_past_cap} cik(s) failed past their retry cap")
        if result.legacy_row:
            run.echo("maintain: every unit is complete: legacy ok edgar_index row written")
    return result


# --- adoption (spec "Migration" 1-3) --------------------------------------------------


@dataclass
class AdoptionPlan:
    """What `--adopt` would write, and the counts its report prints."""

    fingerprint: str
    last_ok: str
    index_case: str
    index_rows: list[UnitRow] = field(default_factory=list)
    unit_rows: list[UnitRow] = field(default_factory=list)
    counts: dict[str, dict[str, int]] = field(default_factory=dict)
    backfill_rows: int = 0

    def report(self) -> list[str]:
        """The report's lines: the index case, then counts per stage and status."""
        lines = [
            f"adopt: today's rule_fingerprint {self.fingerprint[:8]}; last ok edgar_index row: "
            f"{self.last_ok}",
            f"adopt: index: {self.index_case}",
        ]
        for stage in STAGES:
            counts = self.counts.get(stage, {})
            shown = ", ".join(f"{k} {counts.get(k, 0)}" for k in _REPORT_KEYS)
            lines.append(f"adopt: {stage}: {shown}")
        lines.append(
            f"adopt: statement_backfill rows after the last ok row: {self.backfill_rows} "
            "(no special case: every statements unit is stale)"
        )
        return lines


_REPORT_KEYS = ("in_ledger", "adopt_done", "adopt_stale", "pending")


def _row_quarter(cursor: object) -> str | None:
    """The quarter a run row's cursor names: plain `2026Q4` or the seed's JSON."""
    text = str(cursor or "")
    if _QUARTER.match(text):
        return text
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    inner = parsed.get("cursor") if isinstance(parsed, dict) else None
    return inner if isinstance(inner, str) and _QUARTER.match(inner) else None


def _fingerprint_of(message: object) -> str | None:
    found = _FINGERPRINT.search(str(message or ""))
    return found.group(1) if found else None


def plan_adoption(
    conn: duckdb.DuckDBPyConnection, settings: Settings, now: datetime, run_id: str
) -> AdoptionPlan:
    """What the store proves (spec "Migration" 1-3), as ledger rows for keys that have
    none yet: index quarters under today's hash done, derived units of CIKs with
    stored rows `UNKNOWN_DIGEST`."""
    fingerprint = build_fingerprint(settings).hash
    rules = stage_rules_digests(settings)
    seeds = work_units.seed_rows(conn)
    last, partials = seeds.last_ok, seeds.partials
    # The newest row that covers or names a quarter decides it (rowid order): the last
    # ok row covers every quarter up to its cursor, each later partial its own quarter.
    newest: dict[str, str | None] = {}
    last_ok = "none"
    if last is not None:
        last_fp, through = _fingerprint_of(last[0]), _row_quarter(last[1])
        last_ok = f"fingerprint {str(last_fp)[:8]}, cursor {through or '?'}"
        if through is not None:
            for year, number in _ingest._index_quarters(settings.edgar.index_first_year, now):
                if quarter_key(year, number) <= through:
                    newest[quarter_key(year, number)] = last_fp
    for message, cursor in partials:
        if (quarter := _row_quarter(cursor)) is not None:
            newest[quarter] = _fingerprint_of(message)
    proven = {quarter for quarter, found in newest.items() if found == fingerprint}
    covered = sum(
        1
        for quarter in proven
        if last is not None
        and _fingerprint_of(last[0]) == fingerprint
        and quarter <= (_row_quarter(last[1]) or "")
    )
    matching = [
        q for m, c in partials if _fingerprint_of(m) == fingerprint and (q := _row_quarter(c))
    ]
    index_case = (
        f"{len(proven)} quarters proven under today's hash ({covered} by the last ok row); "
        f"{len(matching)} of {len(partials)} partial rebuild_index rows after it "
        "are under today's hash; a quarter whose newest row is under another hash is pending"
    )
    plan = AdoptionPlan(fingerprint, last_ok, index_case)
    plan.backfill_rows = seeds.backfill_rows
    counts = {stage: dict.fromkeys(_REPORT_KEYS, 0) for stage in STAGES}
    ledger = work_units.read_units(conn, "index")
    for year, number in _ingest._index_quarters(settings.edgar.index_first_year, now):
        key = quarter_key(year, number)
        if key in ledger:
            counts["index"]["in_ledger"] += 1
            continue
        digest = quarter_digest(conn, key) if key in proven else None
        if digest is None:
            counts["index"]["pending"] += 1
            continue
        counts["index"]["adopt_done"] += 1
        plan.index_rows.append(
            UnitRow("index", key, digest, rules["index"], "done", 0, run_id, now)
        )
    ciks = work_units.index_ciks(conn)
    stored = work_units.stored_ciks(conn)
    for stage in PER_CIK_STAGES:
        have = work_units.read_units(conn, stage)
        for cik in ciks:
            if cik in have:
                counts[stage]["in_ledger"] += 1
            elif cik in stored:
                counts[stage]["adopt_stale"] += 1
                plan.unit_rows.append(
                    UnitRow(stage, cik, UNKNOWN_DIGEST, rules[stage], "done", 0, run_id, now)
                )
            else:
                counts[stage]["pending"] += 1
    plan.counts = counts
    return plan


def _adopt_turn(settings: Settings, edges: Edges, echo: Callable[[str], None]) -> None:
    """Wait until a batch could start: adoption's reads and write step aside for the
    daily jobs as a batch does."""
    told = False
    while (
        reason := yield_reason(
            edges.now(), settings, edges.waiters(settings), settings.maintenance.batch_max_seconds
        )
    ) is not None:
        if not told:
            echo(f"adopt: paused ({reason})")
            told = True
        edges.sleep(QUIET_POLL_SECONDS if reason == "quiet" else WAITER_POLL_SECONDS)


def adopt(
    settings: Settings,
    *,
    clock: Callable[[], datetime] = utc_now,
    dry_run: bool = False,
    echo: Callable[[str], None] = print,
    edges: Edges | None = None,
) -> AdoptionPlan:
    """`maintain --adopt` (module docstring): report, then (unless `dry_run`) write the
    ledger rows the plan lists and one `edgar_units` run row, in one transaction. A
    store whose keys all have ledger rows gets nothing, not even the run row."""
    edges = edges or Edges()
    _adopt_turn(settings, edges, echo)
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    run_id = uuid.uuid4().hex
    with _reader(settings)() as conn:
        plan = plan_adoption(conn, settings, now, run_id)
    for line in plan.report():
        echo(line)
    rows = [*plan.index_rows, *plan.unit_rows]
    if dry_run:
        echo(f"adopt: dry run: {len(rows)} ledger rows would be written; nothing written")
        return plan
    if not rows:
        echo("adopt: nothing to adopt; nothing written")
        return plan
    _adopt_turn(settings, edges, echo)
    with open_for_write(settings) as conn:
        locked_at = time.monotonic()
        _budget(conn, settings)
        init_schema(conn)
        # Only keys with no ledger row are inserted (`NOT EXISTS`), so a row another
        # writer committed since the plan is never replaced; no re-plan under the lock.
        written = work_units.insert_absent(conn, rows)
        if written:
            by_stage = ", ".join(
                f"{stage}={sum(1 for r in rows if r.stage == stage)}" for stage in STAGES
            )
            run = _ingest.SourceRun(
                units.SOURCE,
                OK,
                0,
                "",
                _ingest._clean(f"adopted: {by_stage}; {plan.index_case}", settings),
            )
            _ingest.write_run(conn, run_id, now, clock(), run, ADOPT_MODE)
    echo(
        f"adopt: {written} ledger rows written; write lock held {time.monotonic() - locked_at:.1f}s"
    )
    return plan


# --- the census (`tradepartner data units`) -------------------------------------------


def census_lines(
    conn: duckdb.DuckDBPyConnection, settings: Settings, stages: Sequence[str], now: datetime
) -> list[str]:
    """`data units`' lines (req 13): per stage, the ledger rows by status and rules
    digest (marked when the digest is today's), then the keys with no row: index
    quarters to date, or `filing_index` CIKs. One GROUP BY each; no row is loaded."""
    rules = stage_rules_digests(settings)
    counted = work_units.census(conn)
    out = []
    for stage in stages:
        rows = counted.get(stage, {})
        for (status, digest), count in sorted(rows.items()):
            today = " (today's rules)" if digest == rules.get(stage) else ""
            out.append(f"edgar_units {stage}: {count} {status} at {digest}{today}")
        if stage == "index":
            listed = {
                quarter_key(*q)
                for q in _ingest._index_quarters(settings.edgar.index_first_year, now)
            }
            have = set(work_units.read_units(conn, "index"))
            pending = len(listed - have)
        else:
            pending = work_units.ciks_without_row(conn, stage)
        out.append(f"edgar_units {stage}: {pending} pending (no ledger row)")
    if any(stage in PER_CIK_STAGES for stage in stages):
        capped = len(failed_past_cap_ciks(conn))
        out.append(
            f"edgar_units: {capped} failed past cap (counted complete; the nightly re-asks them)"
        )
    return out
