"""The unit ledger and the staleness scan (data processing v2, #4035; DP4b).

EDGAR processing is a set of units `(stage, key)` (spec req 1). Each committed unit
has one `work_units` row (req 2). A unit is **current** when its row is `done`, its
`input_digest` equals the digest computed now and its `rules_digest` equals its
stage's digest now (`build_fingerprint.stage_rules_digests`); otherwise it is
**stale** (a row exists) or **pending** (no row) (req 3).

The scan uses no content hashing of caches (spec "Decisions"): one `GROUP BY cik`
over `filing_index` in CIK slices, each on its own short read connection; one
`stat` per cache file; a bulk zip's central directory only. It never decompresses a
member or loads a table row into Python.

These are current-state reads with no `known_at` (req 13): no backtest, universe
or signal module may import this one (`tests/lookahead/test_work_units_boundary.py`).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import zipfile
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import duckdb
import polars as pl

from tradepartner.adapters import edgar_raw
from tradepartner.store.build_fingerprint import (
    STAGE_DIGEST_HEX,
    STAGES,
    stage_rules_digest,
    stage_rules_digests,
)
from tradepartner.store.drift_check import session_night
from tradepartner.timeutil import ensure_tz_aware_utc

__all__ = [
    "STAGES",
    "stage_rules_digest",
    "stage_rules_digests",
]

_EASTERN = ZoneInfo("America/New_York")

#: The per-CIK stages the scan digests (req 1); `index`, the SEC-forms stages and
#: `cross` are keyed otherwise.
PER_CIK_STAGES: tuple[str, ...] = ("master", "facts", "statements", "events")

#: The states `classify` returns (req 13).
STATES: tuple[str, ...] = ("current", "stale", "pending", "failed", "fenced")

#: `input_digest` of an adopted unit (spec "Migration" 2): never equal to a computed
#: digest, so the unit is stale and its stored rows serve readers until rebuilt.
UNKNOWN_DIGEST = "unknown"

#: `input_digest` a writer stores when its build saw an input it must re-check on
#: the next run although nothing the scan can stat changed: a cache payload still
#: incomplete, a live item failure that is not quarantined, an incomplete filename
#: fetch, a `master.chains` CIK, an unread-run count at `stamp_sgml_fallback_runs`
#: (the nightly re-reads its SGML headers until an anchor read clears it). These are
#: #2629's every-night touched rules; the sentinel keeps them, so the stale set stays
#: a superset of the touched set.
RETRY_DIGEST = "retry"

_SENTINELS = frozenset({UNKNOWN_DIGEST, RETRY_DIGEST})

#: A `failed` unit waits `2 ** attempts` sessions before it is retried, at most this.
FAILED_BACKOFF_CAP_SESSIONS = 7

#: Tries after which a `failed` unit's backoff sits at the cap (`2 ** attempts` reaches
#: `FAILED_BACKOFF_CAP_SESSIONS`): the unit is "failed past its retry cap" (#4072).
FAILED_CAP_ATTEMPTS = next(a for a in range(64) if 2**a >= FAILED_BACKOFF_CAP_SESSIONS)

#: Default CIKs per scan slice: one slice's read stays far under the 5 s hold
#: (req 7) at 58k CIKs. A keyword argument, so `maintenance` config can pass its own.
SCAN_SLICE_CIKS = 2000

#: The cache files each per-CIK stage stats (the spec's "Input digest" column; the
#: stamps file also enters `master`, whose cover reads are keyed by it). `facts` also
#: takes the bulk companyfacts member (`CikInputs.bulk_member`).
STAGE_CACHES: dict[str, tuple[str, ...]] = {
    "master": ("submissions", "stamps"),
    "facts": ("facts",),
    "statements": ("statements", "stamps"),
    "events": ("submissions",),
}


@dataclass(frozen=True)
class UnitRow:
    """One `work_units` row."""

    stage: str
    unit_key: str
    input_digest: str
    rules_digest: str
    status: str
    rows_written: int
    run_id: str
    committed_at: datetime
    attempts: int = 1
    last_error: str | None = None


def _digest(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()[:STAGE_DIGEST_HEX]


def _sessions_between(earlier: datetime, later: datetime) -> int:
    """XNYS sessions from `earlier` to `later` (Eastern dates), never negative."""
    start = earlier.astimezone(_EASTERN).date()
    end = later.astimezone(_EASTERN).date()
    return max(session_night(end) - session_night(start), 0)


def classify(row: UnitRow | None, input_digest: str, rules_digest: str, now: datetime) -> str:
    """The unit's state now: current, stale, pending, failed or fenced.

    - No row: `pending`.
    - `done`: `current` when both digests equal the row's and the row's input digest
      is no sentinel (`UNKNOWN_DIGEST`, `RETRY_DIGEST`); else `stale`.
    - `fenced`: stays `fenced` until its input digest moves (its failure-store
      entries are in it), or its rules move; then `stale`.
    - `failed`: stays `failed` for `2 ** attempts` sessions after `committed_at`,
      capped at `FAILED_BACKOFF_CAP_SESSIONS`; then `stale`.
    """
    if row is None:
        return "pending"
    now = ensure_tz_aware_utc(now, field_name="now")
    same = (
        row.input_digest == input_digest
        and row.rules_digest == rules_digest
        and row.input_digest not in _SENTINELS
    )
    if row.status == "done":
        return "current" if same else "stale"
    if row.status == "fenced":
        return "fenced" if same else "stale"
    if row.status == "failed":
        wait = min(2 ** max(row.attempts, 0), FAILED_BACKOFF_CAP_SESSIONS)
        due = _sessions_between(row.committed_at, now) >= wait
        return "stale" if due else "failed"
    raise ValueError(f"unknown work_units status {row.status!r}")


# --- the scan -------------------------------------------------------------------------


def settled_through(now: datetime, settle_days: int) -> date | None:
    """The last day of the latest quarter settled at `now`: `settle_days` past the
    quarter's Eastern end, as `EdgarFilingSource._settled` reads it."""
    now = ensure_tz_aware_utc(now, field_name="now")
    local = now.astimezone(_EASTERN).date()
    year, number = local.year, (local.month - 1) // 3 + 1
    for _ in range(4):
        end = datetime(year + number // 4, number % 4 * 3 + 1, 1, tzinfo=_EASTERN)
        if now >= end + timedelta(days=settle_days):
            return end.date() - timedelta(days=1)
        year, number = (year, number - 1) if number > 1 else (year - 1, 4)
    return None


@dataclass(frozen=True)
class ScanClock:
    """The clock-derived values #2629's touched rules name (spec, `master` inputs).

    `fsn_starts` are the first days of the FSN periods published at `now`;
    `lag_start` is the latest of them (the FSN lag window's start).
    """

    now: datetime
    settled_through: date | None
    fsn_starts: tuple[date, ...] = ()

    @property
    def lag_start(self) -> date | None:
        """The FSN lag window's start, or None with no period."""
        return max(self.fsn_starts) if self.fsn_starts else None


@dataclass(frozen=True)
class IndexSignal:
    """One CIK's `filing_index` aggregate: a content digest and clock counts."""

    rows_md5: str
    settled_rows: int
    known_rows: int
    lag_rows: int
    last_accepted: datetime | None
    symbol_changes_known: int = 0
    #: (count, latest known_at in microseconds) of the CIK's `snapshot_sightings`
    #: known by now: a first sighting waits for its confirming build (#2295,
    #: `ingest._pending_snapshot_ciks`), and every unconfirmed night records another.
    sightings: tuple[int, int | None] = (0, None)


@dataclass
class ScanResult:
    """The scan's per-CIK signals and every read connection's hold in seconds."""

    signals: dict[str, IndexSignal]
    read_holds: list[float] = field(default_factory=list)


#: The scan's three per-CIK reads; `{where}` is `_RANGE` (the full scan's contiguous
#: CIK slice) or `_LISTED` (a named list of CIKs, #4083), with `{cik}` the column.
_INDEX_SQL = """
SELECT
    cik,
    md5(string_agg(
        accession || '|' || CAST(epoch_us(known_at) AS VARCHAR) || '|' || form || '|'
        || CAST(listed_on AS VARCHAR) || '|' || CAST(filed_on AS VARCHAR) || '|'
        || CAST(epoch_us(accepted_at) AS VARCHAR),
        ';' ORDER BY accession, known_at
    )),
    count(*) FILTER (WHERE filed_on <= ?),
    count(*) FILTER (WHERE accepted_at <= ?),
    count(*) FILTER (WHERE accepted_at >= ?),
    max(accepted_at)
FROM filing_index
WHERE {where}
GROUP BY cik
"""

_SYMBOL_SQL = """
SELECT regexp_extract(security_id, '^[0-9]+') AS cik, count(*)
FROM symbol_changes
WHERE known_at <= ? AND {where}
GROUP BY 1
"""

_SIGHTINGS_SQL = """
SELECT cik, count(*), max(epoch_us(known_at))
FROM snapshot_sightings
WHERE known_at <= ? AND {where}
GROUP BY cik
"""

#: A contiguous slice of the sorted CIK list: two parameters, low and high.
_RANGE = "{cik} >= ? AND {cik} <= ?"
#: A named list: one `VARCHAR[]` parameter, a semi-join on the listed CIKs, so only
#: their rows reach the aggregate. A batch in priority order spans the whole CIK
#: space; its range would cover nearly every row of `filing_index`, and the per-CIK
#: `string_agg` over all of them overran the maintenance memory cap (#4083).
_LISTED = "{cik} IN (SELECT unnest(?::VARCHAR[]))"

_SYMBOL_CIK = "regexp_extract(security_id, '^[0-9]+')"


def _reads(where: str) -> tuple[str, str, str]:
    """The index, symbol and sightings reads with `where` (`_RANGE` or `_LISTED`)."""
    return (
        _INDEX_SQL.format(where=where.format(cik="cik")),
        _SYMBOL_SQL.format(where=where.format(cik=_SYMBOL_CIK)),
        _SIGHTINGS_SQL.format(where=where.format(cik="cik")),
    )


#: The full scan's range reads and a named list's reads.
_INDEX_SLICE_SQL, _SYMBOL_SLICE_SQL, _SIGHTINGS_SLICE_SQL = _reads(_RANGE)
_INDEX_LIST_SQL, _SYMBOL_LIST_SQL, _SIGHTINGS_LIST_SQL = _reads(_LISTED)

Connect = Callable[[], AbstractContextManager[duckdb.DuckDBPyConnection]]


def _utc_midnight(day: date) -> datetime:
    """A period start as the ingest's clock rules compare it: UTC midnight."""
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def _slices(ciks: Sequence[str], size: int) -> list[tuple[str, str]]:
    if size < 1:
        raise ValueError(f"slice size must be positive, got {size}")
    return [(ciks[i], ciks[min(i + size, len(ciks)) - 1]) for i in range(0, len(ciks), size)]


def scan_index(
    connect: Connect,
    clock: ScanClock,
    *,
    slice_ciks: int = SCAN_SLICE_CIKS,
    ciks: Collection[str] | None = None,
) -> ScanResult:
    """Read every issuer CIK's `filing_index` signal, one CIK slice per connection.

    `connect` opens a short read-only connection (the `_IndexReadProxy` pattern);
    each slice opens its own, so no hold spans the scan (req 7). Each hold is
    recorded in `read_holds`.

    Without `ciks`, the CIKs of `filing_index` are listed, then read in contiguous
    CIK ranges. With `ciks`, only those are read, by list: each slice of the sorted
    list is a semi-join on its CIKs, never a CIK range (#4083), so a batch whose CIKs
    span the CIK space aggregates its own rows alone. A named CIK with no index row
    has no signal, as in the full scan.
    """
    now = ensure_tz_aware_utc(clock.now, field_name="clock.now")
    result = ScanResult(signals={})
    settled = clock.settled_through or date.min
    lag = clock.lag_start
    lag_at = _utc_midnight(lag) if lag is not None else now
    parts: list[list[Any]]
    if ciks is None:
        started = time.monotonic()
        with connect() as conn:
            listed = [
                cik
                for (cik,) in conn.execute(
                    "SELECT DISTINCT cik FROM filing_index ORDER BY cik"
                ).fetchall()
            ]
        result.read_holds.append(time.monotonic() - started)
        parts = [[low, high] for low, high in _slices(listed, slice_ciks)]
        index_sql, symbol_sql, sightings_sql = (
            _INDEX_SLICE_SQL,
            _SYMBOL_SLICE_SQL,
            _SIGHTINGS_SLICE_SQL,
        )
    else:
        if slice_ciks < 1:
            raise ValueError(f"slice size must be positive, got {slice_ciks}")
        named = sorted(set(ciks))
        parts = [[named[i : i + slice_ciks]] for i in range(0, len(named), slice_ciks)]
        index_sql, symbol_sql, sightings_sql = (
            _INDEX_LIST_SQL,
            _SYMBOL_LIST_SQL,
            _SIGHTINGS_LIST_SQL,
        )
    for part in parts:
        started = time.monotonic()
        with connect() as conn:
            rows = conn.execute(index_sql, [settled, now, lag_at, *part]).fetchall()
            symbols = dict(conn.execute(symbol_sql, [now, *part]).fetchall())
            sightings = {
                cik: (int(count), latest)
                for cik, count, latest in conn.execute(sightings_sql, [now, *part]).fetchall()
            }
        result.read_holds.append(time.monotonic() - started)
        for cik, md5, settled_rows, known_rows, lag_rows, last in rows:
            result.signals[cik] = IndexSignal(
                md5,
                settled_rows,
                known_rows,
                lag_rows if clock.lag_start is not None else 0,
                last,
                int(symbols.get(cik, 0)),
                sightings.get(cik, (0, None)),
            )
    return result


def stat_signature(path: Path) -> tuple[int, int] | None:
    """(mtime_ns, size) of a cache file from one `stat`, or None when absent."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size


def zip_members(path: Path) -> dict[str, tuple[int, int]]:
    """Each member's (CRC-32, size) from a zip's central directory; no member is
    read or decompressed. An absent or unreadable zip has no members."""
    try:
        with zipfile.ZipFile(path) as archive:
            return {info.filename: (info.CRC, info.file_size) for info in archive.infolist()}
    except (OSError, zipfile.BadZipFile):
        return {}


@dataclass(frozen=True)
class CikInputs:
    """One CIK's inputs outside the store, read by the caller without content.

    `caches` maps a cache name (`STAGE_CACHES`) to its file; `bulk_member` is the
    companyfacts member's (CRC-32, size); `snapshot` the (ticker, exchange) pairs
    of the company snapshot; `per_name` every per-name list entry naming the CIK
    (list, entry, value); `failures` its failure-store entries (accession,
    quarantined, accepted), every CIK listing the accession included; `unread_reached`
    whether its unread-run count reached `edgar.stamp_sgml_fallback_runs`;
    `zip_absent` that the cached companyfacts zip was read and has no member for it
    (#4221: nothing to derive; `statements` then digests the `master` input alone, so
    a later zip that carries the CIK moves the digest and the unit is stale again).
    """

    caches: Mapping[str, Path] = field(default_factory=dict)
    bulk_member: tuple[int, int] | None = None
    snapshot: frozenset[tuple[str, str]] = frozenset()
    per_name: frozenset[tuple[str, str, str]] = frozenset()
    failures: frozenset[tuple[str, bool, bool]] = frozenset()
    unread_reached: bool = False
    zip_absent: bool = False


def _fsn_count(signal: IndexSignal, clock: ScanClock) -> int:
    """FSN periods published whose start is at or before the CIK's latest acceptance:
    a new period re-reads every CIK accepted since its start, as #2629's rule does."""
    if signal.last_accepted is None:
        return 0
    return sum(1 for start in clock.fsn_starts if _utc_midnight(start) <= signal.last_accepted)


def input_digests(
    signals: Mapping[str, IndexSignal],
    inputs: Mapping[str, CikInputs],
    clock: ScanClock,
) -> dict[str, dict[str, str]]:
    """Each per-CIK stage's input digest for every CIK in `signals`, by stage.

    `master` covers the CIK's index row contents, its submissions and stamps cache
    stats, snapshot, per-name and failure-store entries, and the clock values (rows
    in settled quarters, rows known by now, rows inside the FSN lag window, FSN
    periods published since its latest acceptance, name changes known by now, the
    unread-run flag). `facts`, `statements` and `events` cover their caches plus the
    CIK's `master` digest, so a redone master makes them stale (spec "Propagation").
    """
    out: dict[str, dict[str, str]] = {stage: {} for stage in PER_CIK_STAGES}
    for cik, signal in signals.items():
        given = inputs.get(cik, CikInputs())

        def stats(stage: str, given: CikInputs = given) -> dict[str, Any]:
            return {
                name: stat_signature(given.caches[name]) if name in given.caches else None
                for name in STAGE_CACHES[stage]
            }

        master = _digest(
            {
                "index": signal.rows_md5,
                "settled": signal.settled_rows,
                "known": signal.known_rows,
                "lag": signal.lag_rows,
                "fsn": _fsn_count(signal, clock),
                "names": signal.symbol_changes_known,
                "sightings": list(signal.sightings),
                "caches": stats("master"),
                "snapshot": sorted(given.snapshot),
                "per_name": sorted(given.per_name),
                "failures": sorted(given.failures),
                "unread": given.unread_reached,
            }
        )
        out["master"][cik] = master
        out["facts"][cik] = _digest(
            {"master": master, "caches": stats("facts"), "bulk": given.bulk_member}
        )
        out["statements"][cik] = _digest(
            {"master": master, "absent_from_companyfacts": True}
            if given.zip_absent
            else {"master": master, "caches": stats("statements")}
        )
        out["events"][cik] = _digest({"master": master, "caches": stats("events")})
    return out


def cross_input_digest(master: Mapping[str, str], facts: Mapping[str, str]) -> str:
    """The `cross` unit's input digest: the set of `master` and `facts` (key, input
    digest) pairs, since its chain and unmatched clauses read both builds."""
    return _digest({"master": sorted(master.items()), "facts": sorted(facts.items())})


# --- the ledger -----------------------------------------------------------------------

_COLUMNS = (
    "stage, unit_key, input_digest, rules_digest, status, rows_written, run_id, "
    "committed_at, attempts, last_error"
)


def record_units(conn: duckdb.DuckDBPyConnection, rows: Iterable[UnitRow]) -> int:
    """Replace each unit's row in place, inside the caller's transaction (req 2)."""
    values = [
        (
            r.stage,
            r.unit_key,
            r.input_digest,
            r.rules_digest,
            r.status,
            r.rows_written,
            r.run_id,
            ensure_tz_aware_utc(r.committed_at, field_name="committed_at"),
            r.attempts,
            r.last_error,
        )
        for r in rows
    ]
    if values:
        conn.executemany(
            f"INSERT OR REPLACE INTO work_units ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            values,
        )
    return len(values)


def read_units(
    conn: duckdb.DuckDBPyConnection, stage: str, keys: Collection[str] | None = None
) -> dict[str, UnitRow]:
    """The stage's ledger rows by key (all of them, or only `keys`)."""
    sql = f"SELECT {_COLUMNS} FROM work_units WHERE stage = ?"
    params: list[Any] = [stage]
    if keys is not None:
        sql += " AND unit_key IN (SELECT unnest(?::VARCHAR[]))"
        params.append(sorted(keys))
    return {row[1]: UnitRow(*row) for row in conn.execute(sql, params).fetchall()}


@dataclass(frozen=True)
class UnitStatus:
    """One unit's state for `unit_status`."""

    key: str
    state: str
    rules_digest: str | None
    committed_at: datetime | None


def unit_status(
    conn: duckdb.DuckDBPyConnection,
    stage: str,
    digests: Mapping[str, str],
    rules_digest: str,
    now: datetime,
    equivalent: Collection[str] = (),
) -> list[UnitStatus]:
    """Every unit of `stage` named in `digests` or the ledger, with its state, the
    rules digest it was built under and when it committed, in key order.

    Pass the full scan's digests: a ledger key missing from `digests` reads stale.
    A key in `equivalent` was built under rules that differ from `rules_digest` only
    by tags it does not carry (#4221): its row is classified as built under
    `rules_digest`.
    """
    rows = read_units(conn, stage)
    out = []
    for key in sorted(digests.keys() | rows.keys()):
        row = rows.get(key)
        if row is not None and key in equivalent:
            row = replace(row, rules_digest=rules_digest)
        # A ledger row whose key the scan no longer lists is stale, never current.
        state = classify(row, digests.get(key, UNKNOWN_DIGEST), rules_digest, now)
        out.append(
            UnitStatus(
                key,
                state,
                None if row is None else row.rules_digest,
                None if row is None else row.committed_at,
            )
        )
    return out


def stale_units(
    conn: duckdb.DuckDBPyConnection,
    stage: str,
    digests: Mapping[str, str],
    rules_digest: str,
    now: datetime,
    equivalent: Collection[str] = (),
) -> frozenset[str]:
    """The keys of `stage` to process: stale or pending (req 3, P1)."""
    return frozenset(
        s.key
        for s in unit_status(conn, stage, digests, rules_digest, now, equivalent)
        if s.state in ("stale", "pending")
    )


def complete_ciks(
    conn: duckdb.DuckDBPyConnection,
    stages: Sequence[str],
    digests: Mapping[str, Mapping[str, str]],
    rules: Mapping[str, str],
    now: datetime,
) -> frozenset[str]:
    """CIKs whose unit is current in every one of `stages` (req 13, P5)."""
    complete: set[str] | None = None
    for stage in stages:
        current = {
            s.key
            for s in unit_status(conn, stage, digests[stage], rules[stage], now)
            if s.state == "current"
        }
        complete = current if complete is None else complete & current
    return frozenset(complete or ())


def failed_past_cap(row: UnitRow) -> bool:
    """Whether `row` is `failed` with its backoff at the cap (#4072)."""
    return row.status == "failed" and row.attempts >= FAILED_CAP_ATTEMPTS


def failed_past_cap_keys(conn: duckdb.DuckDBPyConnection, stage: str) -> set[str]:
    """The stage's keys whose unit is `failed` past its retry cap: one filtered read."""
    return {
        str(r[0])
        for r in conn.execute(
            "SELECT unit_key FROM work_units WHERE stage = ? AND status = 'failed' "
            "AND attempts >= ?",
            [stage, FAILED_CAP_ATTEMPTS],
        ).fetchall()
    }


def census(conn: duckdb.DuckDBPyConnection) -> dict[str, dict[tuple[str, str], int]]:
    """Ledger counts by stage, then by (status, rules_digest): one GROUP BY, no rows."""
    out: dict[str, dict[tuple[str, str], int]] = {}
    for stage, status, rules, count in conn.execute(
        "SELECT stage, status, rules_digest, count(*) FROM work_units GROUP BY ALL ORDER BY ALL"
    ).fetchall():
        out.setdefault(stage, {})[(status, rules)] = int(count)
    return out


# --- batch reads and budgets (DP5, `ingest_units`) ------------------------------------

#: A DuckDB size string as `MaintenanceConfig` validates it; checked again here,
#: since it is interpolated into a `SET` statement.
_DUCKDB_SIZE = re.compile(r"\d+(\.\d+)?(KB|MB|GB|TB|KiB|MiB|GiB|TiB)", re.IGNORECASE)


def configure_budget(
    conn: duckdb.DuckDBPyConnection, *, memory_limit: str, threads: int, temp_limit: str
) -> None:
    """Cap one units-path connection (req 12): DuckDB's memory, threads and temp spill.

    Applied to every connection `ingest_units` opens, never to a daily path's, so a
    temp cap can never fail a price, FRED or paper query. Raises `ValueError` for a
    size that is not a DuckDB size string or a thread count below 1 (bad input
    never reaches the `SET`)."""
    for name, value in (("memory_limit", memory_limit), ("temp_limit", temp_limit)):
        if not _DUCKDB_SIZE.fullmatch(value):
            raise ValueError(f"{name} must be a DuckDB size string, got {value!r}")
    if int(threads) < 1:
        raise ValueError(f"threads must be at least 1, got {threads!r}")
    conn.execute(f"SET memory_limit='{memory_limit}'")
    conn.execute(f"SET threads={int(threads)}")
    conn.execute(f"SET max_temp_directory_size='{temp_limit}'")


class ReadProxy:
    """The adapter's store-read interface (`_IndexReadProxy`'s shape): one short
    read-only connection per query, opened by `connect` (which applies the budget),
    each hold appended to `holds` in seconds (req 7: no connection is held for a
    build, and every read hold is recorded)."""

    def __init__(self, connect: Connect, holds: list[float]) -> None:
        self._connect = connect
        self.holds = holds

    def execute(self, sql: str, params: Sequence[object] | None = None) -> _Buffered:
        """Run one query on its own connection and return its rows, buffered."""
        started = time.monotonic()
        try:
            with self._connect() as conn:
                cursor = conn.execute(sql, params or [])
                return _Buffered(cursor.fetchall(), cursor.description)
        finally:
            self.holds.append(time.monotonic() - started)


class _Buffered:
    """A fetched result with the cursor methods the adapter's readers call."""

    def __init__(self, rows: list[tuple[Any, ...]], description: Any) -> None:
        self._rows = rows
        self.description = description

    def fetchall(self) -> list[tuple[Any, ...]]:
        rows, self._rows = self._rows, []
        return rows

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows.pop(0) if self._rows else None


#: Stored rows per CIK in the tables that size a batch (req 7): `facts` by its
#: security's CIK, `statement_facts` and `filing_index` by `cik`. Grouped over each
#: whole table, with no CIK filter: a `list_contains($ciks, ...)` filter cannot
#: prune, so a sliced read re-scanned every table per slice (#4075, 2.4 s x 170
#: slices on the 340k-CIK store), while one grouped pass over all three takes a
#: fraction of a second and returns one row per stored CIK.
_PREDICTED_SQL = """
SELECT cik, sum(n) FROM (
    SELECT substr(security_id, 1, 10) AS cik, count(*) AS n FROM facts GROUP BY 1
    UNION ALL
    SELECT cik, count(*) FROM statement_facts GROUP BY 1
    UNION ALL
    SELECT cik, count(*) FROM filing_index GROUP BY 1
) GROUP BY cik
"""


def predicted_rows(conn: duckdb.DuckDBPyConnection, ciks: Collection[str]) -> dict[str, int]:
    """Each CIK's predicted batch rows (req 7): its stored rows in `facts`,
    `statement_facts` and `filing_index`. A CIK with none is 0. One grouped read
    over each whole table, whatever the number of `ciks` (#4075); the counts of
    CIKs not asked for are dropped here."""
    out = dict.fromkeys(sorted(set(ciks)), 0)
    if out:
        for cik, count in conn.execute(_PREDICTED_SQL).fetchall():
            if cik in out:
                out[cik] = int(count)
    return out


#: The tables each per-CIK stage writes, and how a row names its CIK.
STAGE_TABLES: dict[str, tuple[tuple[str, str], ...]] = {
    "master": (
        ("securities", "substr(security_id, 1, 10)"),
        ("listings", "substr(security_id, 1, 10)"),
        ("delistings", "substr(security_id, 1, 10)"),
        ("classifications", "substr(security_id, 1, 10)"),
    ),
    "facts": (("facts", "substr(security_id, 1, 10)"),),
    "statements": (("statement_facts", "cik"),),
    "events": (("filing_events", "cik"),),
}


def stamped_rows(
    conn: duckdb.DuckDBPyConnection, ingested_at: datetime, ciks: Collection[str]
) -> dict[tuple[str, str], int]:
    """Rows stamped `ingested_at` per (stage, CIK) among `ciks`: what one batch wrote,
    read under its own lock (its stamp is unique to it, and the newest in the store,
    so the scan prunes to the newest row groups)."""
    at = ensure_tz_aware_utc(ingested_at, field_name="ingested_at")
    wanted = sorted(set(ciks))
    out: dict[tuple[str, str], int] = {}
    if not wanted:
        return out
    for stage, tables in STAGE_TABLES.items():
        for table, cik_sql in tables:
            for cik, count in conn.execute(
                f"SELECT {cik_sql}, count(*) FROM {table} WHERE ingested_at = $at "
                f"AND list_contains($ciks::VARCHAR[], {cik_sql}) GROUP BY 1",
                {"at": at, "ciks": wanted},
            ).fetchall():
                out[(stage, cik)] = out.get((stage, cik), 0) + int(count)
    return out


# --- maintain's ledger reads and adoption (DP6, `maintain`) ---------------------------


def quarter_digest(conn: duckdb.DuckDBPyConnection, year: int, number: int) -> str | None:
    """An `index` unit's input digest: the quarter's stored index files (path,
    last_modified, size, sha256) under `<year>/QTR<number>/`, or None with none."""
    rows = conn.execute(
        "SELECT path, epoch_us(last_modified), size, sha256 FROM edgar_index_files "
        "WHERE path LIKE ? ORDER BY path",
        [f"%/{int(year)}/QTR{int(number)}/%"],
    ).fetchall()
    return _digest([list(row) for row in rows]) if rows else None


@dataclass(frozen=True)
class SeedRows:
    """What the `edgar_index` run rows prove (spec "Migration" 1, 3): the last `ok`
    row's message and cursor, the `partial` `rebuild_index` rows after it (message,
    cursor), and the count of `statement_backfill` rows after it."""

    last_ok: tuple[str, str] | None
    partials: tuple[tuple[str, str], ...]
    backfill_rows: int


def seed_rows(conn: duckdb.DuckDBPyConnection) -> SeedRows:
    """The `edgar_index` run rows adoption reads, in commit order."""
    last = conn.execute(
        "SELECT rowid, message, chunk_cursor FROM ingestion_runs "
        "WHERE source = 'edgar_index' AND status = 'ok' ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    floor = last[0] if last is not None else -1
    partials = conn.execute(
        "SELECT message, chunk_cursor FROM ingestion_runs WHERE source = 'edgar_index' "
        "AND mode = 'rebuild_index' AND status = 'partial' AND rowid > ? ORDER BY rowid",
        [floor],
    ).fetchall()
    backfill = conn.execute(
        "SELECT count(*) FROM ingestion_runs WHERE source = 'edgar_index' "
        "AND mode = 'statement_backfill' AND rowid > ?",
        [floor],
    ).fetchone()
    return SeedRows(
        None if last is None else (str(last[1] or ""), str(last[2] or "")),
        tuple((str(m or ""), str(c or "")) for m, c in partials),
        int(backfill[0]) if backfill is not None else 0,
    )


def index_ciks(conn: duckdb.DuckDBPyConnection) -> list[str]:
    """Every CIK of `filing_index`, in order: the per-CIK unit keys (req 1)."""
    found = conn.execute("SELECT DISTINCT cik FROM filing_index ORDER BY 1").fetchall()
    return [cik for (cik,) in found]


def stored_ciks(conn: duckdb.DuckDBPyConnection) -> frozenset[str]:
    """CIKs with stored derived rows: securities, statement facts or filing events."""
    found = conn.execute(
        "SELECT cik FROM securities UNION SELECT cik FROM statement_facts "
        "UNION SELECT cik FROM filing_events"
    ).fetchall()
    return frozenset(cik for (cik,) in found if cik is not None)


def ciks_without_row(conn: duckdb.DuckDBPyConnection, stage: str) -> int:
    """`filing_index` CIKs with no ledger row in `stage` (its pending units)."""
    found = conn.execute(
        "SELECT count(DISTINCT cik) FROM filing_index WHERE cik NOT IN "
        "(SELECT unit_key FROM work_units WHERE stage = ?)",
        [stage],
    ).fetchone()
    return int(found[0]) if found is not None else 0


def insert_absent(conn: duckdb.DuckDBPyConnection, rows: Sequence[UnitRow]) -> int:
    """Insert the `rows` whose (stage, key) has no ledger row yet, in one statement
    inside the caller's transaction (adoption never replaces a row); returns how many."""
    if not rows:
        return 0
    frame = pl.DataFrame(
        {
            "stage": [r.stage for r in rows],
            "unit_key": [r.unit_key for r in rows],
            "input_digest": [r.input_digest for r in rows],
            "rules_digest": [r.rules_digest for r in rows],
            "status": [r.status for r in rows],
            "rows_written": [r.rows_written for r in rows],
            "run_id": [r.run_id for r in rows],
            "committed_at": [
                ensure_tz_aware_utc(r.committed_at, field_name="committed_at") for r in rows
            ],
            "attempts": [r.attempts for r in rows],
        }
    )

    def count() -> int:
        found = conn.execute("SELECT count(*) FROM work_units").fetchone()
        return int(found[0]) if found is not None else 0

    conn.register("_absent_units", frame)
    try:
        before = count()
        conn.execute(
            f"INSERT INTO work_units ({_COLUMNS}) "
            "SELECT a.stage, a.unit_key, a.input_digest, a.rules_digest, a.status, "
            "a.rows_written, a.run_id, a.committed_at, a.attempts, NULL FROM _absent_units a "
            "WHERE NOT EXISTS (SELECT 1 FROM work_units w "
            "WHERE w.stage = a.stage AND w.unit_key = a.unit_key)"
        )
        return count() - before
    finally:
        conn.unregister("_absent_units")


# --- scoped statements (#4221) --------------------------------------------------------


def zip_member_name(cik: str) -> str:
    """The companyfacts zip's member for a 10-digit CIK."""
    return f"CIK{cik}.json"


def zip_built_at(path: Path) -> datetime | None:
    """When SEC built the cached zip (`edgar_raw.bulk_built_at`: its sidecar's
    `Last-Modified`, else the file's mtime), tz-aware UTC; None when it is absent. The
    download time is later than the build, so it must not stand for it (#2837)."""
    return edgar_raw.bulk_built_at(path)


def statement_cache_empty(path: Path) -> bool:
    """Whether a CIK's statement cache file is absent or holds no record and no conflict."""
    try:
        data = json.loads(path.read_bytes())
        return bool(data["records"] == [] and data["conflicts"] == [])
    except FileNotFoundError:
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def zip_carriers(
    path: Path,
    ciks: Collection[str],
    tags: Collection[str],
    last_accepted: Mapping[str, datetime | None],
) -> frozenset[str] | None:
    """The CIKs among `ciks` that may gain rows from `tags` (`taxonomy:tag`), by one
    read of their companyfacts members; None when the zip cannot be read.

    A CIK is a carrier when its member names a tag (the quoted local name, whatever
    its taxonomy: it never misses one, and a rare false hit only queues a CIK that
    gains no rows), and also when the zip cannot show it carries none: it has no
    member or an empty one (the derive asks the per-CIK API then), or the zip was
    built before the CIK's latest acceptance (the member trails its filings).
    """
    needles = [f'"{tag.partition(":")[2]}"'.encode() for tag in tags]
    built = zip_built_at(path)
    found: set[str] = set()
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            for cik in sorted(ciks):
                accepted = last_accepted.get(cik)
                if (
                    zip_member_name(cik) not in names
                    or built is None
                    or (accepted is not None and built < accepted)
                ):
                    found.add(cik)
                    continue
                body = archive.read(zip_member_name(cik))
                if b'"facts"' not in body or any(needle in body for needle in needles):
                    found.add(cik)
    except (OSError, zipfile.BadZipFile):
        return None
    return frozenset(found)


def rules_equivalent(
    rows: Mapping[str, UnitRow],
    prior: Mapping[str, frozenset[str]],
    carriers: Callable[[Collection[str], Collection[str]], frozenset[str] | None],
) -> dict[str, str]:
    """Units built under an earlier tag generation that need no rebuild (#4221): the
    key mapped to its row's rules digest.

    A row qualifies when it is `done` or `fenced` with a real input digest (an
    `unknown` or `retry` unit re-derives) and was built under a digest of `prior`
    (`build_fingerprint.prior_statement_digests`, tags appended since). It stays stale
    when its CIK carries one of those tags, and when `carriers` cannot read the zip.
    """
    by_digest: dict[str, list[str]] = {}
    for key, row in rows.items():
        if (
            row.status in ("done", "fenced")
            and row.input_digest not in _SENTINELS
            and row.rules_digest in prior
        ):
            by_digest.setdefault(row.rules_digest, []).append(key)
    out: dict[str, str] = {}
    for digest, keys in by_digest.items():
        hit = carriers(keys, prior[digest])
        if hit is None:
            continue
        out.update({key: digest for key in keys if key not in hit})
    return out


def relabel_rules(
    conn: duckdb.DuckDBPyConnection, stage: str, moves: Mapping[str, str], rules_digest: str
) -> int:
    """Move each key of `moves` (key to the digest it was built under) to `rules_digest`
    in place: only a row still at that digest moves. Returns the rows moved."""
    moved = 0
    for old in sorted(set(moves.values())):
        keys = sorted(k for k, v in moves.items() if v == old)
        for start in range(0, len(keys), 5000):
            conn.execute(
                "UPDATE work_units SET rules_digest = ? WHERE stage = ? AND rules_digest = ? "
                "AND unit_key IN (SELECT unnest(?::VARCHAR[]))",
                [rules_digest, stage, old, keys[start : start + 5000]],
            )
            moved += len(keys[start : start + 5000])
    return moved
