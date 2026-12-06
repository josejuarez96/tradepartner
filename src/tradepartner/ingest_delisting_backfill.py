"""One bounded batch of the scoped Form 25 backfill (#4104).

`uv run python -m tradepartner.ingest_delisting_backfill [--limit N] [--after ACC]
[--transfers | --any-cik] [--dry-run]` reads the Form 25/25-NSE accessions
in `filing_index` that have no `delistings` row and whose CIK still has a
live exchange listing (`--any-cik`: any CIK with a listing row)
(`store.delisting_backfill.candidate_accessions`, accession order), reads
their documents through the EDGAR adapter (cache first, the shared SEC
throttle otherwise), derives their `delistings` rows and paired-8-A transfer
listings with the nightly's own builders, and writes them in one transaction.
Run again with `--after` set to the printed `next_after` to resume. A batch
with a failed document read writes nothing; a document the nightly also
skips (pre-2015, pre-XML, unstamped, unread HTML) is reported as unread.
A CIK with a successor id (`<cik>@<date>`, #820) gets its own master build,
scoped to it as maintain's batch builds it (`successor_master`), for the
successions its Form 25s resolve against; a Form 25 that an id on one side
only (build or store) could change is left out and reported (`left_out`).
Never a full rebuild: only the selected accessions and their CIKs are read.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from functools import partial
from typing import Any, cast

import duckdb

from tradepartner.adapters.edgar_source import EdgarFilingSource
from tradepartner.calendar import next_session
from tradepartner.config import Settings
from tradepartner.ingest import _add_rows, _prefetch, _Recorded
from tradepartner.store import filing_index, work_units
from tradepartner.store.asof import listings_as_of
from tradepartner.store.db import open_for_write, open_read_only
from tradepartner.store.delisting_backfill import (
    candidate_accessions,
    scratch_index,
    security_ids_for_ciks,
    transfer_candidate_accessions,
    write_batch,
)
from tradepartner.store.delistings import (
    DELISTING_FORMS,
    REREGISTRATION_FORMS,
    build_delistings,
    reregistrations_by_cik,
    resolved_filings,
    transfer_listing_rows,
)
from tradepartner.store.master import (
    MasterBuild,
    build_master,
    securities_as_of,
    security_cik,
    stored_rename_changes,
    stored_snapshot_history,
)

_TRANSFER_FORMS = ("8-A12B", "8-A12G")


def _near(day: date, other: date, sessions: int) -> bool:
    low, high = sorted((day, other))
    for _ in range(sessions):
        if low >= high:
            break
        low = next_session(low)
    return low >= high


def successor_master(
    settings: Settings, now: datetime, ciks: Collection[str]
) -> tuple[MasterBuild, frozenset[str]]:
    """The master build of `ciks` alone, as maintain's batch builds it (#4035
    req 5): `build_master` unedited over a source limited to those CIKs (the
    benchmark tickers kept) after its fetch pass, its store reads on short
    read-only connections.
    A CIK with a succession (`<cik>@<date>`, #820) resolves its Form 25s only
    against `MasterBuild.successions`, which no stored table holds. Also
    returns the CIKs the fetch pass fenced (#3550): their build is incomplete."""
    wanted = frozenset(ciks)
    holds: list[float] = []
    connect = partial(open_read_only, settings, retry=True)
    source = EdgarFilingSource(settings, clock=lambda: now)
    try:
        source.use_index(
            cast(duckdb.DuckDBPyConnection, work_units.ReadProxy(connect, holds)),
            touched_ciks=wanted,
            touched_only=True,
        )
        source.index_from_store()  # per-CIK index reads, never the full walk (#4079)
        recorded = _Recorded(source)
        recorded.limited_ciks = wanted
        recorded.benchmark_tickers = frozenset(settings.benchmarks)
        # The fetch pass maintain's batch runs first; it records no failure
        # (`dry_run`), it raises one before anything is written.
        _prefetch(recorded, settings, dry_run=True)
        with connect() as conn:
            history = stored_snapshot_history(conn, now, wanted)
            earlier = tuple(e for e in history if e.cik in wanted)
            renames = stored_rename_changes(conn, now, wanted)
        master = build_master(
            recorded, settings, ingested_at=now, earlier_fetches=earlier, renames=renames
        )
        return master, frozenset(recorded.fenced) & wanted
    finally:
        source.close()


def _own_known(master: MasterBuild, ciks: Collection[str]) -> dict[str, datetime]:
    """Each of `ciks`' security ids in `master`, with its `known_at`."""
    wanted = set(ciks)
    return {
        row["security_id"]: row["known_at"]
        for row in master.securities
        if security_cik(row["security_id"]) in wanted
    }


def _with_successors(stored: MasterBuild, built: MasterBuild, ciks: Collection[str]) -> MasterBuild:
    """`stored` with `ciks`' securities and listings taken from `built`, and
    `built`'s successions: only ids the store already holds, so a row written
    from it never names a security the store lacks."""
    known = {row["security_id"] for row in stored.securities}
    wanted = set(ciks)

    def keep(row: Mapping[str, Any]) -> bool:
        return security_cik(row["security_id"]) not in wanted

    def own(row: Mapping[str, Any]) -> bool:
        return not keep(row) and row["security_id"] in known

    return replace(
        stored,
        securities=(
            *(r for r in stored.securities if keep(r)),
            *(r for r in built.securities if own(r)),
        ),
        listings=(
            *(r for r in stored.listings if keep(r)),
            *(r for r in built.listings if own(r)),
        ),
        successions=tuple(
            s for s in built.successions if s.security_id in known and s.predecessor_id in known
        ),
    )


def run_batch(
    settings: Settings,
    now: datetime,
    *,
    limit: int,
    after: str = "",
    since: date | None = None,
    accessions: Sequence[str] = (),
    transfers: bool = False,
    any_cik: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Select, read, derive and (unless `dry_run`) write one batch; return its
    summary (`selected`, `derived`, `transfer_listings`, `unmatched`, `added`,
    `next_after`). `transfers` selects instead the Form 25s that already have a
    `delistings` row and a nearby 8-A (`transfer_candidate_accessions`), for
    the paired-8-A transfer listings alone. Raises when a selected document
    read fails."""
    with open_read_only(settings) as conn:
        if accessions:
            selected = tuple(dict.fromkeys(accessions))
        elif transfers:
            selected = transfer_candidate_accessions(conn, settings, now, after=after, limit=limit)
        else:
            selected = candidate_accessions(
                conn, settings, now, after=after, since=since, limit=limit, live_only=not any_cik
            )
        if not selected:
            return {"selected": 0, "derived": 0, "added": 0, "next_after": after}
        index_rows = filing_index.first_known(conn, now, accessions=selected)
        if accessions and {r.accession for r in index_rows if r.form in DELISTING_FORMS} != set(
            selected
        ):
            raise ValueError("every explicit accession must name a visible Form 25/25-NSE")
        ciks = sorted({row.cik for row in index_rows})
        window = settings.master.transfer_window_sessions
        paired_8a = [
            row
            for form in _TRANSFER_FORMS
            for row in filing_index.first_known(conn, now, ciks=ciks, form=form)
            if any(
                row.cik == filing.cik
                and _near(row.accepted_at.date(), filing.accepted_at.date(), window + 1)
                for filing in index_rows
            )
        ]
        reregistrations = reregistrations_by_cik(
            row
            for form in REREGISTRATION_FORMS
            for row in filing_index.first_known(conn, now, ciks=ciks, form=form)
        )
        ids = security_ids_for_ciks(conn, ciks, now)
        master = MasterBuild(
            securities=tuple(securities_as_of(conn, now, ids).to_dicts()),
            listings=tuple(listings_as_of(conn, now, ids).to_dicts()),
            unmatched_snapshot=(),
            missing_benchmarks=(),
        )
    index = scratch_index([*index_rows, *paired_8a])
    source = EdgarFilingSource(settings, clock=lambda: now)
    source.use_index(index)
    # A successor id (`<cik>@<date>`, #820) means the CIK's Form 25s resolve
    # against successions only a master build derives: those CIKs' master is
    # built here, scoped to them (`successor_master`), never guessed.
    successor_ciks = sorted({security_cik(sid) for sid in ids if "@" in sid})
    try:
        read = source.delistings(accessions=set(selected))
        mismatched: dict[str, datetime] = {}
        fenced: frozenset[str] = frozenset()
        if successor_ciks:
            built, fenced = successor_master(settings, now, successor_ciks)
            stored_known = _own_known(master, successor_ciks)
            built_known = _own_known(built, successor_ciks)
            # An id on one side only: the build disagrees with the stored
            # successions from that id's `known_at` on.
            mismatched = {
                sid: (stored_known | built_known)[sid]
                for sid in stored_known.keys() ^ built_known.keys()
            }
            master = _with_successors(master, built, successor_ciks)
        # #820's `_resolve` reads only ids and successions known at the Form
        # 25's acceptance: one a disagreeing id could change is left out, as
        # is every Form 25 of a CIK the fetch pass fenced (incomplete build).
        left_out = [
            row
            for row in read
            if row.cik in fenced
            or any(
                security_cik(sid) == row.cik and known <= row.accepted_at
                for sid, known in mismatched.items()
            )
        ]
        filings = [row for row in read if row not in left_out]
        build = build_delistings(
            filings,
            master,
            ingested_at=now,
            reregistrations=reregistrations,
            transfer_window_sessions=window,
        )
        resolved = resolved_filings(filings, build)
        registrations = source.transfer_registrations(resolved) if resolved else []
        failed = sorted(source.failed_filings_this_run())
        skipped = {
            name: getattr(source, name)
            for name in (
                "pre_floor_delistings",
                "pre_xml_delistings",
                "unstamped_delistings",
                "unread_html_delistings",
                "quarantined",
            )
        }
    finally:
        source.close()
        index.close()
    if failed:
        # A read that failed (network, 5xx, parse) may succeed later: write nothing.
        raise RuntimeError(f"batch incomplete; resume with --after {after!r}; failed {failed}")
    # The adapter's own skips (pre-2015, pre-XML, unstamped, unread HTML) are
    # the nightly's too: reported, never retried here.
    unread = sorted(set(selected) - {row.accession for row in read})
    successor_rows = sorted(row.accession for row in read if row.cik in successor_ciks)
    new_listings = transfer_listing_rows(master, build, resolved, registrations, ingested_at=now)
    added = 0
    if not dry_run:
        with open_for_write(settings) as conn:

            def write(table: str, rows: Sequence[Mapping[str, Any]]) -> int:
                return _add_rows(conn, table, rows, ingested_at=now, current=False)

            added = write_batch(
                conn,
                write,
                listings=new_listings,
                delistings=build.delistings,
                started_at=now,
                last_accession=selected[-1],
                message={
                    "selected": len(selected),
                    "transfer_listings": len(new_listings),
                    "unmatched": len(build.unmatched),
                },
            )
    return {
        "selected": len(selected),
        "derived": len(build.delistings),
        "transfer_listings": len(new_listings),
        "unmatched": sorted(row.accession for row in build.unmatched),
        "unread": unread,
        "successor_ciks": successor_rows,
        # Ids on one side only of the scoped build and the store; a Form 25
        # accepted after one of its CIK's is left out (`left_out`), unwritten.
        "mismatched_ids": sorted(mismatched),
        "left_out": sorted(row.accession for row in left_out),
        "skipped": skipped,
        "added": added,
        "next_after": selected[-1] if not dry_run else after,
    }


def main(argv: Sequence[str] | None = None) -> None:
    """Parse the arguments and print one batch's summary as JSON."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--after", default="")
    parser.add_argument("--since", type=date.fromisoformat)
    parser.add_argument(
        "--accession", action="append", default=[], help="an explicit Form 25 accession"
    )
    parser.add_argument(
        "--transfers", action="store_true", help="Form 25s already derived, with a nearby 8-A"
    )
    parser.add_argument(
        "--any-cik", action="store_true", help="any CIK with a listing, not only live ones"
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if len(args.accession) > args.limit:
        parser.error("explicit accessions exceed --limit")
    summary = run_batch(
        Settings(),
        datetime.now(UTC),
        limit=args.limit,
        after=args.after,
        since=args.since,
        accessions=tuple(args.accession),
        transfers=args.transfers,
        any_cik=args.any_cik,
        dry_run=args.dry_run,
    )
    print(json.dumps(summary, default=str))


if __name__ == "__main__":
    main()
