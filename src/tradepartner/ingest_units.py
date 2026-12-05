"""One EDGAR batch of data processing v2: build outside the lock, write under it (DP5).

Spec `docs/specs/data-processing-v2.md` (#4035) req 5, 6, 7 and 12. A batch is a set of
coupling components (`store.coupling`): every CIK of them is built together, so the
build sees the coupled inputs a full build sees.

- **Prepare** (`prepare_batch`), with no write lock and no connection held for the
  build. A fresh `_Recorded` wrapper limited to the batch's CIKs (the benchmark
  tickers kept, as the nightly's touched path does) runs the fetch pass; the
  adapter's stored-index reads go through `work_units.ReadProxy`, one short
  read-only connection per query. Every other store read is keyed to the batch's
  CIKs on its own short connection: snapshot history, rename changes, underived,
  the previous ledger rows. The build is `ingest._build_filings` unedited, stamped
  with the prepare clock as a provisional `ingested_at`. The statement and event
  records are read and parsed here too (the source answers from its cache), so no
  cache is read or parsed under the lock. Then **widening** (DP4c's note): the
  batch's built `filing` (ticker, exchange) pairs go to `coupling.pair_holders`; a
  stored holder outside the batch adds its components and the batch prepares again,
  until nothing is added, so `_split_offs` sees the old issuer as a full build does.
- **Write** (`run_batch`), under one `open_for_write`. The store's writer version
  and index snapshot id must be the ones prepare read (the `_IndexConflict` check);
  if either moved, the lock is released and the batch prepares again. The clock is
  read once: it must be later than every `ingested_at` in the store and not earlier
  than the prepare clock, so no row is back-dated and `_refiled`'s check holds. It
  is stamped as `ingested_at` on every built row and chain, then the writes run in
  `ingest._ingest_filings`' order through its own row writers: snapshot sightings,
  `_add_rows` per table, chains, statement facts and filing events (their writers
  fed the parsed records, so the diff against stored rows runs keyed per CIK), the
  CIKs' `master_underived` rows and one `underived_checks` row per CIK the batch
  judged (DP4d's note: never a failed, fenced or unjudged CIK), the ledger rows
  and one `edgar_units` run row. One transaction: a batch commits whole or not at all.
- **Ledger** (req 2, 3). Each CIK gets one `work_units` row per per-CIK stage. Its
  input digest is computed after the fetch pass (`unit_digests`), so a cache the
  fetch refreshed is the one recorded. `RETRY_DIGEST` is written for every CIK
  #2629's every-night rules name (`retry_ciks`), for a CIK the scan cannot read,
  and for the FSN edge (`fsn_edge_ciks`). A CIK whose item fetch failed is
  `failed`, one fenced by a failing filing (#3550) `fenced`; their stored rows stay.
- **Sizing and pausing** (req 7, 12). `size_batches` packs components by predicted
  rows and CIKs; `RowCap` halves the row cap after a write hold over
  `maintenance.batch_max_lock_seconds` and doubles it back after 5 calm batches.
  `run_batches` reads free disk before each batch and stops `paused_disk` below
  `ingest.min_free_disk_gb + maintenance.disk_headroom_gb`, writing nothing.

Every connection this module opens carries `maintenance`'s DuckDB caps.

**The FSN edge (#4062).** DERA files an FSN accession under the period of its EDGAR
`filed` date, not its acceptance: the fixture `tests/fixtures/edgar/fsn/2026_02/
sub.tsv` lists Alphabet's 10-K `accepted 2026-02-04 21:56`, `filed 20260205`. An
acceptance after the 17:30 ET cut on a month's last business day is filed in the
next month, so its period starts after its acceptance. DP4b's FSN term counts
periods starting at or before a CIK's latest acceptance, so such a CIK with no later
acceptance would not go stale when that period is published. `fsn_edge_ciks` marks
it `RETRY_DIGEST` until the period is cached, which is safe under either basis.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

import duckdb

from tradepartner import diskfloor
from tradepartner import ingest as _ingest
from tradepartner.adapters.filings import (
    CompanySnapshotEntry,
    FilingEvent,
    FilingSource,
    StatementFactRecord,
)
from tradepartner.config import Settings
from tradepartner.ingest_status import FAILED, LOCKED, OK
from tradepartner.progress import peak_rss_bytes
from tradepartner.store import coupling, work_units
from tradepartner.store.build_fingerprint import build_fingerprint, stage_rules_digests
from tradepartner.store.db import StoreLockedError, open_for_write, open_read_only
from tradepartner.store.filing_index import first_known
from tradepartner.store.filing_index import snapshot_id as index_snapshot_id
from tradepartner.store.master import (
    SPLIT_OFF_END_TICKER,
    MasterBuild,
    record_snapshot_sightings,
    stored_rename_changes,
    stored_snapshot_history,
    write_chains,
)
from tradepartner.store.registry import store_max_ingested_at
from tradepartner.store.retraction import (
    Underived,
    record_underived,
    record_underived_checks,
    split_kept,
    stored_underived,
)
from tradepartner.store.schema import init_schema
from tradepartner.store.work_units import (
    PER_CIK_STAGES,
    RETRY_DIGEST,
    CikInputs,
    IndexSignal,
    ScanClock,
    UnitRow,
)
from tradepartner.timeutil import ensure_tz_aware_utc

#: `ingestion_runs.source` of a batch's run row (spec "Data / interfaces").
SOURCE = "edgar_units"
#: Statuses a batch outcome takes beyond `ok`, `failed` and `locked`.
PAUSED_DISK = "paused_disk"
#: How often a batch prepares again when another writer moved the store before
#: its write; then it fails, and the next run retries it.
MAX_REBUILDS = 3
#: Batches under half the lock limit before the row cap doubles (req 7).
CALM_BATCHES = 5

_CIK = re.compile(r"(?<!\d)\d{10}(?!\d)")
Connect = Callable[[], AbstractContextManager[duckdb.DuckDBPyConnection]]


class _Moved(Exception):
    """The store's writer version or index snapshot moved since prepare."""


