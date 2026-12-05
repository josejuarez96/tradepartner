"""#3550: a filing-rule failure fences the failing filings' CIKs and the run commits the rest.

An outage rule still fails the run; `edgar.fence_failed_filings = false` keeps the refusal.
"""

# ruff: noqa: F811
from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any, ClassVar

import duckdb
import pytest
from test_ingest import (
    ACME,
    DUAL,
    FY18,
    NOW,
    SESSION,
    _at,
    _fact,
    _filings,
    _run,
    _sf,
    _store_under_tmp,  # noqa: F401  (autouse fixtures)
    read,  # noqa: F401
    settings,  # noqa: F401
)

from tradepartner.adapters.filings import FilingIndexEntry, SecFormFiling
from tradepartner.adapters.fixture_filings import FixtureFilingSource
from tradepartner.adapters.stamp_repair import ManifestRow
from tradepartner.config import Settings
from tradepartner.ingest import FAILED, OK

if TYPE_CHECKING:
    from collections.abc import Callable

    from tradepartner.adapters.filings import FactRecord

LATER = NOW + timedelta(days=2)
BAD_ACCESSION = f"{ACME}-19-000077"
#: `facts` is keyed by security id, `statement_facts` by cik; ACME has one security.
_OF_ACME = {"facts": f"security_id = '{ACME}'", "statement_facts": f"cik = '{ACME}'"}
FILING_REASON = "ValueError/10-Q: 5 accessions across days"


class _Failing(FixtureFilingSource):
    """A fixture source whose filing rule fires with `BAD_ACCESSION` pending."""

    outage: ClassVar[list[str]] = []
    filing: ClassVar[list[str]] = [FILING_REASON]
    failed_checks: ClassVar[int] = 0
    recorded_failures: ClassVar[int] = 0

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._pending_failures = {BAD_ACCESSION: ("ValueError", "10-Q", "msg")}
        self._quarantined_this_run: set[str] = set()

    def outage_reasons(self) -> list[str]:
        return list(self.outage)

    def filing_reasons(self) -> list[str]:
        return list(self.filing)

    def check_failures(self) -> None:
        reasons = [*self.outage_reasons(), *self.filing_reasons()]
        if reasons:
            raise RuntimeError("; ".join(reasons))

    def begin_sec_forms_chunk(self) -> None:
        """The final 13D chunk judges only its own fetches, so EDGAR's failures reset."""
        type(self).filing = []
        type(self).outage = []

    def record_failed_check(self) -> None:
        type(self).failed_checks += 1

    def record_failures(self) -> None:
        type(self).recorded_failures += 1


@pytest.fixture(autouse=True)
def _reset() -> None:
    _Failing.outage = []
    _Failing.filing = [FILING_REASON]
    _Failing.failed_checks = 0
    _Failing.recorded_failures = 0


def _second_day_facts() -> list[FactRecord]:
    """New facts for both CIKs, stamped after the first run."""
    stamp = _at(2019, 6, 1)
    return [
        _fact(ACME, "", 5_500_000, f"{ACME}-19-000050", stamp),
        _fact(DUAL, "us-gaap:CommonClassAMember", 9_500_000, f"{DUAL}-19-000050", stamp),
    ]


def _failing(extra_index: list[FilingIndexEntry] | None = None, **kwargs: Any) -> _Failing:
    base = _filings(
        extra_index=[
            FilingIndexEntry(ACME, "Acme Corp", "10-Q", BAD_ACCESSION, _at(2019, 5, 1)),
            *(extra_index or []),
        ],
        **kwargs,
    )
    return _Failing(
        index=base._index,
        snapshot=base._snapshot,
        facts=base._facts,
        headers=base._headers,
        cover_pages=base._cover_pages,
        delistings=base._delistings,
        statement_facts=[
            _sf("revenue", 1.0, f"{ACME}-19-000050", _at(2019, 6, 1), cik=ACME),
            _sf("revenue", 2.0, f"{DUAL}-19-000050", _at(2019, 6, 1), cik=DUAL, period=FY18),
        ],
    )


