"""Store side of the scoped Form 25 backfill (#4104): which missing Form 25
accessions to replay, a scratch index for the adapter, and the batch write.
The runner is `tradepartner.ingest_delisting_backfill`."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Any

import duckdb

from tradepartner.config import Settings
from tradepartner.store import filing_index, schema
from tradepartner.store.db import configure_connection, insert_row
from tradepartner.store.delistings import LISTED, listing_ends_as_of
from tradepartner.timeutil import ensure_tz_aware_utc


def candidate_accessions(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    t: datetime,
    *,
    after: str = "",
    since: date | None = None,
    limit: int = 100,
    live_only: bool = True,
) -> tuple[str, ...]:
    """Missing Form 25 accessions on CIKs with an exchange listing live at `t`
    (with `live_only=False`, on any CIK with a listing row: the rows a rebuild
    would add for names already ended by other evidence).

    `after` is the last completed accession; a caller commits one bounded batch
    and resumes after it. The as-of listing derivation, rather than raw listing
    rows, determines whether a CIK is still live.
    """
    t = ensure_tz_aware_utc(t, field_name="t")
    if limit <= 0:
        raise ValueError("limit must be positive")
    floor = max(settings.edgar.delisting_documents_since, since or date.min)
    candidates = conn.execute(
        "SELECT DISTINCT f.cik, f.accession FROM filing_index f "
        "WHERE f.form IN ('25', '25-NSE', '25/A', '25-NSE/A') "
        "AND f.known_at <= ? AND f.accepted_at <= ? AND f.accession > ? "
        "AND CAST(f.accepted_at AT TIME ZONE 'America/New_York' AS DATE) >= ? "
        "AND NOT EXISTS (SELECT 1 FROM delistings d "
        "WHERE substr(d.security_id, 1, 10) = f.cik AND d.form = f.form "
        "AND d.filed_at = f.accepted_at AND d.known_at <= ?) "
        "ORDER BY f.accession",
        [t, t, after, floor, t],
    ).fetchall()
    if not candidates:
        return ()
    ciks = sorted({cik for cik, _ in candidates})
    ids = [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT security_id FROM listings "
            "WHERE substr(security_id, 1, 10) IN (SELECT unnest(?::VARCHAR[])) "
            "AND known_at <= ?",
            [ciks, t],
        ).fetchall()
    ]
    if not live_only:
        listed = {sid[:10] for sid in ids}
        return tuple(dict.fromkeys(accession for cik, accession in candidates if cik in listed))[
            :limit
        ]
    live_ciks = {
        row["security_id"][:10]
        for row in listing_ends_as_of(conn, t, settings, ids).to_dicts()
        if row["status"] == LISTED
        and row["exchange"] not in ("", "NONE", "OTC")
        and row["valid_from"] <= t.date()
    }
    return tuple(dict.fromkeys(accession for cik, accession in candidates if cik in live_ciks))[
        :limit
    ]


def security_ids_for_ciks(
    conn: duckdb.DuckDBPyConnection, ciks: Sequence[str], t: datetime
) -> list[str]:
    """Every `securities` id of `ciks` known at `t`, sorted."""
    t = ensure_tz_aware_utc(t, field_name="t")
    rows = conn.execute(
        "SELECT DISTINCT security_id FROM securities "
        "WHERE cik IN (SELECT unnest(?::VARCHAR[])) AND known_at <= ? ORDER BY 1",
        [list(ciks), t],
    ).fetchall()
    return [row[0] for row in rows]


def scratch_index(rows: Sequence[filing_index.FilingRow]) -> duckdb.DuckDBPyConnection:
    """An in-memory store holding only `rows` in `filing_index` (and as
    pending copies, so the adapter stamps only them): the backfill reads
    SEC documents without holding a store connection."""
    index = configure_connection(duckdb.connect(":memory:"))
    schema.init_schema(index)
    for row in rows:
        index.execute(
            "INSERT INTO filing_index VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'edgar', 'filing')",
            [
                row.cik,
                row.accession,
                row.form,
                row.company_name,
                row.filed_on,
                row.accepted_at,
                row.listed_on,
                row.list_position,
                row.known_at,
                row.ingested_at,
            ],
        )
        index.execute(
            "INSERT INTO filing_index_pending VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                row.cik,
                row.accession,
                row.form,
                row.company_name,
                row.filed_on,
                row.listed_on,
                row.list_position,
            ],
        )
    return index


def write_batch(
    conn: duckdb.DuckDBPyConnection,
    write: Callable[[str, Sequence[Mapping[str, Any]]], int],
    *,
    listings: Sequence[Mapping[str, Any]],
    delistings: Sequence[Mapping[str, Any]],
    started_at: datetime,
    last_accession: str,
    message: Mapping[str, Any],
) -> int:
    """One backfill batch on `conn`, inside the caller's one write
    transaction (`open_for_write`): `write` (the ingest's
    as-of-changing row writer) adds the transfer listings and the delistings,
    and an `ok` `ingestion_runs` row (source `edgar_delisting_backfill`,
    cursor the batch's last accession) records it. Returns delistings added."""
    write("listings", listings)
    added = write("delistings", delistings)
    insert_row(
        conn,
        "ingestion_runs",
        {
            "run_id": uuid.uuid4().hex,
            "started_at": started_at,
            "finished_at": datetime.now(UTC),
            "status": "ok",
            "source": "edgar_delisting_backfill",
            "mode": "delisting_backfill",
            "rows_added": added,
            "chunk_cursor": last_accession,
            "message": json.dumps(dict(message), sort_keys=True),
        },
    )
    return added


def transfer_candidate_accessions(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    t: datetime,
    *,
    after: str = "",
    limit: int = 100,
) -> tuple[str, ...]:
    """Form 25 accessions that already have a `delistings` row and an 8-A12B
    or 8-A12G from the same CIK accepted within a calendar superset of
    `master.transfer_window_sessions` sessions (#4114): the exchange
    transfers a run before the paired-8-A rule never read. The adapter
    applies the exact session window and reads the 8-A document."""
    t = ensure_tz_aware_utc(t, field_name="t")
    if limit <= 0:
        raise ValueError("limit must be positive")
    # Sessions to calendar days, generously: every weekend and a holiday.
    days = 2 * settings.master.transfer_window_sessions + 4
    floor = settings.edgar.delisting_documents_since
    rows = conn.execute(
        "SELECT DISTINCT f.accession FROM filing_index f "
        "JOIN filing_index r ON r.cik = f.cik AND r.form IN ('8-A12B', '8-A12G') "
        "AND r.known_at <= ? AND r.accepted_at <= ? "
        "AND abs(date_diff('day', r.accepted_at, f.accepted_at)) <= ? "
        "WHERE f.form IN ('25', '25-NSE', '25/A', '25-NSE/A') "
        "AND f.known_at <= ? AND f.accepted_at <= ? AND f.accession > ? "
        "AND CAST(f.accepted_at AT TIME ZONE 'America/New_York' AS DATE) >= ? "
        "AND EXISTS (SELECT 1 FROM delistings d "
        "WHERE substr(d.security_id, 1, 10) = f.cik AND d.form = f.form "
        "AND d.filed_at = f.accepted_at AND d.known_at <= ?) "
        "ORDER BY f.accession LIMIT ?",
        [t, t, days, t, t, after, floor, t, limit],
    ).fetchall()
    return tuple(row[0] for row in rows)