# --- connections ----------------------------------------------------------------------


def _reader(settings: Settings, holds: list[float]) -> Connect:
    """A factory of short, budgeted, read-only connections; each hold is recorded."""
    budget = settings.maintenance

    @contextmanager
    def connect() -> Iterator[duckdb.DuckDBPyConnection]:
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
                holds.append(time.monotonic() - started)

    return connect


# --- digests and the retry rules ------------------------------------------------------


def _per_name(settings: Settings) -> dict[str, frozenset[tuple[str, str, str]]]:
    """Each CIK's per-name list entries (list, entry, value), as #2629 diffs them."""
    out: dict[str, set[tuple[str, str, str]]] = {}
    entries = _ingest._per_name_entries(build_fingerprint(settings).per_name)
    for name, listed in entries.items():
        for label, entry in listed.items():
            for cik in entry.ciks:
                out.setdefault(cik, set()).add((name, label, entry.value))
    return {cik: frozenset(values) for cik, values in out.items()}


def _fsn_starts(source: object) -> tuple[date, ...]:
    """The first days of the FSN periods the adapter has cached (none for a source
    without FSN)."""
    from tradepartner.adapters import edgar_source

    cached = getattr(source, "_cached_fsn_periods", None)
    periods = cached() if callable(cached) else []
    return tuple(sorted(edgar_source._fsn_period_start(p) for p in periods))


def _quarantined(settings: Settings, entry: Mapping[str, Any]) -> bool:
    return (
        entry.get("kind") not in ("collision", "transient")
        and int(entry.get("count", 0)) >= settings.edgar.max_filing_failures
    )


def _failing(
    settings: Settings, source: object, connect: Connect
) -> dict[str, set[tuple[str, bool, bool]]]:
    """Each CIK's failure-store entries (accession, quarantined, accepted): every CIK
    any stored revision lists under the accession, and the accession's own filer."""
    failing: dict[str, set[tuple[str, bool, bool]]] = {}
    store = getattr(source, "_failure_store", None)
    entries: Mapping[str, Mapping[str, Any]] = store() if callable(store) else {}
    if entries:
        with connect() as conn:
            listed = _ingest._stored_ciks_of(conn, list(entries))
        for accession, entry in entries.items():
            state = (accession, _quarantined(settings, entry), bool(entry.get("accepted", False)))
            for cik in listed.get(accession, set()) | {accession[:10]}:
                failing.setdefault(cik, set()).add(state)
    return failing


def unit_digests(
    settings: Settings,
    source: object,
    ciks: Collection[str],
    clock: ScanClock,
    signals: Mapping[str, IndexSignal],
    snapshot: Sequence[CompanySnapshotEntry],
    connect: Connect,
) -> dict[str, dict[str, str]]:
    """Each per-CIK stage's input digest for `ciks` (`work_units.input_digests`), from
    the index `signals` and one `stat` per cache file read now. A CIK without a
    signal is left out (the caller writes `RETRY_DIGEST` for it)."""
    from tradepartner.adapters import edgar_source

    wanted = frozenset(ciks)
    by_cik = _ingest._snapshot_values([e for e in snapshot if e.cik in wanted])
    names = _per_name(settings)
    failing = _failing(settings, source, connect)
    cache = getattr(source, "_cache", None)
    stamps = getattr(source, "_stamps_path", None)
    statements = getattr(source, "_statement_cache_path", None)
    members: dict[str, tuple[int, int]] = {}
    if isinstance(cache, Path):
        members = work_units.zip_members(cache / "bulk" / "companyfacts.zip")
    unread_runs = getattr(source, "_unread_runs", None)
    unread = unread_runs() if callable(unread_runs) else {}
    inputs: dict[str, CikInputs] = {}
    for cik in sorted(wanted & signals.keys()):
        caches: dict[str, Path] = {}
        if callable(stamps):
            caches["stamps"] = stamps(cik)
        if isinstance(cache, Path):
            caches["facts"] = cache / "facts" / f"v{edgar_source.PARSER_VERSION}" / f"{cik}.json"
        if callable(statements):
            caches["statements"] = statements(cik)
        inputs[cik] = CikInputs(
            caches=caches,
            bulk_member=members.get(f"CIK{cik}.json"),
            snapshot=by_cik.get(cik, frozenset()),
            per_name=names.get(cik, frozenset()),
            failures=frozenset(failing.get(cik, ())),
            unread_reached=unread.get(cik, 0) >= settings.edgar.stamp_sgml_fallback_runs,
        )
    return work_units.input_digests({cik: signals[cik] for cik in inputs}, inputs, clock)


def covered_months(starts: Iterable[date], periods: Iterable[str] = ()) -> frozenset[date]:
    """The first days of the months the FSN periods cover (pure): a monthly period
    (`YYYY_MM`) covers its month, a quarterly one (`YYYYqN`) its three. `starts` are
    period starts whose spelling is unknown and count as their month only."""
    out = set(starts)
    for period in periods:
        if "q" in period:
            year, number = (int(part) for part in period.split("q"))
            out.update(date(year, 3 * number - 2 + k, 1) for k in range(3))
        else:
            year, month = (int(part) for part in period.split("_"))
            out.add(date(year, month, 1))
    return frozenset(out)


