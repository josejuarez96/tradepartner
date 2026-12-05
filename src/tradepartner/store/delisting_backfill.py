"""Select only missing Form 25 episodes for a bounded one-time replay."""

from __future__ import annotations

from datetime import date, datetime

import duckdb

from tradepartner.config import Settings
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
) -> tuple[str, ...]:
    """Missing Form 25 accessions on CIKs with an exchange listing live at `t`.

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
