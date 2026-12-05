"""The SEC forms current step and its bounded catch-up (#4096, #4074).

The nightly reads only the 13D and Form 4 filings of a recent window, never the
history; the catch-up writes one committed chunk per filing day, yields the store
to the nightly's quiet interval, and never reaches the history either. Every row's
`known_at` is the filing's acceptance stamp (no look-ahead)."""

from __future__ import annotations

import fcntl
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import duckdb
import httpx
import pytest
from test_ingest import (
    ACME,
    NOW,
    SESSION,
    _filings,
    _run,
    _store_under_tmp,  # noqa: F401  (autouse fixture)
)

from tradepartner import ingest as ingest_module
from tradepartner.adapters.edgar import FilingParties, UnstampedFiling
from tradepartner.adapters.edgar_source import EdgarFilingSource, SubmissionRecord
from tradepartner.adapters.filings import SecFormFiling
from tradepartner.adapters.fixture_filings import FixtureFilingSource
from tradepartner.config import Settings
from tradepartner.ingest import OK, PAUSED, SKIPPED, FilingWindow, ingest_sec_forms_current

if TYPE_CHECKING:
    from collections.abc import Iterable

FILER = "0000222222"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        store={"path": str(tmp_path / "store.duckdb"), "lock_retry_seconds": 1},
    )


def _enabled(settings: Settings, **events: Any) -> Settings:
    return settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True, **events})}
    )


def _13d(accession: str, filed: date, accepted: datetime) -> SecFormFiling:
    return SecFormFiling(accession, "SCHEDULE 13D", accepted, filed, (ACME,), (FILER,))


def _events(settings: Settings) -> list[tuple[Any, ...]]:
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        conn.execute("SET TimeZone='UTC'")
        return conn.execute(
            "SELECT accession, form, filed_date, accepted_at, known_at FROM sec_filing_events "
            "ORDER BY accession"
        ).fetchall()


def _runs(settings: Settings, source: str) -> list[tuple[Any, ...]]:
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        return conn.execute(
            "SELECT status, chunk_cursor FROM ingestion_runs WHERE source = ? "
            "ORDER BY chunk_cursor",
            [source],
        ).fetchall()


# --- the nightly reads only the current window ----------------------------------------


def test_nightly_writes_only_the_window_13d_with_acceptance_known_at(settings: Settings) -> None:
    enabled = _enabled(settings)
    recent_at = NOW - timedelta(hours=2)
    recent = _13d("0000950123-19-000010", SESSION, recent_at)
    old = _13d("0000950123-19-000001", date(2019, 1, 3), datetime(2019, 1, 3, 21, tzinfo=UTC))
    source = _filings()
    source._sec_forms_13d = [old, recent]
    result = _run(enabled, filings=source, source="all")
    assert result.ok, result.runs
    assert [run.source for run in result.runs][-1] == "sec_forms"
    assert "window=2019-06-21.." in result.runs[-1].message
    # The history stays out: only the window's filing is stored, known at its acceptance.
    assert _events(enabled) == [
        (recent.accession, "SCHEDULE 13D", SESSION, recent_at, recent_at),
    ]


def test_nightly_heartbeat_names_the_sec_forms_stage(settings: Settings) -> None:
    enabled = _enabled(settings)
    source = _filings()
    source._sec_forms_13d = [_13d("0000950123-19-000010", SESSION, NOW - timedelta(hours=2))]
    assert _run(enabled, filings=source, source="all").ok
    beat = Path(enabled.store.path).parent / "progress" / "sec_forms.json"
    text = beat.read_text()
    assert '"status": "complete"' in text and "write window 2019-06-21.." in text


# --- the Form 4 step inside a window --------------------------------------------------


def _form4(accession: str, filed: date, accepted: datetime) -> SecFormFiling:
    return SecFormFiling(accession, "4", accepted, filed, (ACME,), (FILER,), ())


def _form4_source(filings: Iterable[SecFormFiling], asked: list[str]) -> FixtureFilingSource:
    """The fixture filings plus the EDGAR seams the Form 4 step uses: one index row
    per filing, stamped from its acceptance, each XML read recorded in `asked`."""
    by_accession = {f.accession: f for f in filings}
    rows = [
        ((f.filed_date.year, (f.filed_date.month - 1) // 3 + 1), UnstampedFiling(
            ACME, "Acme Corp", "4", f.accession, f.filed_date
        ))
        for f in by_accession.values()
    ]  # fmt: skip

    def record(accession: str) -> SubmissionRecord:
        f = by_accession[accession]
        return SubmissionRecord(
            accession, "4", "form4.xml", False, f.accepted_at, filing_date=f.filed_date
        )

    def xml(_cik: str, accession: str, _filed: date) -> SecFormFiling:
        asked.append(accession)
        return by_accession[accession]

    source = _filings()
    hooks: dict[str, Any] = {
        "_client": httpx.Client(),
        "requests": 0,
        "_rows": lambda *_: iter(rows),
        "_load_stamps": lambda *_: {},
        "_fetch_submissions": lambda _cik, wanted: SimpleNamespace(
            records={a: record(a) for a in wanted if a in by_accession}
        ),
        "_sec_stamped": lambda _cik, accession, _filed: record(accession),
        "sec_form4_accession": xml,
    }
    for name, value in hooks.items():
        setattr(source, name, value)
    return source