def fsn_edge_ciks(
    rows: Iterable[tuple[str, date, datetime]],
    covered: Collection[date],
    *,
    first_year: int,
) -> frozenset[str]:
    """CIKs with an index row filed in a later month than its acceptance (UTC), whose
    filed month no cached FSN period covers yet (pure; module docstring, "The FSN
    edge"). `rows` are (cik, filed_on, accepted_at); months before `first_year`
    (`edgar.fsn_first_year`) have no FSN period to wait for."""
    out: set[str] = set()
    for cik, filed_on, accepted_at in rows:
        month = date(filed_on.year, filed_on.month, 1)
        if month.year < first_year or month in covered:
            continue
        start = datetime(month.year, month.month, 1, tzinfo=UTC)
        if ensure_tz_aware_utc(accepted_at, field_name="accepted_at") < start:
            out.add(cik)
    return frozenset(out)


def retry_ciks(
    settings: Settings,
    source: object,
    recorded: _ingest._Recorded | None,
    ciks: Collection[str],
    connect: Connect,
) -> frozenset[str]:
    """The batch's CIKs whose units are written `RETRY_DIGEST` (#4062, DP4b): an
    incomplete facts or statement cache, a live unquarantined failure (every CIK
    listing its accession), an incomplete filename fetch, an item that failed, an
    unread-run count at `edgar.stamp_sgml_fallback_runs`, a `master.chains` CIK.
    `recorded` is None where no fetch pass ran (`settle_candidates`)."""
    wanted = frozenset(ciks)
    facts, statements = _ingest._cache_completeness(cast(FilingSource, source), wanted)
    retry = {cik for cik, done in facts.items() if not done}
    retry |= {cik for cik, done in statements.items() if not done}
    store = getattr(source, "_failure_store", None)
    live = [
        accession
        for accession, entry in (store() if callable(store) else {}).items()
        if not _quarantined(settings, entry) and not entry.get("accepted", False)
    ]
    if live:
        retry.update(accession[:10] for accession in live)
        with connect() as conn:
            for listed in _ingest._stored_ciks_of(conn, live).values():
                retry |= listed
    retry |= set(getattr(source, "filename_incomplete_ciks", ()))
    if recorded is not None:
        retry |= set(recorded.filename_incomplete_ciks)
    retry |= set(getattr(source, "item_failed_ciks", ()))
    unread = getattr(source, "_unread_runs", None)
    if callable(unread):
        threshold = settings.edgar.stamp_sgml_fallback_runs
        retry |= {cik for cik, count in unread().items() if count >= threshold}
    for chain in settings.master.chains:
        retry.update(_CIK.findall(chain))
    return frozenset(retry & wanted)


# --- prepare --------------------------------------------------------------------------


class _Parsed:
    """The batch's statement and event records, parsed in prepare and handed to
    `ingest`'s writers under the lock in place of the source: each `statement_facts`
    read restores the conflict keys the adapter listed after that CIK's read."""

    def __init__(
        self,
        statements: Mapping[str, tuple[list[StatementFactRecord], tuple[Any, ...]]],
        events: Mapping[str, list[FilingEvent]],
    ) -> None:
        self._statements = statements
        self._events = events
        self.statement_conflict_keys: tuple[Any, ...] = ()

    def statement_facts(self, cik: str) -> list[StatementFactRecord]:
        records, conflicts = self._statements.get(cik, ([], ()))
        self.statement_conflict_keys = conflicts
        return records

    def filing_events(self, cik: str) -> list[FilingEvent]:
        return self._events.get(cik, [])


@dataclass
class PreparedBatch:
    """One batch built outside the lock (req 5). Rows carry the provisional stamp
    `built_at`; `run_batch` restamps them at its write clock."""

    ciks: frozenset[str]
    snapshot_id: str | None
    writer_version: int | None
    built_at: datetime
    recorded: _ingest._Recorded
    master: MasterBuild
    delistings: tuple[dict[str, Any], ...]
    classifications: tuple[dict[str, Any], ...]
    facts: tuple[dict[str, Any], ...]
    parsed: _Parsed
    issuers: tuple[str, ...]
    underived: tuple[Underived, ...]
    judged: frozenset[str]
    unjudged: frozenset[str]
    fenced: frozenset[str]
    failed: frozenset[str]
    digests: dict[str, dict[str, str]]
    retry: frozenset[str]
    previous: dict[str, dict[str, UnitRow]]
    read_holds: list[float] = field(default_factory=list)
    widened: int = 0


def _benchmark_ciks(settings: Settings, snapshot: Sequence[CompanySnapshotEntry]) -> set[str]:
    tickers = set(settings.benchmarks)
    return {entry.cik for entry in snapshot if entry.ticker in tickers}


