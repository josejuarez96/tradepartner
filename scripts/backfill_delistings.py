"""Replay one bounded batch of missing Form 25 documents from filing_index.

Run again with ``--after`` set to the printed ``next_after`` accession. The
batch commits only if every selected document parses and resolves. Settings
are read from the process environment, never from ``.env``.
"""

from __future__ import annotations

import argparse
import json
import uuid
from datetime import UTC, date, datetime

import duckdb

from tradepartner.adapters.edgar_source import EdgarFilingSource
from tradepartner.config import Settings
from tradepartner.ingest import _add_rows
from tradepartner.store import filing_index, schema
from tradepartner.store.asof import listings_as_of
from tradepartner.store.db import configure_connection, open_for_write, open_read_only
from tradepartner.store.delisting_backfill import candidate_accessions
from tradepartner.store.delistings import build_delistings, transfer_listing_rows
from tradepartner.store.master import MasterBuild, securities_as_of


def main() -> None:
    """Fetch and write one resumable, accession ordered batch."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--after", default="")
    parser.add_argument("--since", type=date.fromisoformat)
    parser.add_argument(
        "--accession", action="append", default=[], help="explicit Form 25 for a transfer repair"
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if len(args.accession) > args.limit:
        parser.error("explicit accessions exceed --limit")
    settings = Settings(_env_file=None)
    now = datetime.now(UTC)
    with open_read_only(settings) as conn:
        accessions = (
            tuple(dict.fromkeys(args.accession))
            if args.accession
            else candidate_accessions(
                conn, settings, now, after=args.after, since=args.since, limit=args.limit
            )
        )
        if not accessions:
            print(json.dumps({"selected": 0, "added": 0, "next_after": args.after}))
            return
        index_rows = filing_index.first_known(conn, now, accessions=accessions)
        explicit_forms = {"25", "25-NSE", "25/A", "25-NSE/A"}
        if args.accession and (
            {row.accession for row in index_rows if row.form in explicit_forms} != set(accessions)
        ):
            raise ValueError("every explicit accession must name a visible Form 25/25-NSE")
        ciks = sorted({row.cik for row in index_rows})
        registrations = [
            row
            for form in ("8-A12B", "8-A12G")
            for row in filing_index.first_known(conn, now, ciks=ciks, form=form)
            if any(
                row.cik == filing.cik
                and abs((row.accepted_at - filing.accepted_at).days)
                <= settings.master.transfer_window_sessions * 2
                for filing in index_rows
            )
        ]
        ids = [
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT security_id FROM securities "
                "WHERE cik IN (SELECT unnest(?::VARCHAR[])) AND known_at <= ?",
                [ciks, now],
            ).fetchall()
        ]
        master = MasterBuild(
            securities=tuple(securities_as_of(conn, now, ids).to_dicts()),
            listings=tuple(listings_as_of(conn, now, ids).to_dicts()),
            unmatched_snapshot=(),
            missing_benchmarks=(),
        )
    # A small in-memory index allows SEC network reads without holding a store
    # connection. Pending copies make the adapter stamp only this batch.
    index = configure_connection(duckdb.connect(":memory:"))
    schema.init_schema(index)
    for row in (*index_rows, *registrations):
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
    source = EdgarFilingSource(settings, clock=lambda: now)
    source.use_index(index)
    try:
        filings = source.delistings(accessions=accessions)
        transfers = source.transfer_registrations(filings)
    finally:
        source.close()
        index.close()
    if {row.accession for row in filings} != set(accessions):
        missing = sorted(set(accessions) - {row.accession for row in filings})
        raise RuntimeError(
            f"batch incomplete; resume with --after {args.after!r}; missing {missing}"
        )
    build = build_delistings(filings, master, ingested_at=now)
    new_listings = transfer_listing_rows(master, build, filings, transfers, ingested_at=now)
    added = 0
    if not args.dry_run:
        with open_for_write(settings) as conn:
            conn.execute("BEGIN TRANSACTION")
            try:
                _add_rows(conn, "listings", new_listings, ingested_at=now, current=False)
                added = _add_rows(
                    conn, "delistings", build.delistings, ingested_at=now, current=False
                )
                conn.execute(
                    "INSERT INTO ingestion_runs VALUES (?, ?, ?, 'ok', 'edgar_delisting_backfill', "
                    "'delisting_backfill', ?, ?, ?)",
                    [
                        uuid.uuid4().hex,
                        now,
                        datetime.now(UTC),
                        added,
                        accessions[-1],
                        json.dumps(
                            {
                                "selected": len(accessions),
                                "transfer_listings": len(new_listings),
                                "unmatched": len(build.unmatched),
                            }
                        ),
                    ],
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
    print(
        json.dumps(
            {
                "selected": len(accessions),
                "derived": len(build.delistings),
                "transfer_listings": len(new_listings),
                "unmatched": sorted(row.accession for row in build.unmatched),
                "added": added,
                "next_after": accessions[-1] if not args.dry_run else args.after,
            }
        )
    )


if __name__ == "__main__":
    main()