def _seed(settings: Settings) -> None:
    """A first, clean run: both CIKs stored."""
    assert _run(settings, source="edgar").ok


def _facts_by_cik(read: Callable[[str], list[tuple[Any, ...]]]) -> dict[str, int]:
    rows = read("SELECT split_part(security_id, ':', 1), count(*) FROM facts GROUP BY 1")
    return {cik: n for cik, n in rows}


def test_filing_rule_failure_fences_its_cik_and_commits_the_rest(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    _seed(settings)
    before = _facts_by_cik(read)
    stored = read(f"SELECT * FROM facts WHERE {_OF_ACME['facts']} ORDER BY ALL")
    source = _failing(extra_facts=_second_day_facts())
    result = _run(settings, filings=source, source="edgar", now=LATER)
    run = result.runs[0]
    assert run.status == OK
    assert "edgar_fenced: 1 ciks, 1 accessions" in run.message
    after = _facts_by_cik(read)
    assert after[DUAL] == before[DUAL] + 1  # the other CIK committed
    assert after[ACME] == before[ACME]  # the fenced CIK got nothing new
    assert read(f"SELECT * FROM facts WHERE {_OF_ACME['facts']} ORDER BY ALL") == stored
    assert _Failing.failed_checks == 0  # the OK path records failures after commit instead
    assert _Failing.recorded_failures == 1


def test_fenced_ciks_stored_rows_keep_their_stamps_and_nothing_is_look_ahead(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    _seed(settings)
    columns = "known_at, ingested_at"
    stored = {
        t: read(f"SELECT {columns}, * FROM {t} WHERE {_OF_ACME[t]} ORDER BY ALL")
        for t in ("facts", "statement_facts")
    }
    source = _failing(extra_facts=_second_day_facts())
    assert _run(settings, filings=source, source="edgar", now=LATER).runs[0].status == OK
    for table, rows in stored.items():
        assert (
            read(f"SELECT {columns}, * FROM {table} WHERE {_OF_ACME[table]} ORDER BY ALL") == rows
        )
    assert read("SELECT count(*) FROM statement_facts WHERE cik = '" + DUAL + "'")[0][0] >= 1
    for table in ("facts", "statement_facts"):
        assert read(f"SELECT count(*) FROM {table} WHERE known_at > ingested_at") == [(0,)]


def test_an_outage_reason_still_fails_the_run_with_one_failed_row(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    _Failing.outage = ["filename fetch incomplete: 9 of 10 CIKs"]
    result = _run(settings, filings=_failing(), source="edgar")
    assert result.runs[0].status == FAILED
    assert read("SELECT source, status FROM ingestion_runs") == [("edgar", FAILED)]
    assert _Failing.failed_checks == 1


def test_fence_off_keeps_todays_failed_result(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    off = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"fence_failed_filings": False})}
    )
    result = _run(off, filings=_failing(), source="edgar")
    assert result.runs[0].status == FAILED
    assert FILING_REASON in result.runs[0].message
    assert read("SELECT source, status FROM ingestion_runs") == [("edgar", FAILED)]
    assert _Failing.failed_checks == 1


def test_a_dry_run_with_a_fence_writes_no_run_row_and_names_the_fence(
    settings: Settings,
) -> None:
    _seed(settings)
    result = _run(settings, filings=_failing(), source="edgar", now=LATER, dry_run=True)
    assert result.runs[0].status == OK
    assert "edgar_fenced: 1 ciks, 1 accessions" in result.runs[0].message
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        assert conn.execute("SELECT count(*) FROM ingestion_runs").fetchone() == (1,)  # the seed
    assert _Failing.failed_checks == 0 and _Failing.recorded_failures == 0