def _prepare_once(
    settings: Settings,
    source: FilingSource,
    ciks: frozenset[str],
    clock: Callable[[], datetime],
    *,
    snapshot: Sequence[CompanySnapshotEntry] | None,
    signals: Mapping[str, IndexSignal] | None,
    holds: list[float],
) -> PreparedBatch:
    connect = _reader(settings, holds)
    with connect() as conn:
        snapshot_id = index_snapshot_id(conn)
        writer_version = _ingest._writer_version(conn)
    recorded = _ingest._Recorded(source)
    recorded.limited_ciks = ciks
    recorded.benchmark_tickers = frozenset(settings.benchmarks)
    if snapshot is not None:  # one fetch per run, shared by its batches
        recorded._answers[("companies_snapshot",)] = list(snapshot)
    bind = getattr(source, "use_index", None)
    if callable(bind):
        bind(
            cast(duckdb.DuckDBPyConnection, work_units.ReadProxy(connect, holds)),
            touched_ciks=ciks,
            touched_only=True,  # the batch keeps only its CIKs' rows (#4085)
        )
    _ingest._prefetch(recorded, settings, dry_run=False)
    built_at = ensure_tz_aware_utc(clock(), field_name="clock()")
    full_snapshot = list(recorded._ask("companies_snapshot"))
    keyed = ciks | _benchmark_ciks(settings, full_snapshot)
    benchmarks = frozenset(settings.benchmarks)
    with connect() as conn:
        earlier = tuple(
            entry
            for entry in stored_snapshot_history(conn, built_at, keyed)
            if entry.cik in ciks or entry.ticker in benchmarks
        )
        renames = stored_rename_changes(conn, built_at, ciks)
    master, delistings, classes, facts, _unmatched = _ingest._build_filings(
        recorded, settings, built_at, earlier_fetches=earlier, renames=renames
    )
    unjudged = frozenset(_ingest._unjudged_ciks(recorded).ciks)
    fenced = frozenset(recorded.fenced) & ciks
    failed = (
        frozenset(getattr(source, "item_failed_ciks", ()))
        | frozenset(getattr(source, "filename_fetch_failed_ciks", ()))
    ) & ciks
    issuers = tuple(_ingest._issuer_ciks(master, recorded.fenced))
    statements: dict[str, tuple[list[StatementFactRecord], tuple[Any, ...]]] = {}
    events: dict[str, list[FilingEvent]] = {}
    unwrapped = _ingest._unwrap(recorded)
    if settings.edgar.statement_facts_enabled:
        for cik in issuers:
            records = recorded.statement_facts(cik)
            conflicts = tuple(getattr(unwrapped, "statement_conflict_keys", ()))
            statements[cik] = (records, conflicts)
    if settings.edgar.filing_events_enabled:
        for cik in issuers:
            events[cik] = recorded.filing_events(cik)
    keep = frozenset(settings.master.keep_successors)
    derived = frozenset(row["security_id"] for row in master.securities)
    with connect() as conn:
        found = stored_underived(conn, master, built_at, unjudged, ciks=ciks)
        index_rows = [
            (row.cik, row.filed_on, row.accepted_at)
            for row in first_known(conn, built_at, ciks=ciks)
        ]
        previous = {stage: work_units.read_units(conn, stage, ciks) for stage in PER_CIK_STAGES}
    underived, _kept = split_kept(found, keep, derived)
    cached = getattr(unwrapped, "_cached_fsn_periods", None)
    periods = list(cached()) if callable(cached) else []
    starts = _fsn_starts(unwrapped)
    scan_clock = ScanClock(
        built_at,
        work_units.settled_through(built_at, settings.edgar.index_settle_days),
        starts,
    )
    if signals is None:
        signals = work_units.scan_index(
            connect, scan_clock, ciks=ciks, slice_ciks=settings.maintenance.batch_ciks
        ).signals
    digests = unit_digests(settings, unwrapped, ciks, scan_clock, signals, full_snapshot, connect)
    retry = retry_ciks(settings, unwrapped, recorded, ciks, connect)
    if periods:  # a source with FSN: the edge waits for its filed month's period
        retry |= fsn_edge_ciks(
            index_rows, covered_months(starts, periods), first_year=settings.edgar.fsn_first_year
        )
    retry |= ciks - digests["master"].keys()  # the scan could not read it
    return PreparedBatch(
        ciks=ciks,
        snapshot_id=snapshot_id,
        writer_version=writer_version,
        built_at=built_at,
        recorded=recorded,
        master=master,
        delistings=tuple(delistings.delistings),
        classifications=tuple(classes.classifications),
        facts=tuple(facts),
        parsed=_Parsed(statements, events),
        issuers=issuers,
        underived=tuple(underived),
        judged=ciks - unjudged - fenced - failed,
        unjudged=unjudged,
        fenced=fenced,
        failed=failed,
        digests=digests,
        retry=frozenset(retry & ciks),
        previous=previous,
        read_holds=holds,
    )


def _filed_pairs(master: MasterBuild) -> set[tuple[str, str]]:
    return {
        (row["ticker"], row["exchange"])
        for row in master.listings
        if row["provenance"] == "filing" and row["ticker"] != SPLIT_OFF_END_TICKER
    }


def prepare_batch(
    settings: Settings,
    source: FilingSource,
    ciks: Collection[str],
    clock: Callable[[], datetime],
    *,
    snapshot: Sequence[CompanySnapshotEntry] | None = None,
    signals: Mapping[str, IndexSignal] | None = None,
) -> PreparedBatch:
    """Fetch, parse and build the batch's CIKs with no write lock (module docstring,
    "Prepare"), widened until no stored holder of a built `filing` pair is outside it.
    `snapshot` is the run's companies snapshot, fetched once; `signals` the run's
    index scan (else the batch's CIKs are scanned here)."""
    wanted = frozenset(ciks)
    holds: list[float] = []
    widened = 0
    while True:
        prepared = _prepare_once(
            settings, source, wanted, clock, snapshot=snapshot, signals=signals, holds=holds
        )
        pairs = _filed_pairs(prepared.master)
        if not pairs:
            break
        connect = _reader(settings, holds)
        with connect() as conn:
            extra = coupling.pair_holders(conn, pairs, at=prepared.built_at) - wanted
            if not extra:
                break
            added = frozenset().union(
                *coupling.components(conn, extra, settings, at=prepared.built_at)
            )
        widened += len(added - wanted)
        wanted = wanted | added
        signals = None if signals is None or not added <= signals.keys() else signals
    prepared.widened = widened
    return prepared