def _unpublished(quarters: Iterable[Any], **_kwargs: Any) -> Any:
    """No quarter's insider zip is out: the open quarter routes every filing to XML."""
    wanted = set(quarters)
    return {q: None for q in wanted}, {}, Counter(), frozenset()


def test_nightly_form4_reads_only_window_filings_and_writes_no_quarter_row(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.adapters import edgar_source

    monkeypatch.setattr(edgar_source, "EdgarFilingSource", FixtureFilingSource)
    monkeypatch.setattr(ingest_module, "load_bulk_quarters", _unpublished)
    enabled = _enabled(settings)
    inside_at = datetime(2019, 6, 27, 21, 5, tzinfo=UTC)
    inside = _form4(f"{ACME}-19-000050", date(2019, 6, 27), inside_at)
    older = _form4(f"{ACME}-19-000020", date(2019, 5, 1), datetime(2019, 5, 1, 21, tzinfo=UTC))
    asked: list[str] = []
    result = _run(enabled, filings=_form4_source((inside, older), asked), source="all")
    assert result.ok, result.runs
    assert asked == [inside.accession]  # the older filing is never read
    message = result.runs[-1].message
    assert "Form 4 bulk: window 2019-06-21.. (2019q2 selected=1 rows_added=1 remaining=0)" in (
        message
    )
    assert _events(enabled) == [(inside.accession, "4", inside.filed_date, inside_at, inside_at)]
    # A window is never a quarter's completion record.
    assert _runs(enabled, "sec_insider_bulk") == []
    # The next night skips the stored filing: no request, no new row.
    asked.clear()
    again = _run(
        enabled,
        filings=_form4_source((inside, older), asked),
        source="all",
        now=NOW + timedelta(days=3),
    )
    assert again.ok and asked == []
    assert len(_events(enabled)) == 1


def test_window_form4_accepted_after_the_run_is_not_written(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No look-ahead: a filing in the window whose acceptance is after the run's clock."""
    from tradepartner.adapters import edgar_source

    monkeypatch.setattr(edgar_source, "EdgarFilingSource", FixtureFilingSource)
    monkeypatch.setattr(ingest_module, "load_bulk_quarters", _unpublished)
    enabled = _enabled(settings)
    future = _form4(f"{ACME}-19-000060", SESSION, NOW + timedelta(hours=3))
    result = _run(enabled, filings=_form4_source((future,), []), source="all")
    assert result.ok, result.runs
    assert _events(enabled) == []


# --- the adapter's 13D scan inside a window -------------------------------------------


def test_13d_scan_window_reads_nothing_outside_it(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    enabled = _enabled(
        settings.model_copy(
            update={"edgar": settings.edgar.model_copy(update={"cache_dir": str(tmp_path / "c")})}
        )
    )
    now = datetime(2026, 12, 5, 15, tzinfo=UTC)
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: now)
    old = UnstampedFiling(ACME, "Acme", "SC 13D", "0000950123-16-000001", date(2016, 2, 1))
    recent = UnstampedFiling(
        ACME, "Acme", "SCHEDULE 13D", "0000950123-26-000009", date(2026, 12, 3)
    )
    quarters: list[Any] = []

    def rows(wanted: Any, _open: Any) -> Any:
        quarters.extend(wanted)
        return iter((((2016, 1), old), ((2026, 4), recent)))

    touched: list[str] = []
    accepted = datetime(2026, 12, 3, 21, 1, tzinfo=UTC)

    def stamped(_cik: str, accession: str, _filed: date) -> SubmissionRecord:
        touched.append(accession)
        return SubmissionRecord(accession, "SCHEDULE 13D", "primary_doc.xml", False, accepted)

    monkeypatch.setattr(source, "_rows", rows)
    monkeypatch.setattr(source, "_sec_stamped", stamped)
    monkeypatch.setattr(source, "_sec_cached_parties", lambda *_: FilingParties((ACME,), (FILER,)))
    ticks: list[tuple[int, int]] = []
    source.sec_forms_tick = lambda done, total: ticks.append((done, total))
    found = source.sec_forms_13d(frozenset({ACME}), (date(2026, 11, 28), None))
    assert [(f.accession, f.accepted_at, f.filed_date) for f in found] == [
        (recent.accession, accepted, recent.filed_on)
    ]
    assert touched == [recent.accession]
    assert quarters == [(2026, 4)]  # only the window's index quarter is read
    assert ticks == [(0, 1)]


# --- the bounded catch-up ---------------------------------------------------------------

#: A Saturday, outside the weekday quiet interval (16:00-21:00 New York).
_SATURDAY = datetime(2019, 6, 29, 15, 0, tzinfo=UTC)


def _catchup_source() -> tuple[FixtureFilingSource, list[SecFormFiling]]:
    days = (date(2019, 6, 25), date(2019, 6, 26), date(2019, 6, 27))
    filings = [
        _13d(f"0000950123-19-0000{i}0", day, datetime(day.year, day.month, day.day, 21, tzinfo=UTC))
        for i, day in enumerate(days, start=1)
    ]
    source = _filings()
    source._sec_forms_13d = filings
    return source, filings


def test_catchup_writes_one_committed_chunk_per_day(settings: Settings) -> None:
    enabled = _enabled(settings)
    assert _run(settings, source="all").ok  # master and prices: 13D subjects are priced
    source, filings = _catchup_source()
    result = ingest_sec_forms_current(
        enabled,
        source,
        since=date(2019, 6, 25),
        until=date(2019, 6, 27),
        clock=lambda: _SATURDAY,
        waiters=lambda _s: (),
    )
    assert result.ok, result.runs
    assert [(r.status, r.chunk_cursor) for r in result.runs] == [
        (OK, "window=2019-06-25"),
        (OK, "window=2019-06-26"),
        (OK, "window=2019-06-27"),
    ]
    assert all("sec_forms_added: 1" in r.message for r in result.runs)
    assert _events(enabled) == [
        (f.accession, f.form, f.filed_date, f.accepted_at, f.accepted_at) for f in filings
    ]
    # A rerun resumes: nothing new, nothing changed.
    again = ingest_sec_forms_current(
        enabled,
        source,
        since=date(2019, 6, 25),
        until=date(2019, 6, 27),
        clock=lambda: _SATURDAY,
        waiters=lambda _s: (),
    )
    assert again.ok and all("sec_forms_added: 0" in r.message for r in again.runs)
    assert len(_events(enabled)) == 3


@pytest.mark.parametrize(
    ("clock", "waiting", "reason"),
    [
        # A Friday 17:00 New York: inside the nightly's quiet interval.
        (datetime(2019, 6, 28, 21, 0, tzinfo=UTC), (), "quiet"),
        # 15:45 New York: the interval opens within the 30-minute horizon.
        (datetime(2019, 6, 28, 19, 45, tzinfo=UTC), (), "quiet"),
        # A live waiter on the store.
        (_SATURDAY, (4242,), "waiter"),
    ],
)
def test_catchup_yields_the_store(
    settings: Settings, clock: datetime, waiting: tuple[int, ...], reason: str
) -> None:
    enabled = _enabled(settings)
    source, _ = _catchup_source()
    result = ingest_sec_forms_current(
        enabled, source, since=date(2019, 6, 25), clock=lambda: clock, waiters=lambda _s: waiting
    )
    assert not result.ok and result.exit_code == 1
    assert [(r.status, r.chunk_cursor) for r in result.runs] == [(PAUSED, "window=2019-06-25")]
    assert f"({reason}); rerun to resume" in result.runs[0].message
    assert not Path(enabled.store.path).exists()  # nothing opened, nothing written


def test_catchup_stops_when_another_current_run_holds_the_lock(settings: Settings) -> None:
    enabled = _enabled(settings)
    source, _ = _catchup_source()
    lock = Path(f"{enabled.store.path}.sec_forms_current.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = ingest_sec_forms_current(
            enabled,
            source,
            since=date(2019, 6, 25),
            clock=lambda: _SATURDAY,
            waiters=lambda _s: (),
        )
    assert [(r.status, r.chunk_cursor) for r in result.runs] == [(SKIPPED, "window=2019-06-25")]


@pytest.mark.parametrize(
    ("since", "events", "match"),
    [
        (date(2015, 12, 31), {"sec_forms_catchup_max_days": 366}, "sec_forms_backfill_start"),
        (date(2019, 3, 1), {}, "sec_forms_catchup_max_days"),
        (date(2019, 6, 30), {}, "is after 2019-06-29"),
    ],
)
def test_catchup_never_reaches_the_history_or_the_future(
    settings: Settings, since: date, events: dict[str, Any], match: str
) -> None:
    enabled = _enabled(settings, **events)
    with pytest.raises(ValueError, match=match):
        ingest_sec_forms_current(
            enabled, _filings(), since=since, clock=lambda: _SATURDAY, waiters=lambda _s: ()
        )


def test_catchup_needs_the_collection_switch(settings: Settings) -> None:
    with pytest.raises(ValueError, match="sec_forms_enabled"):
        ingest_sec_forms_current(settings, _filings(), since=SESSION, clock=lambda: _SATURDAY)


def test_current_window_is_new_york_days_back(settings: Settings) -> None:
    # 2019-06-29 02:00 UTC is still 2019-06-28 in New York.
    assert ingest_module.current_window(settings, NOW) == FilingWindow(date(2019, 6, 21))
    narrow = _enabled(settings, sec_forms_current_days=1)
    assert ingest_module.current_window(narrow, NOW).label() == "2019-06-27.."