def test_the_fence_clause_survives_the_message_cut(settings: Settings) -> None:
    short = settings.model_copy(
        update={"ingest": settings.ingest.model_copy(update={"max_message_chars": 200})}
    )
    _seed(short)
    result = _run(short, filings=_failing(), source="edgar", now=LATER)
    assert "edgar_fenced: 1 ciks" in result.runs[0].message


def test_fenced_ciks_13d_subjects_write_nothing(settings: Settings) -> None:
    def filing(accession: str, subject: str) -> SecFormFiling:
        return SecFormFiling(
            accession,
            "SC 13D",
            NOW - timedelta(hours=1),
            SESSION,
            (subject,),
            ("0000222222",),
        )

    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    assert _run(settings, source="all").ok  # prices: 13D subjects are priced CIKs (#3966)
    source = _failing()
    source._sec_forms_13d = [
        filing("0000950123-19-000001", ACME),
        filing("0000950123-19-000002", DUAL),
    ]
    result = _run(enabled, filings=source, source="edgar")
    assert [(run.source, run.status) for run in result.runs] == [("edgar", OK), ("sec_forms", OK)]
    assert "sec_forms_added: 1" in result.runs[1].message  # DUAL's only, in the final chunk
    with duckdb.connect(enabled.store.path, read_only=True) as conn:
        subjects = conn.execute("SELECT DISTINCT subject_cik FROM sec_filing_events").fetchall()
    assert subjects == [(DUAL,)]


def test_no_fence_clause_when_no_filing_rule_fires(settings: Settings) -> None:
    _Failing.filing = []
    result = _run(settings, filings=_failing(), source="edgar")
    assert result.runs[0].status == OK
    assert "edgar_fenced" not in result.runs[0].message


def test_a_quarantined_earlier_failure_is_not_fenced_again(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """Only this run's pending failures fence; a quarantined one keeps its CIK as before."""
    _seed(settings)
    source = _failing(extra_facts=_second_day_facts())
    source._pending_failures = {}
    source._quarantined_this_run = {BAD_ACCESSION}
    before = _facts_by_cik(read)
    run = _run(settings, filings=source, source="edgar", now=LATER).runs[0]
    assert run.status == OK
    assert "edgar_fenced: 0 ciks" in run.message
    assert _facts_by_cik(read)[ACME] == before[ACME] + 1


def test_a_combined_filing_fences_every_cik_it_is_listed_under(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """Greptile P1: one accession listed under two issuer CIKs fences both."""
    _seed(settings)
    before = _facts_by_cik(read)
    source = _failing(
        extra_facts=_second_day_facts(),
        extra_index=[FilingIndexEntry(DUAL, "Dual Corp", "10-Q", BAD_ACCESSION, _at(2019, 5, 1))],
    )
    run = _run(settings, filings=source, source="edgar", now=LATER).runs[0]
    assert run.status == OK
    assert "edgar_fenced: 2 ciks, 1 accessions" in run.message
    assert _facts_by_cik(read) == before  # neither issuer got the new fact


def test_a_restamp_run_is_refused_while_a_cik_is_fenced(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """Greptile P1: a repair never runs beside a fence (it would move or skip a fenced
    CIK's stamps, #1382): the run fails, rolled back, and every stamp stays."""
    _seed(settings)
    query = f"SELECT known_at, ingested_at, * FROM facts WHERE {_OF_ACME['facts']} ORDER BY ALL"
    stored = read(query)
    change = ManifestRow(
        ACME,
        f"{ACME}-19-000001",
        _at(2019, 3, 1),
        _at(2019, 3, 1) + timedelta(hours=1),
        "sgml",
        "test",
    )
    source = _failing()
    run = _run(settings, filings=source, source="edgar", now=LATER, restamp=[change]).runs[0]
    assert run.status == FAILED and "restamp refused: 1 CIKs are fenced" in run.message
    assert read(query) == stored