# --- write ----------------------------------------------------------------------------


def _stamped(rows: Iterable[Mapping[str, Any]], at: datetime) -> list[dict[str, Any]]:
    return [{**row, "ingested_at": at} for row in rows]


def _unit_rows(
    prepared: PreparedBatch,
    rules: Mapping[str, str],
    run_id: str,
    now: datetime,
    written: Mapping[tuple[str, str], int],
) -> list[UnitRow]:
    reasons = "; ".join(prepared.recorded.fenced_reasons) or "fenced by a failing filing"
    out = []
    for stage in PER_CIK_STAGES:
        for cik in sorted(prepared.ciks):
            digest = prepared.digests[stage].get(cik, RETRY_DIGEST)
            if cik in prepared.retry:
                digest = RETRY_DIGEST
            status, error, attempts = "done", None, 1
            if cik in prepared.failed:
                before = prepared.previous[stage].get(cik)
                status, error = "failed", "item fetch failed; stored rows kept"
                attempts = before.attempts + 1 if before and before.status == "failed" else 1
            elif cik in prepared.fenced:
                status, error = "fenced", reasons
            out.append(
                UnitRow(
                    stage,
                    cik,
                    digest,
                    rules[stage],
                    status,
                    written.get((stage, cik), 0),
                    run_id,
                    now,
                    attempts,
                    error,
                )
            )
    return out


@dataclass(frozen=True)
class _Written:
    rows: int
    units: int
    message: str
    started_at: datetime


def _write(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    prepared: PreparedBatch,
    clock: Callable[[], datetime],
    run_id: str,
    mode: str,
) -> _Written:
    """The batch's writes under the lock (module docstring, "Write")."""
    budget = settings.maintenance
    work_units.configure_budget(
        conn,
        memory_limit=budget.duckdb_memory_limit,
        threads=budget.duckdb_threads,
        temp_limit=budget.duckdb_temp_limit,
    )
    if (
        index_snapshot_id(conn) != prepared.snapshot_id
        or _ingest._writer_version(conn) != prepared.writer_version
    ):
        raise _Moved("the store changed since this batch's prepare")
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    latest = store_max_ingested_at(conn)
    if latest is not None and now <= latest:
        raise ValueError(
            f"batch clock {now.isoformat()} is not later than the store's latest "
            f"ingested_at {latest.isoformat()}; refusing to back-date"
        )
    if now < prepared.built_at:
        raise ValueError("batch clock went backwards between prepare and write")
    master = replace(
        prepared.master,
        securities=tuple(_stamped(prepared.master.securities, now)),
        listings=tuple(_stamped(prepared.master.listings, now)),
        chains=tuple(replace(chain, ingested_at=now) for chain in prepared.master.chains),
    )
    record_snapshot_sightings(conn, prepared.recorded.companies_snapshot(), now, master.listings)
    skipped = {row["security_id"] for row in master.securities if row["cik"] in prepared.fenced}
    added = 0
    for table, rows in (
        ("securities", master.securities),
        ("listings", master.listings),
        ("delistings", _stamped(prepared.delistings, now)),
        ("classifications", _stamped(prepared.classifications, now)),
        ("facts", _stamped(prepared.facts, now)),
    ):
        kept = [row for row in rows if row["security_id"] not in skipped]
        added += _ingest._add_rows(conn, table, kept, ingested_at=now, current=False)
    clauses = [f"{len(prepared.ciks)} ciks", f"widened: {prepared.widened}"]
    if settings.master.chains:
        tally = write_chains(conn, master, now, unjudged=prepared.unjudged, skipped=skipped)
        added += tally.inserted
    parsed = cast(FilingSource, prepared.parsed)
    if settings.edgar.statement_facts_enabled:
        counts = _ingest._write_statement_facts(conn, parsed, prepared.issuers, now, rebuild=False)
        added += counts.added
        clauses.append(f"statement_added: {counts.added}")
    if settings.edgar.filing_events_enabled:
        events = _ingest._write_filing_events(
            conn,
            parsed,
            prepared.issuers,
            now,
            frozenset(settings.edgar.event_forms),
            rebuild=False,
        )
        added += events.added
        clauses.append(f"filing_events_added: {events.added}")
    record_underived(conn, run_id, now, prepared.underived)
    record_underived_checks(conn, run_id, now, prepared.judged)
    written = work_units.stamped_rows(conn, now, prepared.ciks)
    units = _unit_rows(prepared, stage_rules_digests(settings), run_id, now, written)
    work_units.record_units(conn, units)
    clauses += [
        f"failed: {len(prepared.failed)}",
        f"fenced: {len(prepared.fenced)}",
        f"retry: {len(prepared.retry)}",
        f"underived: {len(prepared.underived)}",
    ]
    return _Written(added, len(units), "; ".join(clauses), now)


# --- one batch ------------------------------------------------------------------------


@dataclass(frozen=True)
class BatchOutcome:
    """One batch's result, and the measurements req 7 and P3 ask for."""

    status: str
    ciks: frozenset[str]
    run_id: str = ""
    rows_added: int = 0
    units: int = 0
    rebuilds: int = 0
    lock_seconds: float = 0.0
    read_holds: tuple[float, ...] = ()
    peak_rss_bytes: int = 0
    message: str = ""


