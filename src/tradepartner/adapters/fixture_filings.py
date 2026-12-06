"""In-memory `FilingSource` for tests (spec req 6: fixture adapter).

Built from record lists instead of recorded payloads, so a test states the
exact filings a scenario needs. `known_by(t)` returns a copy holding only
the records knowable at `t` (`accepted_at <= t` or `fetched_at <= t`): a
store built from `known_by(t)` must agree with a store built from the full
source at every as-of read at `t`, which is how the master's write path is
tested for look-ahead.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime

from tradepartner.adapters.filings import (
    CompanySnapshotEntry,
    CoverPage,
    DelistingFiling,
    FactRecord,
    FilenameListing,
    FilingEvent,
    FilingHeader,
    FilingIndexEntry,
    FilingSource,
    IncrementalIndexResult,
    IncrementalIndexState,
    SecFormFiling,
    StatementFactRecord,
)
from tradepartner.store.filing_index import FilingRow
from tradepartner.timeutil import ensure_tz_aware_utc

#: Sort key floor for a `StatementFactRecord.accepted_at` of `None` (an
#: accession with no stamp record yet), so it sorts deterministically
#: before every stamped record instead of raising on a `None`/`datetime`
#: comparison.
_UNSTAMPED_SORT_FLOOR = datetime.min.replace(tzinfo=UTC)


class FixtureFilingSource(FilingSource):
    """A `FilingSource` over records held in memory."""

    def __init__(
        self,
        *,
        index: Iterable[FilingIndexEntry] = (),
        snapshot: Iterable[CompanySnapshotEntry] = (),
        facts: Iterable[FactRecord] = (),
        headers: Iterable[FilingHeader] = (),
        cover_pages: Iterable[CoverPage] = (),
        delistings: Iterable[DelistingFiling] = (),
        statement_facts: Iterable[StatementFactRecord] = (),
        filing_events: Iterable[FilingEvent] = (),
        sec_forms_13d: Iterable[SecFormFiling] = (),
        filename_listings: Iterable[FilenameListing] = (),
        incremental_rows: Iterable[FilingRow] = (),
    ) -> None:
        self._index = sorted(index, key=lambda e: (e.accepted_at, e.accession, e.cik))
        self._incremental_rows = tuple(incremental_rows)
        self._snapshot = sorted(snapshot, key=lambda e: (e.fetched_at, e.cik, e.ticker))
        self._facts = sorted(facts, key=lambda e: (e.accepted_at, e.accession, e.fact_name))
        self._headers = sorted(headers, key=lambda e: (e.accepted_at, e.accession))
        self._cover_pages = sorted(cover_pages, key=lambda e: (e.accepted_at, e.accession))
        self._delistings = sorted(delistings, key=lambda e: (e.accepted_at, e.accession))
        self._filing_events = sorted(
            filing_events, key=lambda e: (e.accepted_at, e.accession, e.cik)
        )
        self._sec_forms_13d = sorted(sec_forms_13d, key=lambda e: (e.accepted_at, e.accession))
        self._filename_listings = sorted(
            filename_listings, key=lambda e: (e.accepted_at, e.accession, e.ticker)
        )
        # Not filtered by `known_by`/`known_ats` below: those two methods
        # exist for the master's write-path look-ahead tests (module
        # docstring), which never touch statement facts — their own
        # look-ahead harness is `statement_facts_as_of` (T76b), driven
        # straight off the store, not this adapter.
        self._statement_facts = sorted(
            statement_facts,
            key=lambda e: (
                e.accepted_at or _UNSTAMPED_SORT_FLOOR,
                e.accession,
                e.fact_name,
                e.period_end,
            ),
        )

    def known_by(self, t: datetime) -> FixtureFilingSource:
        """A copy with only the records knowable at `t`.

        Raises if this source carries any `statement_facts` rather than
        silently dropping them: this method exists for the master's
        write-path look-ahead tests (class docstring), and statement
        facts have their own, not-yet-defined as-of filter (T76b's
        `statement_facts_as_of`, including the hold rule on an unstamped
        `accepted_at=None` record) rather than a plain `accepted_at <= t`
        -- so a caller that combines the two here would otherwise get a
        copy that silently answers `statement_facts(cik)` with `[]`
        regardless of `t`, letting a look-ahead test pass vacuously
        instead of exercising anything (code-review of PR #729).
        """
        if self._statement_facts:
            raise NotImplementedError(
                "FixtureFilingSource.known_by does not support statement_facts yet "
                "(T76b defines statement_facts_as_of's own look-ahead filter, "
                "including the hold rule on an unstamped accepted_at=None record); "
                "build a source with no statement_facts for known_by, or filter "
                "them separately until T76b adds support here"
            )
        t = ensure_tz_aware_utc(t, field_name="t")
        return FixtureFilingSource(
            index=[e for e in self._index if e.accepted_at <= t],
            snapshot=[e for e in self._snapshot if e.fetched_at <= t],
            facts=[e for e in self._facts if e.accepted_at <= t],
            headers=[e for e in self._headers if e.accepted_at <= t],
            cover_pages=[e for e in self._cover_pages if e.accepted_at <= t],
            delistings=[e for e in self._delistings if e.accepted_at <= t],
            filing_events=[e for e in self._filing_events if e.accepted_at <= t],
            sec_forms_13d=[e for e in self._sec_forms_13d if e.accepted_at <= t],
            filename_listings=[e for e in self._filename_listings if e.accepted_at <= t],
            incremental_rows=[e for e in self._incremental_rows if e.known_at <= t],
        )

    def known_ats(self) -> list[datetime]:
        """Every distinct record timestamp, sorted (probe points for tests)."""
        stamps = {e.accepted_at for e in self._index}
        stamps |= {e.fetched_at for e in self._snapshot}
        stamps |= {e.accepted_at for e in self._facts}
        stamps |= {e.accepted_at for e in self._headers}
        stamps |= {e.accepted_at for e in self._cover_pages}
        stamps |= {e.accepted_at for e in self._delistings}
        stamps |= {e.accepted_at for e in self._filing_events}
        stamps |= {e.accepted_at for e in self._sec_forms_13d}
        stamps |= {e.accepted_at for e in self._filename_listings}
        return sorted(stamps)

    def filing_index(self, since: datetime | None = None) -> list[FilingIndexEntry]:
        return [e for e in self._index if since is None or e.accepted_at >= since]

    def incremental_index(self, state: IncrementalIndexState) -> IncrementalIndexResult:
        """Propose only fixture rows visible by this run, without changing state."""
        now = ensure_tz_aware_utc(state.now, field_name="state.now")
        stored = {(r.cik, r.accession, r.known_at) for r in state.stored}
        rows = tuple(
            r
            for r in self._incremental_rows
            if r.known_at <= now and (r.cik, r.accession, r.known_at) not in stored
        )
        return IncrementalIndexResult(
            rows,
            state.pending,
            state.filers,
            (),
            {"index_added": len(rows)},
            frozenset(),
            tuple(True for _ in rows),
        )

    def companies_snapshot(self) -> list[CompanySnapshotEntry]:
        return list(self._snapshot)

    def facts(self, cik: str, names: Sequence[str]) -> list[FactRecord]:
        return [e for e in self._facts if e.cik == cik and e.fact_name in names]

    def filing_headers(self, cik: str, forms: Sequence[str]) -> list[FilingHeader]:
        return [e for e in self._headers if e.cik == cik and e.form in forms]

    def cover_pages(self, cik: str) -> list[CoverPage]:
        return [e for e in self._cover_pages if e.cik == cik]

    def delistings(self, since: datetime | None = None) -> list[DelistingFiling]:
        return [e for e in self._delistings if since is None or e.accepted_at >= since]

    def statement_facts(self, cik: str) -> list[StatementFactRecord]:
        return [e for e in self._statement_facts if e.cik == cik]

    def filing_events(self, cik: str) -> list[FilingEvent]:
        return [e for e in self._filing_events if e.cik == cik]

    def sec_forms_13d(
        self,
        subjects: frozenset[str] | None = None,
        window: tuple[date, date | None] | None = None,
    ) -> list[SecFormFiling]:
        return [
            filing
            for filing in self._sec_forms_13d
            if (subjects is None or any(cik in subjects for cik in filing.subject_ciks))
            and (
                window is None
                or (
                    filing.filed_date >= window[0]
                    and (window[1] is None or filing.filed_date <= window[1])
                )
            )
        ]

    def filename_listings(self, cik: str) -> list[FilenameListing]:
        return [e for e in self._filename_listings if e.cik == cik]
