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
import time
import zipfile
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import duckdb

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


_INDEX_SLICE_SQL = """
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
WHERE cik >= ? AND cik <= ?
GROUP BY cik
"""

_SYMBOL_SLICE_SQL = """
SELECT regexp_extract(security_id, '^[0-9]+') AS cik, count(*)
FROM symbol_changes
WHERE known_at <= ? AND regexp_extract(security_id, '^[0-9]+') BETWEEN ? AND ?
GROUP BY 1
"""

_SIGHTINGS_SLICE_SQL = """
SELECT cik, count(*), max(epoch_us(known_at))
FROM snapshot_sightings
WHERE known_at <= ? AND cik >= ? AND cik <= ?
GROUP BY cik
"""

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
    each slice opens its own, so no hold spans the scan (req 7). With `ciks`, only
    those are read. Each hold is recorded in `read_holds`.
    """
    now = ensure_tz_aware_utc(clock.now, field_name="clock.now")
    result = ScanResult(signals={})
    started = time.monotonic()
    with connect() as conn:
        listed = [
            cik
            for (cik,) in conn.execute(
                "SELECT DISTINCT cik FROM filing_index ORDER BY cik"
            ).fetchall()
        ]
    result.read_holds.append(time.monotonic() - started)
    wanted = set(ciks) if ciks is not None else None
    if wanted is not None:
        listed = [cik for cik in listed if cik in wanted]
    settled = clock.settled_through or date.min
    lag = clock.lag_start
    lag_at = _utc_midnight(lag) if lag is not None else now
    for low, high in _slices(listed, slice_ciks):
        started = time.monotonic()
        with connect() as conn:
            rows = conn.execute(_INDEX_SLICE_SQL, [settled, now, lag_at, low, high]).fetchall()
            symbols = dict(conn.execute(_SYMBOL_SLICE_SQL, [now, low, high]).fetchall())
            sightings = {
                cik: (int(count), latest)
                for cik, count, latest in conn.execute(
                    _SIGHTINGS_SLICE_SQL, [now, low, high]
                ).fetchall()
            }
        result.read_holds.append(time.monotonic() - started)
        for cik, md5, settled_rows, known_rows, lag_rows, last in rows:
            if wanted is not None and cik not in wanted:
                continue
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
    whether its unread-run count reached `edgar.stamp_sgml_fallback_runs`.
    """

    caches: Mapping[str, Path] = field(default_factory=dict)
    bulk_member: tuple[int, int] | None = None
    snapshot: frozenset[tuple[str, str]] = frozenset()
    per_name: frozenset[tuple[str, str, str]] = frozenset()
    failures: frozenset[tuple[str, bool, bool]] = frozenset()
    unread_reached: bool = False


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
        out["statements"][cik] = _digest({"master": master, "caches": stats("statements")})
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
) -> list[UnitStatus]:
    """Every unit of `stage` named in `digests` or the ledger, with its state, the
    rules digest it was built under and when it committed, in key order.

    Pass the full scan's digests: a ledger key missing from `digests` reads stale.
    """
    rows = read_units(conn, stage)
    out = []
    for key in sorted(digests.keys() | rows.keys()):
        row = rows.get(key)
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
) -> frozenset[str]:
    """The keys of `stage` to process: stale or pending (req 3, P1)."""
    return frozenset(
        s.key
        for s in unit_status(conn, stage, digests, rules_digest, now)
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


def census(conn: duckdb.DuckDBPyConnection) -> dict[str, dict[tuple[str, str], int]]:
    """Ledger counts by stage, then by (status, rules_digest): one GROUP BY, no rows."""
    out: dict[str, dict[tuple[str, str], int]] = {}
    for stage, status, rules, count in conn.execute(
        "SELECT stage, status, rules_digest, count(*) FROM work_units GROUP BY ALL ORDER BY ALL"
    ).fetchall():
        out.setdefault(stage, {})[(status, rules)] = int(count)
    return out