def _clauses(outcome: BatchOutcome) -> str:
    longest = max(outcome.read_holds, default=0.0)
    return (
        f"rebuilds: {outcome.rebuilds}; lock_seconds: {outcome.lock_seconds:.3f}; "
        f"read_hold_max_seconds: {longest:.3f}; peak_rss_bytes: {outcome.peak_rss_bytes}"
    )


def _record_failed(
    settings: Settings, run_id: str, started: datetime, clock: Callable[[], datetime], text: str
) -> None:
    """A failed batch's run row, in a chunk of its own; nothing else is written."""
    run = _ingest.SourceRun(SOURCE, FAILED, 0, "", _ingest._clean(text, settings))
    _ingest._record_only(settings, run_id, started, clock, run, "maintain")


def run_batch(
    settings: Settings,
    source: FilingSource,
    ciks: Collection[str],
    clock: Callable[[], datetime],
    *,
    mode: str = "maintain",
    snapshot: Sequence[CompanySnapshotEntry] | None = None,
    signals: Mapping[str, IndexSignal] | None = None,
) -> BatchOutcome:
    """Prepare the batch outside the lock, then write it under one write transaction
    with its ledger rows and one `edgar_units` run row (module docstring). Another
    writer between the two makes it prepare again, at most `MAX_REBUILDS` times."""
    run_id = uuid.uuid4().hex
    started = ensure_tz_aware_utc(clock(), field_name="clock()")
    rebuilds = 0
    holds: list[float] = []
    wanted = frozenset(ciks)
    try:
        while True:
            prepared = prepare_batch(
                settings, source, wanted, clock, snapshot=snapshot, signals=signals
            )
            holds.extend(prepared.read_holds)
            try:
                with open_for_write(settings) as conn:
                    locked_at = time.monotonic()
                    init_schema(conn)
                    written = _write(conn, settings, prepared, clock, run_id, mode)
                    outcome = BatchOutcome(
                        OK,
                        prepared.ciks,
                        run_id,
                        written.rows,
                        written.units,
                        rebuilds,
                        time.monotonic() - locked_at,
                        tuple(holds),
                        peak_rss_bytes(),
                        written.message,
                    )
                    run = _ingest.SourceRun(
                        SOURCE,
                        OK,
                        written.rows,
                        f"units: {written.units}",
                        _ingest._clean(f"{written.message}; {_clauses(outcome)}", settings),
                    )
                    _ingest.write_run(conn, run_id, started, clock(), run, mode)
                lock_seconds = time.monotonic() - locked_at
            except _Moved:
                rebuilds += 1
                if rebuilds > MAX_REBUILDS:
                    raise RuntimeError(
                        f"the store moved before each of {rebuilds} writes; retry later"
                    ) from None
                continue
            break
    except StoreLockedError as exc:
        return BatchOutcome(LOCKED, wanted, run_id, rebuilds=rebuilds, message=str(exc))
    except Exception as exc:
        text = _ingest._with_frames(f"{type(exc).__name__}: {exc}", exc, settings)
        _record_failed(settings, run_id, started, clock, text)
        return BatchOutcome(
            FAILED,
            wanted,
            run_id,
            rebuilds=rebuilds,
            read_holds=tuple(holds),
            peak_rss_bytes=peak_rss_bytes(),
            message=text,
        )
    record = getattr(_ingest._unwrap(prepared.recorded), "record_failures", None)
    if callable(record):  # T11h's after-commit hook; never rewrites the committed batch
        record()
    return replace(outcome, lock_seconds=lock_seconds)


# --- settling the CIKs no builder reads (#4090) ---------------------------------------

#: A settle write found the store moved since its candidates were read.
MOVED = "moved"


def builder_forms(settings: Settings) -> frozenset[str]:
    """Every filing form a per-CIK stage's builder reads (#4090), from the builders'
    own lists: the adapter's issuer rule (`master.issuer_forms`, and a delisting form
    whose subject is an issuer) and its ranged-header registration forms; the master
    builder's marker, successor-evidence and filename-route forms; the classifier's
    form sets; the cover-page forms `facts` and `statements` key their caches by; the
    event forms `events` keeps. Every builder reads only an issuer's entries, so the
    issuer rule alone decides; the union keeps the set a superset by construction."""
    from tradepartner.adapters import edgar_source
    from tradepartner.store import classify
    from tradepartner.store import master as master_rules

    edgar = settings.edgar
    return frozenset(
        {
            *settings.master.issuer_forms,
            *edgar_source._DELISTING_FORMS,
            *edgar_source._REGISTRATION_FORMS,
            *master_rules._MARKER_FORMS,
            *master_rules.SUCCESSOR_EVIDENCE_FORMS,
            *edgar.filename_listing_forms,
            *classify.FUND_FORMS,
            *classify.F6_FORMS,
            *classify.DOMESTIC_FORMS,
            *classify.FOREIGN_FORMS,
            *classify.PERIODIC_FORMS,
            *classify.BDC_ELECTION_FORMS,
            *classify.BDC_WITHDRAWAL_FORMS,
            *classify.CLOSED_END_REPORT_FORMS,
            classify.N2_FORM,
            *edgar.cover_page_forms,
            *edgar.event_forms,
        }
    )


def settle_candidates(
    settings: Settings,
    source: object,
    ciks: Collection[str],
    connect: Connect,
    snapshot: Sequence[CompanySnapshotEntry],
) -> frozenset[str]:
    """The CIKs of `ciks` a batch would write nothing for but their ledger rows and an
    `underived_checks` row (#4090): no index row of a `builder_forms` form and nothing
    stored (`work_units.busy_ciks`); no companies-snapshot, per-name or kept-successor
    entry; no failure-store entry, unread-run count or failed filename fetch; none of
    the rules a batch writes `RETRY_DIGEST` for (`retry_ciks`, the FSN edge). Reads
    only: no fetch, no write. `source` is the run's adapter."""
    unwrapped = _ingest._unwrap(cast(FilingSource, source))
    cached = getattr(unwrapped, "_cached_fsn_periods", None)
    periods = list(cached()) if callable(cached) else []
    with connect() as conn:
        busy = work_units.busy_ciks(conn, builder_forms(settings))
        edge_rows = (
            work_units.month_edge_rows(conn, date(settings.edgar.fsn_first_year, 1, 1))
            if periods
            else []
        )
    out = set(ciks) - busy
    out -= {entry.cik for entry in snapshot}
    out -= _per_name(settings).keys()
    out -= _failing(settings, unwrapped, connect).keys()
    unread = getattr(unwrapped, "_unread_runs", None)
    out -= set(unread() if callable(unread) else ())
    out -= set(getattr(unwrapped, "filename_fetch_failed_ciks", ()))
    for kept in settings.master.keep_successors:
        out -= set(_CIK.findall(kept))
    if periods:  # as `_prepare_once`: the edge waits for its filed month's period
        covered = covered_months(_fsn_starts(unwrapped), periods)
        out -= fsn_edge_ciks(edge_rows, covered, first_year=settings.edgar.fsn_first_year)
    if out:
        out -= retry_ciks(settings, unwrapped, None, out, connect)
    return frozenset(out)


@dataclass(frozen=True)
class SettleOutcome:
    """One settle write: `ok` with the CIKs written, `moved`, `locked` or `failed`."""

    status: str
    ciks: frozenset[str] = frozenset()
    run_id: str = ""
    lock_seconds: float = 0.0
    message: str = ""


def settle_units(
    settings: Settings,
    ciks: Collection[str],
    digests: Mapping[str, Mapping[str, str]],
    clock: Callable[[], datetime],
    version: tuple[str | None, int | None],
    *,
    mode: str = "maintain",
) -> SettleOutcome:
    """Write every per-CIK unit of `ciks` `done` at `digests` (the run's scan) and
    today's rules with 0 rows, one `underived_checks` row per CIK and one `edgar_units`
    run row, in one write transaction (#4090): what a batch over them writes, with no
    prepare. Under the lock the index snapshot id and writer version must still be
    `version`, read before the candidates were, and the clock later than every stored
    `ingested_at`; else nothing is written and the CIKs stay queued for batches. A CIK
    missing from any stage's `digests` is left out."""
    wanted = frozenset(c for c in ciks if all(c in digests[s] for s in PER_CIK_STAGES))
    run_id = uuid.uuid4().hex
    if not wanted:
        return SettleOutcome(OK, run_id=run_id)
    started = ensure_tz_aware_utc(clock(), field_name="clock()")
    rules = stage_rules_digests(settings)
    budget = settings.maintenance
    try:
        with open_for_write(settings) as conn:
            locked_at = time.monotonic()
            work_units.configure_budget(
                conn,
                memory_limit=budget.duckdb_memory_limit,
                threads=budget.duckdb_threads,
                temp_limit=budget.duckdb_temp_limit,
            )
            init_schema(conn)
            if (index_snapshot_id(conn), _ingest._writer_version(conn)) != version:
                return SettleOutcome(MOVED, run_id=run_id, message="the store moved")
            now = ensure_tz_aware_utc(clock(), field_name="clock()")
            latest = store_max_ingested_at(conn)
            if latest is not None and now <= latest:
                raise ValueError(
                    f"settle clock {now.isoformat()} is not later than the store's latest "
                    f"ingested_at {latest.isoformat()}; refusing to back-date"
                )
            rows = [
                UnitRow(stage, cik, digests[stage][cik], rules[stage], "done", 0, run_id, now)
                for stage in PER_CIK_STAGES
                for cik in sorted(wanted)
            ]
            work_units.record_settled(conn, rows, wanted, run_id, now)
            text = f"settled: {len(wanted)} ciks no builder reads; units: {len(rows)}"
            run = _ingest.SourceRun(
                SOURCE, OK, 0, f"units: {len(rows)}", _ingest._clean(text, settings)
            )
            _ingest.write_run(conn, run_id, started, clock(), run, mode)
        lock_seconds = time.monotonic() - locked_at
    except StoreLockedError as exc:
        return SettleOutcome(LOCKED, run_id=run_id, message=str(exc))
    except Exception as exc:  # nothing committed: the CIKs stay queued for batches
        text = _ingest._with_frames(f"{type(exc).__name__}: {exc}", exc, settings)
        _record_failed(settings, run_id, started, clock, text)
        return SettleOutcome(FAILED, run_id=run_id, message=text)
    return SettleOutcome(OK, wanted, run_id, lock_seconds, text)


# --- sizing, the row cap and the run loop ---------------------------------------------


def _next_batch(
    components: Iterator[frozenset[str]],
    predicted: Mapping[str, int],
    max_rows: int,
    max_ciks: int,
    carry: frozenset[str] | None,
) -> tuple[list[frozenset[str]], frozenset[str] | None]:
    """The next batch from `components` (after `carry`, the component that closed the
    previous one), and the component that closes this one."""
    batch: list[frozenset[str]] = []
    rows = ciks = 0
    if carry is not None:
        batch.append(carry)
        rows, ciks = sum(predicted.get(cik, 0) for cik in carry), len(carry)
    for component in components:
        size = sum(predicted.get(cik, 0) for cik in component)
        if batch and (rows + size > max_rows or ciks + len(component) > max_ciks):
            return batch, component
        batch.append(component)
        rows += size
        ciks += len(component)
    return batch, None


def size_batches(
    components: Sequence[frozenset[str]],
    predicted: Mapping[str, int],
    *,
    max_rows: int,
    max_ciks: int,
) -> list[tuple[frozenset[str], ...]]:
    """Pack components, in their (priority) order, into batches of at most `max_rows`
    predicted rows and `max_ciks` CIKs (req 7; pure). A component is never split: one
    over either cap is a batch of its own (the floor: one component)."""
    if max_rows < 1 or max_ciks < 1:
        raise ValueError(f"batch caps must be positive, got {max_rows} rows, {max_ciks} ciks")
    stream = iter(components)
    batches: list[tuple[frozenset[str], ...]] = []
    carry: frozenset[str] | None = None
    while True:
        batch, carry = _next_batch(stream, predicted, max_rows, max_ciks, carry)
        if batch:
            batches.append(tuple(batch))
        if carry is None:
            return batches


@dataclass
class RowCap:
    """The predicted-row cap of the next batch (req 7): halved after a write hold over
    `limit_seconds` (to at least 1, which packs one component per batch), doubled
    back toward `max_rows` after `CALM_BATCHES` batches under half the limit."""

    max_rows: int
    limit_seconds: float
    cap: int = 0
    calm: int = 0

    def __post_init__(self) -> None:
        if self.cap <= 0:
            self.cap = self.max_rows

    def observe(self, lock_seconds: float) -> int:
        """Take one batch's write hold; return the next batch's cap."""
        if lock_seconds > self.limit_seconds:
            self.cap = max(self.cap // 2, 1)
            self.calm = 0
        elif lock_seconds < self.limit_seconds / 2:
            self.calm += 1
            if self.calm >= CALM_BATCHES:
                self.cap = min(self.cap * 2, self.max_rows)
                self.calm = 0
        else:
            self.calm = 0
        return self.cap


def disk_pause(settings: Settings) -> str | None:
    """The `paused_disk` reason when free disk is below `ingest.min_free_disk_gb +
    maintenance.disk_headroom_gb` (req 12), else None."""
    floor = settings.ingest.min_free_disk_gb + settings.maintenance.disk_headroom_gb
    if floor <= 0:
        return None
    free = diskfloor.store_free_gb(settings)
    if free < floor:
        return f"{free:.1f} GB free is below the maintenance floor ({floor:g} GB); rerun resumes"
    return None


def _current(
    settings: Settings,
    source: FilingSource,
    ciks: frozenset[str],
    clock: Callable[[], datetime],
    snapshot: Sequence[CompanySnapshotEntry],
    signals: Mapping[str, IndexSignal] | None,
) -> bool:
    """Whether every unit of `ciks` is current now (a resumed run skips the batch)."""
    holds: list[float] = []
    connect = _reader(settings, holds)
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    unwrapped = _ingest._unwrap(source)
    scan_clock = ScanClock(
        now,
        work_units.settled_through(now, settings.edgar.index_settle_days),
        _fsn_starts(unwrapped),
    )
    if signals is None:
        signals = work_units.scan_index(
            connect, scan_clock, ciks=ciks, slice_ciks=settings.maintenance.batch_ciks
        ).signals
    digests = unit_digests(settings, unwrapped, ciks, scan_clock, signals, snapshot, connect)
    rules = stage_rules_digests(settings)
    with connect() as conn:
        for stage in PER_CIK_STAGES:
            rows = work_units.read_units(conn, stage, ciks)
            for cik in ciks:
                state = work_units.classify(
                    rows.get(cik), digests[stage].get(cik, RETRY_DIGEST), rules[stage], now
                )
                if state != "current":
                    return False
    return True


def run_batches(
    settings: Settings,
    source: FilingSource,
    components: Sequence[frozenset[str]],
    clock: Callable[[], datetime],
    *,
    predicted: Mapping[str, int] | None = None,
    signals: Mapping[str, IndexSignal] | None = None,
    mode: str = "maintain",
) -> list[BatchOutcome]:
    """Run `components` batch by batch, in order (req 7, 12): before each, the disk
    floor (below it, a `paused_disk` outcome and nothing written); a batch whose units
    are all current already is skipped, so a rerun after a kill redoes at most the
    batch the kill interrupted. Stops at the first batch that does not commit."""
    budget = settings.maintenance
    cap = RowCap(budget.batch_max_rows, budget.batch_max_lock_seconds)
    weights = predicted or {}
    stream = iter(components)
    carry: frozenset[str] | None = None
    snapshot = list(source.companies_snapshot())
    outcomes: list[BatchOutcome] = []
    while True:
        if (reason := disk_pause(settings)) is not None:
            outcomes.append(BatchOutcome(PAUSED_DISK, frozenset(), message=reason))
            break
        batch, carry = _next_batch(stream, weights, cap.cap, budget.batch_ciks, carry)
        if not batch:
            break
        ciks = frozenset().union(*batch)
        if not _current(settings, source, ciks, clock, snapshot, signals):
            outcome = run_batch(
                settings, source, ciks, clock, mode=mode, snapshot=snapshot, signals=signals
            )
            outcomes.append(outcome)
            if outcome.status != OK:
                break
            cap.observe(outcome.lock_seconds)
        if carry is None:
            break
    return outcomes
