"""`EdgarFilingSource` index and snapshot (T11b) over the recorded EDGAR fixtures.

Tests scan the index from 2024 with a fixed clock of 2026-09-25T00:00Z, so
quarters 2024 Q1 to 2026 Q3. The router serves the recorded 2024 Q1 index,
a header-only `form.idx` for every quarter in between, and for 2026 Q3 a
**synthetic** index: the recorded KLX 25-NSE (accepted 2026-09-24, filed by
the exchange under its own accession prefix), the same accession listed under
the exchange's CIK 1354457, and an Apple 8-K whose accession is in no
recorded submissions payload.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import itertools
import json
import shutil
import threading
import time
import zipfile
from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import duckdb
import httpx
import pytest
from edgar_transport import (
    FIXTURES,
    SUBMISSIONS,
    USER_AGENT,
    EdgarRouter,
    edgar_settings,
    index_header,
    index_line,
    load,
)

from tradepartner.adapters import edgar_raw
from tradepartner.adapters import edgar_source as edgar_source_module
from tradepartner.adapters.daily_index import DailyIndexFile
from tradepartner.adapters.edgar import FsnFiling, UnstampedFiling, acceptance_times
from tradepartner.adapters.edgar_raw import EdgarCredentialsError
from tradepartner.adapters.edgar_source import (
    COVER_VERSION,
    FSN_VERSION,
    STAMPS_LAYOUT,
    EdgarFilingSource,
    FilingFailuresError,
    SubmissionRecord,
    reduce_submissions,
)
from tradepartner.adapters.filings import (
    CoverListing,
    CoverPage,
    DelistingFiling,
    FilingIndexEntry,
    IncrementalIndexState,
    SecFormFiling,
)
from tradepartner.adapters.fixture_filings import FixtureFilingSource
from tradepartner.config import Settings
from tradepartner.ingest import write_sec_form_accession
from tradepartner.store import filing_index as stored_index
from tradepartner.store import schema
from tradepartner.store.filing_index import FilingRow
from tradepartner.store.master import build_master


def _incremental_file(day: date) -> DailyIndexFile:
    name = f"form.{day:%Y%m%d}.idx"
    quarter = (day.month - 1) // 3 + 1
    return DailyIndexFile(f"daily-index/{day.year}/QTR{quarter}/{name}", name, "1", "1")


def _incremental_row(cik: str, accession: str, form: str, filed: date) -> UnstampedFiling:
    return UnstampedFiling(cik, "Company", form, accession, filed)


def _incremental_state(
    *,
    stored: tuple[FilingRow, ...] = (),
    pending: tuple[object, ...] = (),
    filers: dict[str, tuple[tuple[int, int], tuple[int, int]]] | None = None,
    files: tuple[DailyIndexFile, ...] = (),
    issuer_ciks: frozenset[str] = frozenset(),
    cursors: dict[str, tuple[str, str]] | None = None,
    quarterly: dict[tuple[int, int], tuple[str, date]] | None = None,
    settled_dates: dict[tuple[int, int], date] | None = None,
) -> IncrementalIndexState:
    return IncrementalIndexState(
        now=datetime(2026, 4, 3, tzinfo=UTC),
        stored=stored,
        issuer_ciks=issuer_ciks,
        pending=pending,
        filers=filers or {},
        daily_files=files,
        file_cursors=cursors or {},
        quarterly=quarterly or {},
        settled_listed_on=settled_dates or {},
    )


def test_incremental_pairing_uses_stored_and_new_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    accession = "0001354457-26-000001"
    subject = _incremental_row(APPLE, accession, "25-NSE", date(2026, 4, 1))
    exchange_cik = "0001354457"
    exchange = _incremental_row(exchange_cik, accession, "25-NSE", date(2026, 4, 1))
    file = _incremental_file(date(2026, 4, 1))
    monkeypatch.setattr(source, "_incremental_daily_rows", lambda _file: (subject, exchange))
    monkeypatch.setattr(
        source,
        "_incremental_stamps",
        lambda _rows: {
            (r.cik, accession): datetime(2026, 4, 1, tzinfo=UTC) for r in (subject, exchange)
        },
    )
    result = source.incremental_index(_incremental_state(files=(file,)))
    assert [(r.cik, r.accession) for r in result.rows] == [(APPLE, accession)]


def test_incremental_writes_first_listing_position(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The parser numbers data rows; a duplicate keeps its first position (#2813)."""
    from tradepartner.adapters.edgar import parse_filing_index

    text = (
        index_header()
        + index_line("10-K", "Other", int(APPLE) + 1, "2026-04-01", "0000000001-26-000009")
        + index_line("10-K", "Company", int(APPLE), "2026-04-01", "0000320193-26-000001")
        + index_line("10-K", "Company", int(APPLE), "2026-04-01", "0000320193-26-000001")
    )
    parsed = parse_filing_index(text, {}).unstamped
    assert [r.list_position for r in parsed] == [0, 1, 2]
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    file = _incremental_file(date(2026, 4, 1))
    monkeypatch.setattr(source, "_incremental_daily_rows", lambda _file: parsed)
    monkeypatch.setattr(
        source,
        "_incremental_stamps",
        lambda rows: {
            (name, acc): datetime(2026, 4, 1, tzinfo=UTC)
            for name, by_accession in rows.items()
            for acc in by_accession
        },
    )
    result = source.incremental_index(
        _incremental_state(files=(file,), issuer_ciks=frozenset({APPLE}))
    )
    assert {r.cik: r.list_position for r in result.listings}[APPLE] == 1
    assert sum(r.cik == APPLE for r in result.listings) == 1


def test_incremental_repost_and_cross_quarter_revision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    accession = "0000320193-26-000001"
    accepted = datetime(2026, 4, 1, tzinfo=UTC)
    stored = FilingRow(
        APPLE,
        accession,
        "10-K",
        "Company",
        date(2026, 4, 1),
        accepted,
        date(2026, 4, 2),
        accepted,
        accepted,
    )
    old_file, new_file = (_incremental_file(date(2026, 4, day)) for day in (1, 3))
    monkeypatch.setattr(
        source,
        "_incremental_daily_rows",
        lambda file: (
            _incremental_row(
                APPLE,
                accession,
                "10-K",
                date(2026, 3, 31) if file == new_file else date(2026, 4, 1),
            ),
        ),
    )
    monkeypatch.setattr(source, "_incremental_stamps", lambda _rows: {(APPLE, accession): accepted})
    old = source.incremental_index(
        _incremental_state(stored=(stored,), files=(old_file,), issuer_ciks=frozenset({APPLE}))
    )
    assert not old.rows
    assert old.counts["index_stale_listing"] == 1
    corrected_stored = replace(
        stored, filed_on=date(2026, 3, 31), known_at=datetime(2026, 4, 2, tzinfo=UTC)
    )
    repost = source.incremental_index(
        _incremental_state(
            stored=(corrected_stored,), files=(old_file,), issuer_ciks=frozenset({APPLE})
        )
    )
    assert not repost.rows  # the old 04-01 date cannot undo the stored 03-31 correction
    assert repost.counts["index_stale_listing"] == 1
    changed = source.incremental_index(
        _incremental_state(stored=(stored,), files=(new_file,), issuer_ciks=frozenset({APPLE}))
    )
    assert len(changed.rows) == 1
    assert changed.rows[0].filed_on == date(2026, 3, 31)
    assert changed.rows[0].known_at == changed.rows[0].ingested_at
    assert changed.listings[0].is_daily


def test_incremental_new_issuer_walk_one_pass_for_two(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    walk_calls = 0
    walk_method = source._incremental_walk

    def count_walk(*args: Any, **kwargs: Any) -> Any:
        nonlocal walk_calls
        walk_calls += 1
        return walk_method(*args, **kwargs)

    monkeypatch.setattr(source, "_incremental_walk", count_walk)
    ciks = (APPLE, "0000789019")
    older = _incremental_file(date(2026, 3, 30))
    newer = _incremental_file(date(2026, 4, 2))
    old_rows = tuple(
        _incremental_row(cik, f"{int(cik):010d}-26-000001", "3", date(2026, 3, 30)) for cik in ciks
    )
    new_rows = tuple(
        _incremental_row(cik, f"{int(cik):010d}-26-000002", "10-K", date(2026, 4, 2))
        for cik in ciks
    )

    def read(file: DailyIndexFile) -> tuple[UnstampedFiling, ...]:
        return old_rows if file == older else new_rows

    monkeypatch.setattr(source, "_incremental_daily_rows", read)
    monkeypatch.setattr(
        source,
        "_incremental_stamps",
        lambda rows: {
            (cik, accession): datetime(2026, 3, 30, tzinfo=UTC)
            for cik, by_accession in rows.items()
            for accession in by_accession
        },
    )
    state = _incremental_state(
        files=(older, newer),
        cursors={older.path: ("1", "1")},
        filers={cik: ((2026, 1), (2026, 2)) for cik in ciks},
    )
    result = source.incremental_index(state)
    assert {r.accession for r in result.rows} == {r.accession for r in old_rows + new_rows}
    assert walk_calls == 1
    assert result.files_read == (newer,)


def test_incremental_settled_walk_uses_cache_and_preserves_first_listing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    monkeypatch.setattr(
        edgar_raw, "filing_index_quarter", lambda *_a, **_k: pytest.fail("settled request")
    )
    cik = APPLE
    accession = "0000320193-25-000001"
    cache = Path(source._settings.edgar.cache_dir) / "index/2025-QTR4.idx.gz"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(
        gzip.compress(
            (
                index_header() + index_line("3", "Company", int(cik), "2025-12-30", accession)
            ).encode()
        )
    )
    file = _incremental_file(date(2026, 4, 2))
    closed_file = _incremental_file(date(2026, 3, 31))
    new_row = _incremental_row(cik, "0000320193-26-000002", "10-K", date(2026, 4, 2))
    monkeypatch.setattr(
        source, "_incremental_daily_rows", lambda chosen: (new_row,) if chosen == file else ()
    )
    monkeypatch.setattr(
        source,
        "_incremental_stamps",
        lambda rows: {
            (name, acc): datetime(2025, 12, 30, tzinfo=UTC)
            for name, by_accession in rows.items()
            for acc in by_accession
        },
    )
    state = _incremental_state(
        files=(closed_file, file),
        cursors={closed_file.path: ("1", "1")},
        filers={cik: ((2025, 4), (2026, 2))},
        settled_dates={(2025, 4): date(2026, 1, 1), (2026, 1): date(2026, 4, 1)},
    )
    q1 = Path(source._settings.edgar.cache_dir) / "index/2026-QTR1.idx.gz"
    q1.write_bytes(gzip.compress(index_header().encode()))
    result = source.incremental_index(state)
    assert {r.accession for r in result.rows} == {accession, new_row.accession}
    assert not next(r for r in result.listings if r.accession == accession).is_daily


def test_incremental_reconcile_counts_absent_and_corrects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    monkeypatch.setattr(source, "_settled", lambda *_args: True)
    accession = "0000320193-26-000001"
    missing = "0000320193-26-000002"
    accepted = datetime(2026, 1, 10, tzinfo=UTC)
    stored = tuple(
        FilingRow(
            APPLE,
            a,
            "10-K",
            "Company",
            date(2026, 1, 10),
            accepted,
            date(2026, 1, 10),
            accepted,
            accepted,
        )
        for a in (accession, missing)
    )
    text = index_header() + index_line("10-K", "Company", int(APPLE), "2026-01-09", accession)
    monkeypatch.setattr(source, "_incremental_stamps", lambda _rows: {(APPLE, accession): accepted})
    result = source.incremental_index(
        _incremental_state(
            stored=stored,
            issuer_ciks=frozenset({APPLE}),
            quarterly={(2026, 1): (text, date(2026, 4, 1))},
        )
    )
    assert result.counts["index_reconcile_absent"] == 1
    assert len(result.rows) == 1
    assert result.rows[0].filed_on == date(2026, 1, 9)
    assert not result.listings[0].is_daily


def test_incremental_first_listing_and_same_run_form_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    accession = "0000320193-26-000001"
    first, second = (_incremental_file(date(2026, 4, day)) for day in (1, 2))
    original = _incremental_row(APPLE, accession, "10-K", date(2026, 4, 1))
    corrected = _incremental_row(APPLE, accession, "10-K", date(2026, 3, 31))
    monkeypatch.setattr(
        source,
        "_incremental_daily_rows",
        lambda file: (corrected,) if file == second else (original,),
    )
    monkeypatch.setattr(
        source,
        "_incremental_stamps",
        lambda _rows: {(APPLE, accession): datetime(2026, 4, 1, tzinfo=UTC)},
    )
    state = _incremental_state(files=(second, first))
    result = source.incremental_index(state)
    assert [(r.filed_on, r.known_at) for r in result.rows] == [
        (date(2026, 4, 1), datetime(2026, 4, 1, tzinfo=UTC)),
        (date(2026, 3, 31), state.now),
    ]
    changed_form = _incremental_row(APPLE, accession, "S-3", date(2026, 3, 31))
    monkeypatch.setattr(
        source,
        "_incremental_daily_rows",
        lambda file: (changed_form,) if file == second else (original,),
    )
    refused = source.incremental_index(state)
    assert len(refused.rows) == 1
    assert refused.rows[0].filed_on == original.filed_on
    assert refused.counts["index_refused"] == 1


def test_incremental_valid_correction_survives_bad_name_and_latest_revision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    accession = "0000320193-26-000001"
    accepted = datetime(2026, 4, 1, tzinfo=UTC)
    first = FilingRow(
        APPLE,
        accession,
        "10-K",
        "Company",
        date(2026, 4, 1),
        accepted,
        date(2026, 4, 1),
        accepted,
        accepted,
    )
    file1, file2 = (_incremental_file(date(2026, 4, day)) for day in (2, 3))
    bad = replace(
        _incremental_row(APPLE, accession, "10-K", date(2026, 3, 31)), company_name="Wrong"
    )
    good = _incremental_row(APPLE, accession, "10-K", date(2026, 3, 31))
    monkeypatch.setattr(
        source, "_incremental_daily_rows", lambda file: (bad,) if file == file1 else (good,)
    )
    monkeypatch.setattr(source, "_incremental_stamps", lambda _rows: {(APPLE, accession): accepted})
    result = source.incremental_index(
        _incremental_state(stored=(first,), files=(file1, file2), issuer_ciks=frozenset({APPLE}))
    )
    assert len(result.rows) == 1 and result.rows[0].filed_on == good.filed_on
    assert result.counts["index_refused"] == 1
    latest = replace(
        first,
        filed_on=good.filed_on,
        listed_on=date(2026, 4, 2),
        known_at=datetime(2026, 4, 2, tzinfo=UTC),
    )
    already = source.incremental_index(
        _incremental_state(stored=(latest, first), files=(file2,), issuer_ciks=frozenset({APPLE}))
    )
    assert not already.rows


def test_incremental_missing_unsettled_quarter_fails_closed(tmp_path: Path) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    file = _incremental_file(date(2026, 4, 2))
    source._incremental_daily_rows = lambda _file: (
        _incremental_row(APPLE, "0000320193-26-000002", "10-K", date(2026, 4, 2)),
    )
    with pytest.raises(ValueError, match="unsettled quarter"):
        source.incremental_index(
            _incremental_state(files=(file,), filers={APPLE: ((2026, 1), (2026, 2))})
        )


def test_incremental_ignores_unsettled_form_idx(tmp_path: Path) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    text = index_header() + index_line(
        "10-K", "Company", int(APPLE), "2026-04-01", "0000320193-26-000001"
    )
    result = source.incremental_index(
        _incremental_state(quarterly={(2026, 2): (text, date(2026, 4, 2))})
    )
    assert not result.rows


def test_incremental_daily_parser_reads_t317_fixture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    fixture = FIXTURES / "daily_index/form.20260401.idx.gz"
    path = tmp_path / "form.20260401.idx"
    path.write_bytes(gzip.decompress(fixture.read_bytes()))
    monkeypatch.setattr(edgar_raw, "daily_index_file", lambda *_a, **_k: path)
    rows = source._incremental_daily_rows(_incremental_file(date(2026, 4, 1)))
    assert rows and rows[0].filed_on == date(2026, 4, 1)


def test_daily_keeper_gets_the_cached_body_before_it_is_parsed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Plan T347: the keeper sees the exact bytes the parser then reads, and a
    keeper that refuses (a failed archive write) stops the parse."""
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    path = tmp_path / "form.20260401.idx"
    path.write_bytes(gzip.decompress((FIXTURES / "daily_index/form.20260401.idx.gz").read_bytes()))
    monkeypatch.setattr(edgar_raw, "daily_index_file", lambda *_a, **_k: path)
    file = _incremental_file(date(2026, 4, 1))
    kept: list[tuple[DailyIndexFile, Path, bytes]] = []
    source.daily_index_keeper = lambda *args: kept.append(args)
    assert source._incremental_daily_rows(file)
    assert kept == [(file, path, path.read_bytes())]

    def refuse(*_args: Any) -> None:
        raise RuntimeError("archive write refused")

    source.daily_index_keeper = refuse
    parsed: list[str] = []
    monkeypatch.setattr(
        edgar_source_module, "parse_filing_index", lambda *a: parsed.append("x") or a
    )
    with pytest.raises(RuntimeError, match="refused"):
        source._incremental_daily_rows(file)
    assert parsed == []


def test_daily_index_file_records_the_url_and_fetch_time_of_its_bytes(tmp_path: Path) -> None:
    """Plan T347: the sidecar names the URL, UTC fetch time and hash of the bytes
    fetched; another hash (a re-posted body, or an old sidecar) has none."""
    settings = edgar_settings(tmp_path)
    file = DailyIndexFile("daily-index/2026/QTR2/form.20260401.idx", "form.20260401.idx", "x", "1")
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"v1"))
    )
    before = datetime.now(UTC)
    path = edgar_raw.daily_index_file(2026, 2, file, settings=settings, client=client)
    url, fetched_at = edgar_raw.daily_index_fetch(path, hashlib.sha256(b"v1").hexdigest())
    assert url == "https://www.sec.gov/Archives/edgar/daily-index/2026/QTR2/form.20260401.idx"
    assert fetched_at is not None and before <= fetched_at <= datetime.now(UTC)
    assert fetched_at.utcoffset() == timedelta(0)
    assert edgar_raw.daily_index_fetch(path, hashlib.sha256(b"v2").hexdigest()) == (None, None)


def test_fixture_incremental_call_is_read_only() -> None:
    accepted = datetime(2026, 4, 1, tzinfo=UTC)
    row = FilingRow(
        APPLE,
        "0000320193-26-000001",
        "10-K",
        "Company",
        date(2026, 3, 31),
        accepted,
        date(2026, 4, 1),
        accepted,
        accepted,
    )
    fixture = FixtureFilingSource(incremental_rows=(row,))
    state = _incremental_state()
    result = fixture.incremental_index(state)
    assert result.rows == (row,)
    assert result.listings[0].is_daily
    assert fixture.incremental_index(state).rows == (row,)


def test_stored_13d_filer_does_not_become_issuer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    cik = "0000222222"
    accepted = datetime(2026, 4, 1, tzinfo=UTC)
    stored = FilingRow(
        cik,
        "0000950123-26-000001",
        "SC 13D",
        "Company",
        date(2026, 4, 1),
        accepted,
        date(2026, 4, 1),
        accepted,
        accepted,
    )
    earlier, current = (_incremental_file(date(2026, 4, day)) for day in (1, 2))
    old_row = _incremental_row(cik, "0000222222-26-000002", "3", date(2026, 4, 1))
    issuer_row = _incremental_row(cik, "0000222222-26-000003", "10-K", date(2026, 4, 2))
    monkeypatch.setattr(
        source,
        "_incremental_daily_rows",
        lambda file: (old_row,) if file == earlier else (issuer_row,),
    )
    monkeypatch.setattr(
        source,
        "_incremental_stamps",
        lambda _rows: {(cik, old_row.accession): accepted, (cik, issuer_row.accession): accepted},
    )
    only_filer = _incremental_state(stored=(stored,), files=(earlier,))
    assert not source.incremental_index(only_filer).rows
    promoted = _incremental_state(
        stored=(stored,), files=(earlier, current), filers={cik: ((2026, 2), (2026, 2))}
    )
    result = source.incremental_index(promoted)
    assert {row.accession for row in result.rows} == {old_row.accession, issuer_row.accession}


def test_incremental_pending_and_acceptance_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    file = _incremental_file(date(2026, 4, 1))
    accession = "0000320193-26-000001"
    row = _incremental_row(APPLE, accession, "10-K", date(2026, 3, 31))
    monkeypatch.setattr(source, "_incremental_daily_rows", lambda _file: (row, row))
    monkeypatch.setattr(source, "_incremental_stamps", lambda _rows: {})
    result = source.incremental_index(_incremental_state(files=(file,)))
    assert not result.rows
    assert len(result.pending) == 1
    assert result.pending[0].filed_on == date(2026, 3, 31)
    changed_file = _incremental_file(date(2026, 4, 2))
    changed_row = replace(row, filed_on=date(2026, 4, 1))
    monkeypatch.setattr(source, "_incremental_daily_rows", lambda _file: (changed_row,))
    changed = source.incremental_index(
        _incremental_state(pending=result.pending, files=(changed_file,))
    )
    assert changed.pending == result.pending
    assert changed.counts["index_pending_filed_on_changed"] == 1
    assert not changed.rows
    accepted = datetime(2026, 4, 1, 20, tzinfo=UTC)
    monkeypatch.setattr(
        source,
        "_incremental_stamps",
        lambda _rows: {(APPLE, accession): accepted},
    )
    later = source.incremental_index(_incremental_state(pending=result.pending))
    assert len(later.rows) == 1
    assert later.rows[0].known_at == later.rows[0].accepted_at == accepted
    assert later.rows[0].known_at != datetime(2026, 3, 31, tzinfo=UTC)
    assert not later.pending


def test_incremental_unstampable_quarter_is_the_first_filed_on_quarter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#3041: the quarter that decides an unstampable accession is its first
    listing's filed_on quarter (T323a), fresh or pending, never the quarter of
    a pending row's listed_on, which a settled form.idx's Last-Modified puts a
    quarter late. A rebuild and an incremental store then decide alike."""
    from tradepartner.adapters.filings import PendingIndexRow

    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    # Pending from 2025 Q4's form.idx, listed at its Last-Modified in 2026 Q1.
    late = PendingIndexRow(
        APPLE, "0000320193-25-000009", "8-K", "Company", date(2025, 12, 23), date(2026, 1, 12)
    )
    # A fresh first listing in a 2026 Q2 daily file, filed in Q1.
    file = _incremental_file(date(2026, 4, 1))
    fresh = _incremental_row(APPLE, "0000320193-26-000009", "10-K", date(2026, 3, 31))
    monkeypatch.setattr(source, "_incremental_daily_rows", lambda _file: (fresh,))
    asked: dict[str, tuple[int, int]] = {}

    def stamps(
        rows: dict[str, dict[str, tuple[UnstampedFiling, tuple[int, int]]]],
    ) -> dict[tuple[str, str], datetime | None]:
        asked.update({a: q for by_cik in rows.values() for a, (_, q) in by_cik.items()})
        return {}

    monkeypatch.setattr(source, "_incremental_stamps", stamps)
    result = source.incremental_index(_incremental_state(pending=(late,), files=(file,)))
    assert asked == {late.accession: (2025, 4), fresh.accession: (2026, 1)}
    assert {r.accession for r in result.pending} == {late.accession, fresh.accession}


def test_incremental_keeps_exchange_only_and_filer_13d(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    file = _incremental_file(date(2026, 4, 1))
    exchange = _incremental_row("0001354457", "0001354457-26-000001", "25-NSE", date(2026, 4, 1))
    filer = _incremental_row("0000950123", "0000950123-26-000001", "SC 13D", date(2026, 4, 1))
    monkeypatch.setattr(source, "_incremental_daily_rows", lambda _file: (exchange, filer))
    monkeypatch.setattr(
        source,
        "_incremental_stamps",
        lambda _rows: {
            (row.cik, row.accession): datetime(2026, 4, 1, tzinfo=UTC) for row in (exchange, filer)
        },
    )
    result = source.incremental_index(_incremental_state(files=(file,)))
    assert {(row.cik, row.accession) for row in result.rows} == {
        (exchange.cik, exchange.accession),
        (filer.cik, filer.accession),
    }


def test_incremental_refuses_changed_stamp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    accession = "0000320193-26-000001"
    accepted = datetime(2026, 4, 1, 20, tzinfo=UTC)
    stored = FilingRow(
        APPLE,
        accession,
        "10-K",
        "Company",
        date(2026, 4, 1),
        accepted,
        date(2026, 4, 1),
        accepted,
        accepted,
    )
    file = _incremental_file(date(2026, 4, 2))
    monkeypatch.setattr(
        source,
        "_incremental_daily_rows",
        lambda _file: (_incremental_row(APPLE, accession, "10-K", date(2026, 4, 2)),),
    )
    monkeypatch.setattr(
        source,
        "_incremental_stamps",
        lambda _rows: {(APPLE, accession): accepted + timedelta(hours=1)},
    )
    result = source.incremental_index(_incremental_state(stored=(stored,), files=(file,)))
    assert not result.rows
    assert result.stamp_changed_ciks == frozenset({APPLE})
    assert result.counts["index_stamp_changed"] == 1


def test_sec_form_stamp_uses_cache_and_refuses_unlisted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The issuer lookup must never date an accession absent from its submissions."""
    accession = "0000320193-26-000123"
    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    record = SubmissionRecord(
        accession, "4", "form4.xml", False, CLOCK, filing_date=date(2026, 9, 24)
    )
    calls: list[str] = []

    def fetched(cik: str, wanted: set[str]) -> edgar_source_module._Submissions:
        calls.append(cik)
        return edgar_source_module._Submissions({accession: record}, [], CLOCK)

    monkeypatch.setattr(source, "_fetch_submissions", fetched)
    monkeypatch.setattr(source, "_sgml_checked", lambda _cik, records: dict(records))
    assert source.sec_form_stamp(APPLE, accession, date(2026, 9, 24)) == record
    assert source.sec_form_stamp(APPLE, accession, date(2026, 9, 24)) == record
    assert source.sec_form_stamp(APPLE, "0000320193-26-999999", date(2026, 9, 24)) is None
    assert calls == [APPLE, APPLE]


def test_stored_index_stamp_wins_over_stamps_cache(tmp_path: Path) -> None:
    settings = edgar_settings(tmp_path)
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    accession = "0000320193-26-000123"
    accepted = CLOCK - timedelta(days=1)
    stored_index.insert_listings(
        conn,
        [
            stored_index.Listing(
                APPLE,
                accession,
                "10-K",
                "Apple",
                date(2026, 9, 24),
                accepted,
                date(2026, 9, 24),
                True,
            )
        ],
        CLOCK,
    )
    source._save_stamps(
        APPLE,
        {
            accession: SubmissionRecord(
                accession, "10-Q", "document.htm", False, CLOCK - timedelta(days=2)
            )
        },
    )
    source.use_index(conn)
    records = source._read_stamps(APPLE)
    assert records[accession].accepted_at == accepted
    assert records[accession].form == "10-K"


def test_filing_index_reads_table_and_uncommitted_rows_without_quarter_walk(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    stored = stored_index.Listing(
        APPLE,
        "0000320193-26-000123",
        "10-K",
        "Apple",
        date(2026, 9, 23),
        CLOCK - timedelta(days=2),
        date(2026, 9, 23),
        True,
    )
    fresh = stored_index.Listing(
        APPLE,
        "0000320193-26-000124",
        "10-Q",
        "Apple",
        date(2026, 9, 24),
        CLOCK - timedelta(days=1),
        date(2026, 9, 24),
        True,
    )
    stored_index.insert_listings(conn, [stored], CLOCK)
    source.use_index(conn, [fresh])
    monkeypatch.setattr(source, "_rows", lambda *_args: pytest.fail("quarter walk"))
    assert [entry.accession for entry in source.filing_index()] == [
        stored.accession,
        fresh.accession,
    ]


def test_table_index_matches_quarterly_walk_for_issuer_history(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    accepted = CLOCK - timedelta(days=1)
    rows = [
        UnstampedFiling(APPLE, "Apple", form, f"0000320193-26-{n:06d}", date(2026, 9, 24))
        for n, form in ((1, "10-K"), (2, "8-K"))
    ]
    quarterly = EdgarFilingSource(settings, clock=lambda: CLOCK)
    monkeypatch.setattr(quarterly, "_rows", lambda *_args: iter(((2026, 3), row) for row in rows))
    monkeypatch.setattr(
        quarterly,
        "_stamp_each",
        lambda _kept: iter(
            [
                (
                    APPLE,
                    {
                        row.accession: SubmissionRecord(
                            row.accession, row.form, "document.htm", False, accepted
                        )
                        for row in rows
                    },
                )
            ]
        ),
    )
    expected = quarterly.filing_index()

    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    stored_index.insert_listings(
        conn,
        [
            stored_index.Listing(
                row.cik,
                row.accession,
                row.form,
                row.company_name,
                row.filed_on,
                accepted,
                row.filed_on,
                True,
            )
            for row in rows
        ],
        CLOCK,
    )
    table = EdgarFilingSource(settings, clock=lambda: CLOCK)
    table.use_index(conn)
    monkeypatch.setattr(table, "_rows", lambda *_args: pytest.fail("quarter walk"))
    assert table.filing_index() == expected
    assert table.filing_index_for_cik(APPLE) == expected
    assert table.filing_index_for_forms({"8-K"}) == [e for e in expected if e.form == "8-K"]


def test_table_index_matches_quarterly_issuer_and_exchange_copy_rules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    accepted = CLOCK - timedelta(days=1)
    exchange_accession = "0000000007-26-000002"
    spec = [
        (APPLE, "10-K", "0000320193-26-000001"),
        ("0000000003", "SC 13D", "0000000003-26-000001"),
        ("0000000004", "25", "0000000005-26-000001"),
        ("0000000006", "25", "0000000006-26-000001"),
        ("0000000007", "10-K", "0000000007-26-000001"),
        ("0000000007", "25-NSE", exchange_accession),
        ("0000000008", "25-NSE", exchange_accession),
    ]
    rows = [
        UnstampedFiling(cik, "Issuer", form, accession, date(2026, 9, 24))
        for cik, form, accession in spec
    ]
    quarterly = EdgarFilingSource(settings, clock=lambda: CLOCK)
    monkeypatch.setattr(quarterly, "_rows", lambda *_args: iter(((2026, 3), row) for row in rows))

    def stamps(kept: Any) -> Any:
        return iter(
            [
                (
                    cik,
                    {
                        accession: SubmissionRecord(accession, row.form, "doc.xml", False, accepted)
                        for accession, (row, _quarter) in by_accession.items()
                    },
                )
                for cik, by_accession in kept.items()
            ]
        )

    monkeypatch.setattr(quarterly, "_stamp_each", stamps)
    expected = quarterly.filing_index()
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    stored_index.insert_listings(
        conn,
        [
            stored_index.Listing(
                row.cik,
                row.accession,
                row.form,
                row.company_name,
                row.filed_on,
                accepted,
                row.filed_on,
                True,
                0 if row.cik != "0000000008" else 1,
            )
            for row in rows
        ],
        CLOCK,
    )
    table = EdgarFilingSource(settings, clock=lambda: CLOCK)
    table.use_index(conn)
    monkeypatch.setattr(table, "_rows", lambda *_args: pytest.fail("quarter walk"))
    assert table.filing_index() == expected
    assert table.filing_index_for_cik("0000000003") == []
    assert table.filing_index_for_cik("0000000006") == []
    assert table.filing_index_for_forms({"25-NSE"}) == [
        entry for entry in expected if entry.form == "25-NSE"
    ]


def test_completed_index_seed_routes_full_rebuild_to_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    base = edgar_settings(tmp_path)
    settings = base.model_copy(
        update={"store": base.store.model_copy(update={"path": str(tmp_path / "store.duckdb")})}
    )
    conn = duckdb.connect(settings.store.path)
    schema.init_schema(conn)
    accession = "0000320193-26-000123"
    stored_index.insert_listings(
        conn,
        [
            stored_index.Listing(
                APPLE,
                accession,
                "10-K",
                "Apple",
                date(2026, 9, 24),
                CLOCK - timedelta(days=1),
                date(2026, 9, 24),
                True,
            )
        ],
        CLOCK,
    )
    conn.execute(
        "INSERT INTO ingestion_runs (run_id, source, started_at, status, mode) "
        "VALUES ('seed', 'edgar_index', ?, 'ok', 'rebuild')",
        [CLOCK],
    )
    conn.close()
    source = EdgarFilingSource(settings, clock=lambda: CLOCK, prefer_stored_index=True)
    monkeypatch.setattr(source, "_rows", lambda *_args: pytest.fail("quarter walk"))
    assert [entry.accession for entry in source.filing_index()] == [accession]

    nightly = EdgarFilingSource(settings, clock=lambda: CLOCK)
    monkeypatch.setattr(nightly, "_rows", lambda *_args: iter(()))
    assert nightly.filing_index() == []  # key-off nightly still walks the quarterly files

    stale_repair = EdgarFilingSource(
        settings, clock=lambda: CLOCK + timedelta(days=1), prefer_stored_index=True
    )
    with pytest.raises(RuntimeError, match="stored filing index is stale"):
        stale_repair.filing_index()


def test_statement_backfill_row_does_not_freshen_index_seed(tmp_path: Path) -> None:
    """#2924: a statement backfill's `ok` row reads no index, so it is not a seed."""
    base = edgar_settings(tmp_path)
    settings = base.model_copy(
        update={"store": base.store.model_copy(update={"path": str(tmp_path / "store.duckdb")})}
    )
    conn = duckdb.connect(settings.store.path)
    schema.init_schema(conn)
    conn.execute(
        "INSERT INTO ingestion_runs (run_id, source, started_at, status, mode) VALUES "
        "('seed', 'edgar_index', ?, 'ok', 'rebuild'), "
        "('backfill', 'edgar_index', ?, 'ok', 'statement_backfill')",
        [CLOCK - timedelta(days=1), CLOCK],
    )
    conn.close()
    repair = EdgarFilingSource(settings, clock=lambda: CLOCK, prefer_stored_index=True)
    with pytest.raises(RuntimeError, match="stored filing index is stale"):
        repair.filing_index()


def test_table_delisting_fetches_missing_stamp_metadata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    accession = "0000320193-26-000128"
    accepted = CLOCK - timedelta(days=1)
    stored_index.insert_listings(
        conn,
        [
            stored_index.Listing(
                APPLE,
                accession,
                "25",
                "Apple",
                date(2026, 9, 24),
                accepted,
                date(2026, 9, 24),
                True,
            )
        ],
        CLOCK,
    )
    source.use_index(conn)
    record = SubmissionRecord(accession, "25", "form25.xml", False, accepted)
    calls: list[set[str]] = []

    def fetch(_cik: str, wanted: set[str]) -> edgar_source_module._Submissions:
        calls.append(wanted)
        return edgar_source_module._Submissions({accession: record}, [], CLOCK)

    monkeypatch.setattr(source, "_fetch_submissions", fetch)
    monkeypatch.setattr(source, "_sgml_checked", lambda _cik, records: dict(records))
    monkeypatch.setattr(
        source,
        "_fetch_delisting",
        lambda cik, acc, form, _document, at: DelistingFiling(cik, form, "Common", "NYSE", acc, at),
    )
    assert [filing.accession for filing in source.delistings()] == [accession]
    assert calls == [{accession}]


def test_table_filing_events_refresh_keeps_cache_only_records_and_stamp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    accession = "0000320193-26-000129"
    accepted = CLOCK - timedelta(days=1)
    stored_index.insert_listings(
        conn,
        [
            stored_index.Listing(
                APPLE,
                accession,
                "8-K",
                "Apple",
                date(2026, 9, 24),
                accepted,
                date(2026, 9, 24),
                True,
            )
        ],
        CLOCK,
    )
    sentinel = "0000320193-26-000130"
    cached_at = accepted - timedelta(hours=1)
    source._save_stamps(
        APPLE,
        {
            accession: SubmissionRecord(accession, "8-K", "document.htm", False, cached_at),
            sentinel: SubmissionRecord(sentinel, "8-K", "", False, None),
        },
        items_refreshed=False,
    )
    source.use_index(conn)
    monkeypatch.setattr(
        source,
        "_items_source",
        lambda _cik, _wanted: (
            {
                accession: SubmissionRecord(
                    accession, "8-K", "document.htm", False, cached_at, "1.01"
                )
            },
            True,
        ),
    )
    assert [event.accepted_at for event in source.filing_events(APPLE)] == [accepted]
    cached = source._load_stamps(APPLE)
    assert cached[accession].accepted_at == cached_at
    assert cached[accession].items == "1.01"
    assert cached[sentinel].accepted_at is None


def test_pending_table_rows_remain_unstamped_and_counted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={
            "events": settings.events.model_copy(
                update={"sec_forms_enabled": True, "sec_forms_backfill_start": date(2026, 1, 1)}
            )
        }
    )
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    rows = [
        (APPLE, "10-K", "0000320193-26-000131"),
        ("0000000004", "25", "0000000005-26-000132"),
        ("0000000003", "SC 13D", "0000000003-26-000133"),
    ]
    conn.executemany(
        "INSERT INTO filing_index_pending "
        "(cik, accession, form, company_name, filed_on, listed_on) "
        "VALUES (?, ?, ?, 'Issuer', ?, ?)",
        [
            (cik, accession, form, date(2026, 9, 24), date(2026, 9, 24))
            for cik, form, accession in rows
        ],
    )
    source.use_index(conn)
    assert source.filing_index() == []
    assert {row.accession for row in source.unstamped_filings} == {rows[0][2], rows[1][2]}
    pending_13d = source._stored_13d_rows({"SC 13D"})
    assert [row.accession for row in pending_13d] == [rows[2][2]]
    # SEC has not published the acceptance yet: the submissions answer is empty.
    monkeypatch.setattr(
        source,
        "_fetch_submissions",
        lambda _cik, _wanted: edgar_source_module._Submissions({}, [], CLOCK, empty=True),
    )
    assert (
        source._sec_stamped(pending_13d[0].cik, pending_13d[0].accession, pending_13d[0].filed_on)
        is None
    )
    assert source.sec_forms_counts["unstamped"] == 1
    monkeypatch.setattr(source, "_stamp_each", lambda kept: iter((cik, {}) for cik in kept))
    assert source.delistings() == []
    assert source.unstamped_delistings == 1


def test_pending_form25_is_stamped_on_demand(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    accession = "0000000005-26-000137"
    cik = "0000000004"
    conn.execute(
        "INSERT INTO filing_index_pending "
        "(cik, accession, form, company_name, filed_on, listed_on) "
        "VALUES (?, ?, '25', 'Issuer', ?, ?)",
        [cik, accession, date(2026, 9, 24), date(2026, 9, 24)],
    )
    source.use_index(conn)
    record = SubmissionRecord(accession, "25", "form25.xml", False, CLOCK - timedelta(days=1))
    monkeypatch.setattr(
        source,
        "_fetch_submissions",
        lambda _cik, _wanted: edgar_source_module._Submissions({accession: record}, [], CLOCK),
    )
    monkeypatch.setattr(source, "_sgml_checked", lambda _cik, records: dict(records))
    monkeypatch.setattr(
        source,
        "_fetch_delisting",
        lambda issuer, acc, form, _document, at: DelistingFiling(
            issuer, form, "Common", "NYSE", acc, at
        ),
    )
    assert [row.accession for row in source.delistings()] == [accession]
    assert source.unstamped_delistings == 0


def test_table_readers_honor_index_first_year(tmp_path: Path) -> None:
    settings = edgar_settings(tmp_path, index_first_year=2026)
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    old = stored_index.Listing(
        APPLE,
        "0000320193-25-000001",
        "10-K",
        "Apple",
        date(2025, 9, 24),
        CLOCK - timedelta(days=366),
        date(2025, 9, 24),
        False,
    )
    old_delisting = replace(old, accession="0000320193-25-000002", form="25")
    current = replace(
        old,
        accession="0000320193-26-000001",
        filed_on=date(2026, 9, 24),
        accepted_at=CLOCK - timedelta(days=1),
        listed_on=date(2026, 9, 24),
    )
    stored_index.insert_listings(conn, [old, old_delisting, current], CLOCK)
    source.use_index(conn)
    assert [row.accession for row in source.filing_index()] == [current.accession]
    assert [row.accession for row in source.filing_index_for_cik(APPLE)] == [current.accession]
    assert source.delistings() == []


def test_uncommitted_revision_waits_for_its_known_at(tmp_path: Path) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    later = FilingRow(
        APPLE,
        "0000320193-26-000136",
        "10-K",
        "Apple",
        date(2026, 9, 24),
        CLOCK - timedelta(days=1),
        date(2026, 9, 24),
        CLOCK + timedelta(days=1),
        CLOCK + timedelta(days=1),
    )
    source.use_index(conn, [later])
    assert source.filing_index() == []
    assert source.filing_index_for_cik(APPLE) == []


def test_13d_cutoff_uses_first_known_date_and_counts_crossing(tmp_path: Path) -> None:
    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={
            "events": settings.events.model_copy(
                update={"sec_forms_enabled": True, "sec_forms_backfill_start": date(2026, 1, 1)}
            )
        }
    )
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    accession = "0000320193-26-000123"
    first = stored_index.Listing(
        APPLE,
        accession,
        "SC 13D",
        "Apple",
        date(2025, 12, 31),
        CLOCK - timedelta(days=3),
        date(2026, 1, 2),
        True,
    )
    corrected = replace(first, filed_on=date(2026, 1, 2), listed_on=date(2026, 1, 3))
    stored_index.insert_listings(conn, [first], CLOCK - timedelta(days=2))
    stored_index.insert_listings(conn, [corrected], CLOCK - timedelta(days=1))
    source._save_stamps(
        APPLE,
        {
            accession: SubmissionRecord(
                accession, "SC 13D", "document.htm", False, first.accepted_at
            )
        },
    )
    source.use_index(conn)
    assert source._stored_13d_rows({"SC 13D"}) == []
    assert source.sec_forms_counts["sec_forms_cutoff_corrected"] == 1
    assert source.sec_form_stamp(APPLE, accession, corrected.filed_on).filing_date == first.filed_on


def test_stored_13d_first_row_keeps_sec_order_when_cik_order_differs(tmp_path: Path) -> None:
    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={
            "events": settings.events.model_copy(
                update={"sec_forms_enabled": True, "sec_forms_backfill_start": date(2026, 1, 1)}
            )
        }
    )
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    accession = "0000000002-26-000001"
    rows = [
        stored_index.Listing(
            cik,
            accession,
            "SC 13D",
            "Issuer",
            date(2026, 9, 24),
            CLOCK - timedelta(days=1),
            date(2026, 9, 24),
            True,
        )
        for cik in ("0000000002", "0000000001")
    ]
    rows = [replace(row, list_position=position) for position, row in enumerate(rows)]
    stored_index.insert_listings(conn, rows, CLOCK)
    source.use_index(conn)
    assert source._stored_13d_rows({"SC 13D"})[0].cik == "0000000002"


def test_first_known_sec_filed_date_refuses_other_stored_date(tmp_path: Path) -> None:
    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    accession = "0000320193-26-000125"
    first = stored_index.Listing(
        APPLE,
        accession,
        "SC 13D",
        "Apple",
        date(2026, 9, 23),
        CLOCK - timedelta(days=3),
        date(2026, 9, 23),
        True,
    )
    corrected = replace(first, filed_on=date(2026, 9, 24), listed_on=date(2026, 9, 24))
    stored_index.insert_listings(conn, [first], CLOCK - timedelta(days=2))
    stored_index.insert_listings(conn, [corrected], CLOCK - timedelta(days=1))
    source._save_stamps(
        APPLE,
        {
            accession: SubmissionRecord(
                accession, "SC 13D", "document.htm", False, first.accepted_at
            )
        },
    )
    source.use_index(conn)
    record = source.sec_form_stamp(APPLE, accession, corrected.filed_on)
    assert record is not None and record.filing_date == first.filed_on
    stored = SecFormFiling(
        accession, first.form, first.accepted_at, corrected.filed_on, (APPLE,), (APPLE,)
    )
    derived = replace(stored, filed_date=record.filing_date)
    assert write_sec_form_accession(conn, stored, ingested_at=CLOCK).added == 1
    assert write_sec_form_accession(conn, derived, ingested_at=CLOCK).changed == 1


def test_table_event_clock_uses_first_known_date_after_correction(tmp_path: Path) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK + timedelta(days=2))
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    accession = "0000320193-26-000135"
    accepted = CLOCK
    first = stored_index.Listing(
        APPLE,
        accession,
        "8-K",
        "Apple",
        date(2026, 9, 24),
        accepted,
        date(2026, 9, 24),
        True,
    )
    stored_index.insert_listings(conn, [first], CLOCK)
    stored_index.insert_listings(
        conn,
        [replace(first, filed_on=date(2026, 9, 23), listed_on=date(2026, 9, 25))],
        CLOCK + timedelta(days=1),
    )
    source.use_index(conn)
    source._check_event_clock(
        APPLE,
        SubmissionRecord(
            accession, "8-K", "document.htm", False, accepted, filing_date=date(2026, 9, 23)
        ),
    )
    assert source.filing_events_clock_suspect == 0


def test_delistings_reads_stored_index_without_quarter_walk(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    accession = "0000320193-26-000123"
    accepted = CLOCK - timedelta(days=1)
    stored_index.insert_listings(
        conn,
        [
            stored_index.Listing(
                APPLE,
                accession,
                "25",
                "Apple",
                date(2026, 9, 24),
                accepted,
                date(2026, 9, 24),
                True,
            )
        ],
        CLOCK,
    )
    source._save_stamps(
        APPLE, {accession: SubmissionRecord(accession, "25", "form25.xml", False, accepted)}
    )
    source._save_delisting_cache(
        accession, DelistingFiling(APPLE, "25", "Common", "NASDAQ", accession, accepted)
    )
    source.use_index(conn)
    monkeypatch.setattr(source, "_rows", lambda *_args: pytest.fail("quarter walk"))
    assert [row.accession for row in source.delistings()] == [accession]


def test_stored_delisting_uses_first_sec_row_across_cik_groups(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    first_cik, second_cik = "0000000002", "0000000001"
    target = "0000000002-26-000001"
    rows = [
        stored_index.Listing(
            second_cik,
            "0000000001-26-000000",
            "25",
            "Other",
            date(2026, 9, 23),
            CLOCK - timedelta(days=2),
            date(2026, 9, 23),
            True,
        ),
        *[
            stored_index.Listing(
                cik,
                target,
                "25",
                "Issuer",
                date(2026, 9, 24),
                CLOCK - timedelta(days=1),
                date(2026, 9, 24),
                True,
            )
            for cik in (first_cik, second_cik)
        ],
    ]
    rows[-2:] = [replace(row, list_position=position) for position, row in enumerate(rows[-2:])]
    stored_index.insert_listings(conn, rows, CLOCK)
    for cik in {row.cik for row in rows}:
        source._save_stamps(
            cik,
            {
                row.accession: SubmissionRecord(
                    row.accession, row.form, "form25.xml", False, row.accepted_at
                )
                for row in rows
                if row.cik == cik
            },
        )
    source.use_index(conn)
    monkeypatch.setattr(
        source,
        "_fetch_delisting",
        lambda cik, accession, form, _document, accepted: DelistingFiling(
            cik, form, "Common", "NYSE", accession, accepted
        ),
    )
    filings = source.delistings()
    assert next(filing.cik for filing in filings if filing.accession == target) == first_cik


def test_stale_fact_count_opens_only_touched_cik_stamps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    other = "0000000002"
    rows = [
        stored_index.Listing(
            cik,
            f"{i:010d}-26-000001",
            "10-K",
            "Issuer",
            date(2026, 9, 24),
            CLOCK - timedelta(days=1),
            date(2026, 9, 24),
            True,
        )
        for i, cik in ((320193, APPLE), (2, other))
    ]
    stored_index.insert_listings(conn, rows, CLOCK)
    for row in rows:
        source._save_stamps(
            row.cik,
            {
                row.accession: SubmissionRecord(
                    row.accession, row.form, "document.htm", False, row.accepted_at
                )
            },
        )
    source.use_index(conn, touched_ciks=frozenset({APPLE}))
    load = source._load_stamps
    monkeypatch.setattr(
        source,
        "_load_stamps",
        lambda cik: load(cik) if cik == APPLE else pytest.fail("untouched stamps loaded"),
    )
    assert source._stale_fact_caches() == 1


def test_sec_13d_discovery_reads_filer_index_and_document_subject(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={
            "events": settings.events.model_copy(
                update={"sec_forms_enabled": True, "sec_forms_backfill_start": date(2009, 1, 1)}
            )
        }
    )
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    accession = "0000950123-09-012345"
    row = UnstampedFiling("0000222222", "Activist", "SC 13D", accession, date(2009, 5, 11))
    other = UnstampedFiling(
        "0000222222", "Activist", "SC 13DX", "0000950123-09-012346", date(2009, 5, 11)
    )
    monkeypatch.setattr(
        source, "_rows", lambda *_args: iter([((2009, 2), row), ((2009, 2), other)])
    )
    stamp = SubmissionRecord(accession, "SC 13D", "", False, CLOCK, filing_date=row.filed_on)
    monkeypatch.setattr(source, "_sec_stamped", lambda *_args: stamp)
    monkeypatch.setattr(
        edgar_raw,
        "filing_sgml_header",
        lambda *_args, **_kwargs: (
            FIXTURES / "sec_forms/sgml_header_sc13d_unstructured.txt"
        ).read_text(),
    )
    filings = source.sec_forms_13d()
    assert len(filings) == 1
    assert filings[0].subject_ciks == ("0000111111",)
    assert filings[0].filer_ciks == ("0000222222", "0000333333")


def test_sec_form4_accession_fetches_one_recorded_xml(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    accession = "0000320193-26-000123"
    stamp = SubmissionRecord(
        accession, "4", "form4.xml", False, CLOCK, filing_date=date(2026, 9, 24)
    )
    monkeypatch.setattr(source, "_sec_stamped", lambda *_args: stamp)
    fetched: list[str] = []

    def xml(*_args: object, **_kwargs: object) -> str:
        fetched.append(accession)
        return (FIXTURES / "sec_forms/form4_purchase_gift_indirect.xml").read_text()

    monkeypatch.setattr(edgar_raw, "filing_xml", xml)
    filing = source.sec_form4_accession("0000777777", accession, date(2026, 9, 24))
    assert filing is not None and filing.transactions
    assert fetched == [accession]


def test_fetch_filing_xml_returns_the_exact_bytes_url_and_utc_fetch_time(
    tmp_path: Path,
) -> None:
    """T348: the kept body is the response's bytes, not re-encoded text."""
    body = (FIXTURES / "sec_forms/form4_purchase_gift_indirect.xml").read_bytes() + b"\r\n"
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=body)

    before = datetime.now(UTC)
    fetched = edgar_raw.fetch_filing_xml(
        "320193",
        "0000320193-26-000123",
        "form4.xml",
        settings=edgar_settings(tmp_path),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert fetched.body == body
    assert fetched.text == body.decode()
    assert (
        fetched.url
        == seen[0]
        == ("https://www.sec.gov/Archives/edgar/data/320193/000032019326000123/form4.xml")
    )
    assert fetched.fetched_at.tzinfo is UTC and fetched.fetched_at >= before
    with pytest.raises(edgar_raw.InvalidFilingReferenceError):
        edgar_raw.fetch_filing_xml("320193", "0000320193-26-000123", "form4.htm")


def _form4_source(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[EdgarFilingSource, str]:
    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    accession = "0000320193-26-000123"
    stamp = SubmissionRecord(
        accession, "4", "form4.xml", False, CLOCK, filing_date=date(2026, 9, 24)
    )
    monkeypatch.setattr(source, "_sec_stamped", lambda *_args: stamp)
    return source, accession


def test_sec_form4_keeper_gets_the_raw_body_before_it_is_parsed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2714 item 1: with a keeper set, the fetched bytes reach it before the parse;
    with none set, the fetch is today's `filing_xml` call."""
    source, accession = _form4_source(monkeypatch, tmp_path)
    body = (FIXTURES / "sec_forms/form4_purchase_gift_indirect.xml").read_bytes()
    order: list[str] = []
    fetched = edgar_raw.FetchedXml("https://www.sec.gov/x/form4.xml", body, body.decode(), CLOCK)
    monkeypatch.setattr(edgar_raw, "fetch_filing_xml", lambda *_a, **_k: fetched)
    monkeypatch.setattr(
        edgar_raw, "filing_xml", lambda *_a, **_k: pytest.fail("a kept fetch used filing_xml")
    )
    real_parse = edgar_source_module.parse_form4

    def parse(text: str) -> Any:
        order.append("parse")
        return real_parse(text)

    monkeypatch.setattr(edgar_source_module, "parse_form4", parse)
    source.form4_xml_keeper = lambda got, item: order.append(f"keep {got} {len(item.body)}")
    filing = source.sec_form4_accession("0000777777", accession, date(2026, 9, 24))
    assert filing is not None and filing.transactions
    assert order == [f"keep {accession} {len(body)}", "parse"]


def test_sec_form4_failed_keep_raises_and_parses_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A refused archive write fails the run: it is never a skipped filing."""
    source, accession = _form4_source(monkeypatch, tmp_path)
    body = (FIXTURES / "sec_forms/form4_purchase_gift_indirect.xml").read_bytes()
    fetched = edgar_raw.FetchedXml("https://www.sec.gov/x/form4.xml", body, body.decode(), CLOCK)
    monkeypatch.setattr(edgar_raw, "fetch_filing_xml", lambda *_a, **_k: fetched)
    monkeypatch.setattr(
        edgar_source_module, "parse_form4", lambda _t: pytest.fail("parsed before keeping")
    )

    def refuse(_accession: str, _fetched: edgar_raw.FetchedXml) -> None:
        raise RuntimeError("archive write refused: below the floor")

    source.form4_xml_keeper = refuse
    with pytest.raises(RuntimeError, match="below the floor"):
        source.sec_form4_accession("0000777777", accession, date(2026, 9, 24))
    assert not source.sec_forms_counts.get("fetch_failed")


def test_sec_forms_disabled_never_discovers_or_fetches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    monkeypatch.setattr(
        source, "_rows", lambda *_args: pytest.fail("disabled discovery fetched index")
    )
    monkeypatch.setattr(
        source, "_sec_stamped", lambda *_args: pytest.fail("disabled XML fetched stamp")
    )
    assert source.sec_forms_13d() == []
    assert source.sec_form4_accession(APPLE, "0000320193-26-000123", date(2026, 9, 24)) is None


def test_sec_form_exclusions_count_each_accession_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    accession = "0000320193-26-000123"
    filed = date(2026, 9, 24)
    monkeypatch.setattr(source, "sec_form_stamp", lambda *_args: None)
    assert source.sec_form4_accession(APPLE, accession, filed) is None
    assert source.sec_form4_accession(APPLE, accession, filed) is None
    assert source.sec_forms_counts["unstamped"] == 1
    future = SubmissionRecord(
        accession, "4", "form4.xml", False, CLOCK + timedelta(hours=1), filing_date=filed
    )
    monkeypatch.setattr(source, "sec_form_stamp", lambda *_args: future)
    assert source.sec_form4_accession(APPLE, accession, filed) is None
    assert source.sec_forms_counts["not_yet_known"] == 1


def test_sec_schedule13d_uses_root_xml_and_caches_parties(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    accession = "0000950123-24-000001"
    row = UnstampedFiling(
        "0000444444", "Reporting person", "SCHEDULE 13D", accession, date(2024, 12, 3)
    )
    stamp = SubmissionRecord(
        accession, row.form, "xslS13D/primary.xml", False, CLOCK, filing_date=row.filed_on
    )
    monkeypatch.setattr(source, "_rows", lambda *_args: iter([((2024, 4), row)]))
    monkeypatch.setattr(source, "_sec_stamped", lambda *_args: stamp)
    filenames: list[str] = []

    def xml(_cik: str, _accession: str, filename: str, **_kwargs: object) -> str:
        filenames.append(filename)
        return (FIXTURES / "sec_forms/schedule13d_structured.xml").read_text()

    monkeypatch.setattr(edgar_raw, "filing_xml", xml)
    filings = source.sec_forms_13d()
    assert filings[0].subject_ciks == ("0000555555",)
    assert filings[0].filer_ciks == ("0000444444", "0000666666")
    assert filenames == ["primary.xml"]
    assert source.sec_forms_13d() == filings
    assert filenames == ["primary.xml"]


def test_sec_form4_missing_xml_retries_without_identity_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    accession = "0000320193-26-000123"
    stamp = SubmissionRecord(accession, "4", "doc.htm", False, CLOCK, filing_date=date(2026, 9, 24))
    monkeypatch.setattr(source, "_sec_stamped", lambda *_args: stamp)
    monkeypatch.setattr(edgar_raw, "filing_index", lambda *_args, **_kwargs: [])
    assert source.sec_form4_accession(APPLE, accession, date(2026, 9, 24)) is None
    assert source.sec_forms_counts["fetch_failed"] == 1
    assert not source._sec_identity_missing(accession)


def test_sec_form_clock_suspect_and_missing_identity_are_excluded_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    accession = "0000320193-26-000123"
    filed = date(2026, 9, 23)
    suspect = SubmissionRecord(accession, "4", "form4.xml", False, CLOCK, filing_date=filed)
    monkeypatch.setattr(source, "sec_form_stamp", lambda *_args: suspect)
    assert source.sec_form4_accession(APPLE, accession, filed) is None
    assert source.sec_form4_accession(APPLE, accession, filed) is None
    assert source.sec_forms_counts["clock_suspect"] == 1

    monkeypatch.setattr(source, "_sec_stamped", lambda *_args: suspect)
    monkeypatch.setattr(
        edgar_raw,
        "filing_xml",
        lambda *_args, **_kwargs: (
            FIXTURES / "sec_forms/form4_purchase_gift_indirect.xml"
        ).read_text(),
    )
    assert source.sec_form4_accession(APPLE, accession, filed) is None
    assert source.sec_form4_accession(APPLE, accession, filed) is None
    assert source.sec_forms_counts["issuer_mismatch"] == 1
    assert not source._sec_identity_missing(accession)
    monkeypatch.setattr(
        edgar_raw,
        "filing_xml",
        lambda *_args, **_kwargs: (FIXTURES / "sec_forms/schedule13d_structured.xml").read_text(),
    )
    assert source.sec_form4_accession(APPLE, accession, filed) is None
    assert source.sec_form4_accession(APPLE, accession, filed) is None
    assert source.sec_forms_counts["identity_missing"] == 1


def test_sec_13d_truncated_header_retries_larger_cap_then_keeps_failure_retryable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={
            "events": settings.events.model_copy(
                update={"sec_forms_enabled": True, "sec_forms_backfill_start": date(2009, 1, 1)}
            )
        }
    )
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    accession = "0000950123-09-012345"
    row = UnstampedFiling("0000222222", "Activist", "SC 13D", accession, date(2009, 5, 11))
    stamp = SubmissionRecord(accession, row.form, "", False, CLOCK, filing_date=row.filed_on)
    monkeypatch.setattr(source, "_rows", lambda *_args: iter([((2009, 2), row)]))
    monkeypatch.setattr(source, "_sec_stamped", lambda *_args: stamp)
    recorded = (FIXTURES / "sec_forms/sgml_header_sc13d_unstructured.txt").read_text()
    sizes: list[int] = []

    def header(_cik: str, _accession: str, *, header_bytes: int, **_kwargs: object) -> str:
        sizes.append(header_bytes)
        return recorded[:100] if len(sizes) == 1 else recorded

    monkeypatch.setattr(edgar_raw, "filing_sgml_header", header)
    assert source.sec_forms_13d()[0].subject_ciks == ("0000111111",)
    assert sizes == [settings.edgar.header_bytes, settings.edgar.stamp_header_bytes]

    source2 = EdgarFilingSource(
        settings.model_copy(
            update={
                "edgar": settings.edgar.model_copy(update={"cache_dir": str(tmp_path / "second")})
            }
        ),
        clock=lambda: CLOCK,
    )
    monkeypatch.setattr(source2, "_rows", lambda *_args: iter([((2009, 2), row)]))
    monkeypatch.setattr(source2, "_sec_stamped", lambda *_args: stamp)
    monkeypatch.setattr(edgar_raw, "filing_sgml_header", lambda *_args, **_kwargs: recorded[:100])
    assert source2.sec_forms_13d() == []
    assert source2.sec_forms_counts["fetch_failed"] == 1
    assert not source2._sec_identity_missing(accession)


def test_sec_13d_filters_recorded_subject_before_stamp_and_reuses_header(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={
            "events": settings.events.model_copy(
                update={"sec_forms_enabled": True, "sec_forms_backfill_start": date(2009, 1, 1)}
            )
        }
    )
    accession = "0000950123-09-012345"
    row = UnstampedFiling("0000222222", "Activist", "SC 13D", accession, date(2009, 5, 11))
    header = (FIXTURES / "sec_forms/sgml_header_sc13d_unstructured.txt").read_text()
    requests: list[httpx.Request] = []

    def response(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(206, text=header)

    source = EdgarFilingSource(
        settings, client=httpx.Client(transport=httpx.MockTransport(response)), clock=lambda: CLOCK
    )
    monkeypatch.setattr(source, "_rows", lambda *_: iter([((2009, 2), row)]))
    monkeypatch.setattr(source, "_sec_stamped", lambda *_: pytest.fail("non-subject stamped"))
    assert source.sec_forms_13d(frozenset({"0000999999"})) == []
    assert len(requests) == 1
    assert source.sec_forms_requests["headers"] == 1
    assert source.sec_forms_requests["submissions"] == 0
    assert source.sec_forms_13d(frozenset({"0000999999"})) == []
    assert len(requests) == 1
    stamp = SubmissionRecord(accession, row.form, "", False, CLOCK, filing_date=row.filed_on)
    monkeypatch.setattr(source, "_sec_stamped", lambda *_: stamp)
    assert source.sec_forms_13d(frozenset({"0000111111"}))[0].subject_ciks == ("0000111111",)
    assert len(requests) == 1


def test_sec_13d_backfill_start_skips_old_index_row_before_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    row = UnstampedFiling(
        "0000222222", "Activist", "SC 13D", "0000950123-09-012345", date(2009, 5, 11)
    )
    monkeypatch.setattr(source, "_rows", lambda *_: iter([((2009, 2), row)]))
    monkeypatch.setattr(source, "_sec_stamped", lambda *_: pytest.fail("old filing stamped"))
    assert source.sec_forms_13d(frozenset({"0000111111"})) == []
    assert source.sec_forms_requests["total"] == 0


def test_sec_13d_request_counter_includes_retry_backoff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = edgar_settings(tmp_path, retry_backoff_seconds=0.001)
    settings = settings.model_copy(
        update={
            "events": settings.events.model_copy(
                update={"sec_forms_enabled": True, "sec_forms_backfill_start": date(2009, 1, 1)}
            )
        }
    )
    accession = "0000950123-09-012345"
    row = UnstampedFiling("0000222222", "Activist", "SC 13D", accession, date(2009, 5, 11))
    header = (FIXTURES / "sec_forms/sgml_header_sc13d_unstructured.txt").read_text()
    attempts = 0

    def response(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503) if attempts == 1 else httpx.Response(206, text=header)

    source = EdgarFilingSource(
        settings, client=httpx.Client(transport=httpx.MockTransport(response)), clock=lambda: CLOCK
    )
    monkeypatch.setattr(source, "_rows", lambda *_: iter([((2009, 2), row)]))
    assert source.sec_forms_13d(frozenset({"0000999999"})) == []
    assert source.sec_forms_requests["total"] == 2
    assert source.sec_forms_requests["headers"] == 2
    assert source.sec_forms_requests["retries_backoffs"] == 1
    source._sec_forms_request_active = True
    source._count(httpx.Request("GET", "https://data.sec.gov/submissions/CIK0000222222.json"))
    source._count(
        httpx.Request("GET", "https://data.sec.gov/submissions/CIK0000222222-submissions-001.json")
    )
    source._sec_forms_request_active = False
    assert source.sec_forms_requests["submissions"] == 1
    assert source.sec_forms_requests["submissions_pages"] == 1
    for n in range(9):
        source._sec_header("0000222222", f"0000950123-09-{n:06d}", settings.edgar.header_bytes)
    assert len(source._sec_header_text) == 8


CLOCK = datetime(2026, 9, 25, tzinfo=UTC)
APPLE, ALPHABET, KLX = "0000320193", "0001652044", "0001738827"
KLX_25NSE = "0001354457-26-000904"
MISSING = "0000320193-26-999999"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/"
BULK_URL = "https://www.sec.gov/Archives/edgar/daily-index/bulkdata/submissions.zip"


def _synthetic(*lines: str) -> str:
    return index_header() + "".join(lines)


KLX_LINE = index_line(
    "25-NSE", "KLX Energy Services Holdings, Inc.", 1738827, "2026-09-24", KLX_25NSE
)
EXCHANGE_LINE = index_line("25-NSE", "Nasdaq Stock Market LLC", 1354457, "2026-09-24", KLX_25NSE)
MISSING_LINE = index_line("8-K", "Apple Inc.", 320193, "2026-09-24", MISSING)


KLX_AT = "2026-09-24T14:08:40"


def _payload(cik: int, *filings: tuple[str, str, str]) -> dict[str, object]:
    """A synthetic submissions payload: (accession, form, acceptance in UTC)."""
    accessions, forms, stamps = zip(*filings, strict=True)
    columns = {
        "accessionNumber": list(accessions),
        "form": list(forms),
        "primaryDocument": ["doc.htm"] * len(filings),
        "isInlineXBRL": [0] * len(filings),
        "acceptanceDateTime": [f"{at}.000Z" for at in stamps],
    }
    return {"cik": str(cik), "name": "Synthetic", "filings": {"recent": columns}}


def _router(
    last: tuple[int, int] = (2026, 3), overrides: dict[tuple[int, int], str | int] | None = None
) -> EdgarRouter:
    router = EdgarRouter()
    quarters = [(y, q) for y in range(2024, last[0] + 1) for q in range(1, 5) if (y, q) <= last]
    bodies: dict[tuple[int, int], str | int] = {q: index_header() for q in quarters}
    bodies[(2024, 1)] = (FIXTURES / "filing_index_2024_qtr1.txt").read_text()
    bodies[(2026, 3)] = _synthetic(KLX_LINE, EXCHANGE_LINE, MISSING_LINE)
    bodies.update(overrides or {})
    for (year, qtr), body in bodies.items():
        router.add_index(year, qtr, body)
    return router


def _source(settings: Settings, router: EdgarRouter, clock: datetime = CLOCK) -> EdgarFilingSource:
    return EdgarFilingSource(settings, client=router.client(), clock=lambda: clock)


def _recorded_acceptance() -> dict[str, datetime]:
    return acceptance_times(*(load(name) for files in SUBMISSIONS.values() for name in files))


def _submission_urls(router: EdgarRouter) -> list[str]:
    return [u.removeprefix(SUBMISSIONS_URL) for u in router.urls if u.startswith(SUBMISSIONS_URL)]


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return edgar_settings(tmp_path / "cache")


# --- what is kept and how it is stamped -------------------------------------


def test_rows_carry_the_recorded_acceptance_instant_never_the_filing_date(
    settings: Settings,
) -> None:
    entries = _source(settings, _router()).filing_index()
    recorded = _recorded_acceptance()
    assert entries and all(e.accepted_at == recorded[e.accession] for e in entries)
    assert all(e.accepted_at.tzinfo is UTC for e in entries)
    # Apple's 10-Q, accepted 18:03 ET on 2024-02-01, is indexed as filed 2024-02-02.
    [ten_q] = [e for e in entries if e.accession == "0000320193-24-000006"]
    assert ten_q.accepted_at == datetime(2024, 2, 1, 23, 3, 38, tzinfo=UTC)
    [klx] = [e for e in entries if e.accession == KLX_25NSE]
    assert (klx.cik, klx.form) == (KLX, "25-NSE")
    assert klx.accepted_at == datetime(2026, 9, 24, 14, 8, 40, tzinfo=UTC)


def test_reduce_submissions_skips_a_blank_acceptance_instead_of_raising() -> None:
    # #1138, same bug class as #1055: since #1133 a blank `acceptanceDateTime`
    # leaves its accession out of `acceptance_times`'s result, so the dict
    # comprehension in `reduce_submissions` that indexed `times[accession]`
    # for every accession raised `KeyError`, aborting the whole payload's
    # reduce. The blank accession should simply stay out of `records`,
    # leaving the other accession's record intact.
    payload = _payload(
        int(APPLE),
        ("0000320193-26-000001", "10-Q", KLX_AT),
        ("0000320193-26-000002", "8-K", KLX_AT),
    )
    columns = payload["filings"]["recent"]
    columns["acceptanceDateTime"] = ["", columns["acceptanceDateTime"][1]]

    records, pages = reduce_submissions(payload)

    assert "0000320193-26-000001" not in records
    assert "0000320193-26-000002" in records
    assert pages == []


def test_only_issuer_ciks_are_kept_with_all_their_forms(settings: Settings) -> None:
    source = _source(settings, _router())
    entries = source.filing_index()
    assert {e.cik for e in entries} == {APPLE, ALPHABET, KLX}
    assert {"3", "4", "144", "13F-HR", "SC 13G/A"} <= {e.form for e in entries}
    # 24X National Exchange (Form 1), AC Partners (1-A) and the exchange CIK
    # whose only row is its copy of the KLX 25-NSE.
    assert source.skipped_filers == 3
    assert [e.cik for e in entries if e.accession == KLX_25NSE] == [KLX]


def test_the_exchange_copy_is_dropped_even_when_the_exchange_is_an_issuer(
    settings: Settings,
) -> None:
    """A synthetic 10-K makes the exchange CIK an issuer; its own copy of the
    25-NSE it filed for KLX is still dropped, and KLX keeps the filing."""
    ten_k = "0001354457-24-000100"
    exchange_10k = index_line("10-K", "Nasdaq Stock Market LLC", 1354457, "2024-02-20", ten_k)
    recorded = (FIXTURES / "filing_index_2024_qtr1.txt").read_text()
    router = _router(overrides={(2024, 1): recorded + exchange_10k})
    router.add(
        f"{SUBMISSIONS_URL}CIK0001354457.json",
        _payload(1354457, (ten_k, "10-K", "2024-02-20T21:00:00"), (KLX_25NSE, "25-NSE", KLX_AT)),
    )
    entries = _source(settings, router).filing_index()
    assert [(e.cik, e.form) for e in entries if e.cik == "0001354457"] == [("0001354457", "10-K")]
    assert [e.cik for e in entries if e.accession == KLX_25NSE] == [KLX]


def test_an_accession_absent_from_the_submissions_is_reported_and_nowhere_else(
    settings: Settings,
) -> None:
    router = _router()
    source = _source(settings, router)
    entries = source.filing_index()
    assert MISSING not in {e.accession for e in entries}
    assert [(u.cik, u.accession, u.form) for u in source.unstamped_filings] == [
        (APPLE, MISSING, "8-K")
    ]
    # Apple's older page is read looking for it; Alphabet's is never needed.
    assert sorted(_submission_urls(router)) == [
        "CIK0000320193-submissions-001.json",
        "CIK0000320193.json",
        "CIK0001652044.json",
        "CIK0001738827.json",
    ]


def test_since_filters_the_result_but_not_the_fetched_urls(tmp_path: Path) -> None:
    since = datetime(2024, 2, 1, tzinfo=UTC)
    full_router, since_router = _router(), _router()
    full = _source(edgar_settings(tmp_path / "a"), full_router).filing_index()
    after = _source(edgar_settings(tmp_path / "b"), since_router).filing_index(since)
    assert after == [e for e in full if e.accepted_at >= since] and len(after) < len(full)
    assert since_router.urls == full_router.urls


def test_requests_counts_every_http_request(settings: Settings) -> None:
    router = _router()
    source = _source(settings, router)
    source.filing_index()
    source.companies_snapshot()
    assert source.requests == len(router.urls) > 0


# --- caching -------------------------------------------------------------------


def _cached_quarters(settings: Settings) -> set[str]:
    return {
        p.name.removesuffix(".idx.gz") for p in (Path(settings.edgar.cache_dir) / "index").iterdir()
    }


def test_filing_index_scans_once_per_source_and_returns_independent_lists(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source(settings, _router())
    original_rows = source._rows
    walks = 0

    def counted_rows(*args: Any, **kwargs: Any) -> Any:
        nonlocal walks
        walks += 1
        return original_rows(*args, **kwargs)

    monkeypatch.setattr(source, "_rows", counted_rows)
    first = source.filing_index()
    unstamped = list(source.unstamped_filings)
    assert walks == 2

    second = source.filing_index()
    assert second == first and second is not first
    assert walks == 2
    assert source.unstamped_filings == unstamped
    second.clear()
    assert source.filing_index() == first

    since = datetime(2024, 2, 1, tzinfo=UTC)
    assert source.filing_index(since) == [e for e in first if e.accepted_at >= since]
    assert walks == 2
    assert source.unstamped_filings == unstamped

    since_first = _source(edgar_settings(Path(settings.edgar.cache_dir) / "since"), _router())
    assert since_first.filing_index(since) == [e for e in first if e.accepted_at >= since]
    assert since_first.filing_index() == first

    other = _source(settings, _router())
    other_rows = other._rows
    other_walks = 0

    def counted_other(*args: Any, **kwargs: Any) -> Any:
        nonlocal other_walks
        other_walks += 1
        return other_rows(*args, **kwargs)

    monkeypatch.setattr(other, "_rows", counted_other)
    assert other.filing_index() == first
    assert other_walks == 2


# --- #2616: memory over a long history ---------------------------------------

_MANY_CIKS = 30


def _synthetic_history(settings: Settings) -> list[FilingIndexEntry]:
    """Cache a 2024 Q1 to 2026 Q3 index of `_MANY_CIKS` issuers, three filings
    each a quarter, and every one already stamped, so `filing_index` reads
    the cache only. Returns the entries it must give, sorted as it sorts."""
    cache = Path(settings.edgar.cache_dir)
    quarters = [(y, q) for y in (2024, 2025, 2026) for q in (1, 2, 3, 4) if (y, q) <= (2026, 3)]
    stamps: dict[str, dict[str, list[object]]] = {}
    expected: list[FilingIndexEntry] = []
    for year, qtr in quarters:
        lines = []
        for n in range(1, _MANY_CIKS + 1):
            cik = f"{n:010d}"
            for k, form in enumerate(("10-Q", "8-K", "4")):
                accession = f"{n:010d}-{year % 100:02d}-{qtr * 10 + k:06d}"
                filed = date(year, qtr * 3 - 2, 10 + k)
                lines.append(index_line(form, f"Issuer {n} Inc", n, filed.isoformat(), accession))
                at = datetime(filed.year, filed.month, filed.day, 15, tzinfo=UTC)
                stamps.setdefault(cik, {})[accession] = [form, "d.htm", False, at.isoformat(), ""]
                expected.append(FilingIndexEntry(cik, f"Issuer {n} Inc", form, accession, at))
        path = cache / "index" / f"{year}-QTR{qtr}.idx.gz"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(_synthetic(*lines).encode("utf-8"), mtime=0))
    for cik, records in stamps.items():
        path = cache / "stamps" / "v1" / f"{cik}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "layout": STAMPS_LAYOUT,
            "cik": cik,
            "items_refreshed": True,
            "records": records,
        }
        path.write_text(json.dumps(payload))
    return sorted(expected, key=lambda e: (e.accepted_at, e.accession, e.cik))


class _TrackedStamps(dict[str, SubmissionRecord]):
    """A loaded stamps dict that `weakref.finalize` can watch."""


def test_filing_index_holds_one_ciks_stamps_at_a_time_not_every_ciks(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2616: every issuer's full-history stamps were loaded at once, beside
    every kept row, so the peak grew with the history (13 GB on the real
    cache). With nothing to stamp, a CIK's stamps are read, used and dropped
    before the next CIK's are read."""
    import weakref

    expected = _synthetic_history(settings)
    router = EdgarRouter()
    source = _source(settings, router)
    original = source._load_stamps
    alive = most = 0

    def dropped() -> None:
        nonlocal alive
        alive -= 1

    def tracked(cik: str) -> dict[str, SubmissionRecord]:
        nonlocal alive, most
        loaded = _TrackedStamps(original(cik))
        weakref.finalize(loaded, dropped)
        alive += 1
        most = max(most, alive)
        return loaded

    monkeypatch.setattr(source, "_load_stamps", tracked)
    assert source.filing_index() == expected
    assert router.urls == []
    assert most <= 2  # the CIK being read, and the one just used


def test_filing_index_entries_share_one_string_per_cik_name_and_form(
    settings: Settings,
) -> None:
    """#2616: each index row carried its own copy of its CIK, company name and
    form; the kept entries now share one string object per distinct value,
    so what the source keeps for its lifetime is one accession and one
    stamp per filing."""
    expected = _synthetic_history(settings)
    entries = _source(settings, EdgarRouter()).filing_index()
    assert entries == expected
    for field in ("cik", "company_name", "form"):
        values = {getattr(e, field) for e in entries}
        assert len({id(getattr(e, field)) for e in entries}) == len(values), field


def test_a_quarter_is_cached_only_once_settled_and_the_open_quarter_may_404(
    settings: Settings,
) -> None:
    later = datetime(2026, 10, 2, tzinfo=UTC)  # Q3 ended 2026-10-01 ET, settles 2026-10-04
    router = _router(last=(2026, 4), overrides={(2026, 4): 404})
    entries = _source(settings, router, clock=later).filing_index()
    assert KLX_25NSE in {e.accession for e in entries}
    cached = _cached_quarters(settings)
    assert "2026-QTR2" in cached and "2026-QTR3" not in cached and "2026-QTR4" not in cached
    assert len(cached) == 10


def test_a_404_for_a_closed_quarter_raises(settings: Settings) -> None:
    with pytest.raises(httpx.HTTPStatusError):
        _source(settings, _router(overrides={(2025, 2): 404})).filing_index()


def test_a_new_instance_fetches_the_unsettled_quarter_but_a_second_call_does_not(
    settings: Settings,
) -> None:
    first = _source(settings, _router()).filing_index()
    again_router = _router()
    source = _source(settings, again_router)
    assert source.filing_index() == first
    assert again_router.index_urls() == [
        "https://www.sec.gov/Archives/edgar/full-index/2026/QTR3/form.idx"
    ]
    # Only Apple still has an accession to stamp (its quarter is not settled).
    assert _submission_urls(again_router) == [
        "CIK0000320193.json",
        "CIK0000320193-submissions-001.json",
    ]
    # The same instance keeps the full index, including the open quarter.
    before = len(again_router.urls)
    assert source.filing_index() == first
    assert again_router.urls[before:] == []


def test_an_accession_missing_after_its_quarter_settled_is_cached_as_unstampable(
    settings: Settings,
) -> None:
    settled = {(2025, 1): _synthetic(MISSING_LINE), (2026, 3): _synthetic(KLX_LINE)}
    first = _source(settings, _router(overrides=settled))
    first.filing_index()
    assert [u.accession for u in first.unstamped_filings] == [MISSING]
    router = _router(overrides=settled)
    again = _source(settings, router)
    again.filing_index()
    assert [u.accession for u in again.unstamped_filings] == [MISSING]
    assert _submission_urls(router) == []


#: 2026 Q3 ends 2026-10-01 ET and settles three days later, 2026-10-04 ET.
_Q3_SETTLED = datetime(2026, 10, 10, tzinfo=UTC)
_MISSING_AT = datetime(2026, 9, 24, 20, tzinfo=UTC)


def _late_router(*, stamped: bool) -> EdgarRouter:
    """`_router` through 2026 Q4 (still open, 404); with `stamped`, Apple's
    submissions list `MISSING` with its acceptance, as SEC serves it late."""
    router = _router(last=(2026, 4), overrides={(2026, 4): 404})
    if stamped:
        payload = load(SUBMISSIONS[APPLE][0])
        recent = payload["filings"]["recent"]
        for column, values in recent.items():
            values.insert(0, values[0])
            if column == "accessionNumber":
                values[0] = MISSING
            elif column == "form":
                values[0] = "8-K"
            elif column == "acceptanceDateTime":
                values[0] = _MISSING_AT.strftime("%Y-%m-%dT%H:%M:%S.000Z")
            elif column == "filingDate":
                values[0] = "2026-09-24"
        router.add(f"{SUBMISSIONS_URL}CIK{APPLE}.json", payload)
    return router


def test_a_stamp_that_arrives_inside_the_retry_window_after_settle_is_kept(
    tmp_path: Path,
) -> None:
    """#2865: a fetch after the quarter settled that lacks the accession does
    not end the asking while `edgar.unstampable_retry_days` runs, so a stamp
    SEC serves later is kept at its acceptance."""
    cache = tmp_path / "cache"
    first = _source(edgar_settings(cache), _late_router(stamped=False), clock=_Q3_SETTLED)
    assert MISSING not in {e.accession for e in first.filing_index()}
    assert [u.accession for u in first.unstamped_filings] == [MISSING]
    router = _late_router(stamped=True)
    later = _source(edgar_settings(cache), router, clock=_Q3_SETTLED + timedelta(days=10))
    entries = {e.accession: e for e in later.filing_index()}
    assert f"CIK{APPLE}.json" in _submission_urls(router)
    assert entries[MISSING].accepted_at == _MISSING_AT
    assert later.unstamped_filings == []


def test_an_accession_still_missing_past_the_retry_window_is_cached_unstampable(
    tmp_path: Path,
) -> None:
    """#2865: once a fetch made `edgar.unstampable_retry_days` after the settle
    still lacks the accession, it is cached as unstampable and never asked again."""
    settings = edgar_settings(tmp_path / "cache")
    window = timedelta(days=settings.edgar.unstampable_retry_days)
    settle = datetime(2026, 10, 4, tzinfo=edgar_source_module._EASTERN)
    inside = _source(settings, _late_router(stamped=False), clock=settle + window - timedelta(1))
    inside.filing_index()
    past = _source(settings, _late_router(stamped=False), clock=settle + window)
    past.filing_index()
    assert [u.accession for u in past.unstamped_filings] == [MISSING]
    router = _late_router(stamped=True)
    again = _source(settings, router, clock=settle + window + timedelta(days=1))
    assert MISSING not in {e.accession for e in again.filing_index()}
    assert [u.accession for u in again.unstamped_filings] == [MISSING]
    assert f"CIK{APPLE}.json" not in _submission_urls(router)


def test_a_truncated_cache_file_is_not_served(settings: Settings) -> None:
    first = _source(settings, _router()).filing_index()
    cache = Path(settings.edgar.cache_dir)
    index = cache / "index" / "2024-QTR1.idx.gz"
    index.write_bytes(index.read_bytes()[:100])
    [stamps] = (cache / "stamps").glob(f"*/{ALPHABET}.json")
    stamps.write_bytes(stamps.read_bytes()[:100])
    router = _router()
    assert _source(settings, router).filing_index() == first
    assert "https://www.sec.gov/Archives/edgar/full-index/2024/QTR1/form.idx" in router.urls
    assert "CIK0001652044.json" in _submission_urls(router)
    assert gzip.decompress(index.read_bytes())  # re-cached whole


# --- the bulk path -------------------------------------------------------------


def _moved_early(name: str) -> bytes:
    """Submissions fixture `name` with every `acceptanceDateTime` moved 5 h
    earlier, the shape #1382 found in SEC's bulk `submissions.zip`."""
    payload = load(name)
    recent = payload["filings"]["recent"] if "filings" in payload else payload
    recent["acceptanceDateTime"] = [
        (datetime.fromisoformat(at.replace("Z", "+00:00")) - timedelta(hours=5))
        .isoformat()
        .replace("+00:00", ".000Z")
        for at in recent["acceptanceDateTime"]
    ]
    return json.dumps(payload).encode("utf-8")


def test_a_moved_bulk_zip_never_writes_a_stamp_by_default(tmp_path: Path) -> None:
    """#1382 guard: SEC's `submissions.zip` serves `acceptanceDateTime` moved
    by New York's UTC offset (early for many CIKs, a look-ahead). With
    `edgar.bulk_stamps_enabled` at its default (`false`), more pending CIKs
    than `edgar.bulk_stamp_threshold_ciks` are still stamped per CIK from the
    API: the zip is not even downloaded, and every stamp equals the per-CIK
    one, never the zip's early value."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bulk:
        for cik in (APPLE, ALPHABET):
            for number, name in enumerate(SUBMISSIONS[cik]):
                member = f"CIK{cik}.json" if number == 0 else f"CIK{cik}-submissions-001.json"
                bulk.writestr(member, _moved_early(name))
    router = _router()
    router.add(BULK_URL, buffer.getvalue())
    settings = edgar_settings(tmp_path / "cache", bulk_stamp_threshold_ciks=2)
    assert settings.edgar.bulk_stamps_enabled is False
    source = _source(settings, router)
    entries = source.filing_index()
    assert BULK_URL not in router.urls
    assert entries == _source(edgar_settings(tmp_path / "per-cik"), _router()).filing_index()
    recorded = _recorded_acceptance()
    assert entries and all(e.accepted_at == recorded[e.accession] for e in entries)


def test_the_bulk_zip_stamps_and_the_per_cik_top_up_follows(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bulk:  # built before KLX's latest filings
        for cik in (APPLE, ALPHABET):
            main, page = SUBMISSIONS[cik]
            bulk.write(FIXTURES / main, f"CIK{cik}.json")
            bulk.write(FIXTURES / page, f"CIK{cik}-submissions-001.json")
    router = _router()
    router.add(BULK_URL, buffer.getvalue())
    settings = edgar_settings(
        tmp_path / "cache", bulk_stamp_threshold_ciks=2, bulk_stamps_enabled=True
    )
    source = _source(settings, router)
    entries = source.filing_index()
    assert entries == _source(edgar_settings(tmp_path / "per-cik"), _router()).filing_index()
    assert router.urls.index(BULK_URL) < len(router.urls) - 3
    # KLX is not in the zip, Apple's 8-K is in neither: both topped up per CIK.
    assert sorted(_submission_urls(router)) == [
        "CIK0000320193-submissions-001.json",
        "CIK0000320193.json",
        "CIK0001738827.json",
    ]
    assert [u.accession for u in source.unstamped_filings] == [MISSING]


def test_an_empty_submissions_api_payload_leaves_rows_unstamped_not_failed(
    tmp_path: Path,
) -> None:
    """#576: the per-CIK submissions API answering 200 `{}` (a CIK payload or
    an older page) lists nothing: the run goes on, the rows it would have
    stamped are excluded and reported as unstamped, and nothing is cached as
    unstampable, so a later run that gets the real payload stamps them."""
    settings = edgar_settings(tmp_path / "cache")
    router = _router()
    router.add(f"{SUBMISSIONS_URL}CIK{ALPHABET}.json", {})
    router.add(f"{SUBMISSIONS_URL}CIK{APPLE}-submissions-001.json", {})
    source = _source(settings, router)
    entries = source.filing_index()
    full = _source(edgar_settings(tmp_path / "per-cik"), _router()).filing_index()
    assert source.submissions_api_empty == 2
    assert entries == [e for e in entries if e in full]
    assert not any(e.cik == ALPHABET for e in entries)
    unstamped = {u.accession for u in source.unstamped_filings}
    assert {e.accession for e in full if e.cik == ALPHABET} <= unstamped
    assert {e.accession for e in full} - {e.accession for e in entries} <= unstamped
    later = _source(settings, _router())
    assert later.filing_index() == full
    assert later.submissions_api_empty == 0


def test_an_empty_bulk_submissions_member_falls_back_to_the_api(tmp_path: Path) -> None:
    """#566 sweep: an empty `{}` CIK member or older page in `submissions.zip`
    is treated as absent, so the CIK is stamped per CIK, never left
    unstamped or failing the source."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bulk:
        bulk.write(FIXTURES / SUBMISSIONS[APPLE][0], f"CIK{APPLE}.json")
        bulk.writestr(f"CIK{APPLE}-submissions-001.json", "{}")
        bulk.writestr(f"CIK{ALPHABET}.json", "{}")
    router = _router()
    router.add(BULK_URL, buffer.getvalue())
    settings = edgar_settings(
        tmp_path / "cache", bulk_stamp_threshold_ciks=2, bulk_stamps_enabled=True
    )
    source = _source(settings, router)
    entries = source.filing_index()
    assert entries == _source(edgar_settings(tmp_path / "per-cik"), _router()).filing_index()
    assert source.submissions_bulk_empty == 2
    assert {"CIK0001652044.json", "CIK0000320193-submissions-001.json"} <= set(
        _submission_urls(router)
    )
    assert [u.accession for u in source.unstamped_filings] == [MISSING]


def test_a_kept_bulk_submissions_zip_is_counted(tmp_path: Path) -> None:
    """#2594: a second run whose conditional `GET` of `submissions.zip` gets a
    `304` keeps the cached zip, stamps the same, and counts the kept zip on
    `.bulk_not_modified` (in the run message), so a zip that never changes shows."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bulk:
        bulk.write(FIXTURES / SUBMISSIONS[APPLE][0], f"CIK{APPLE}.json")
    body = buffer.getvalue()
    settings = edgar_settings(
        tmp_path / "cache", bulk_stamp_threshold_ciks=1, bulk_stamps_enabled=True
    )

    def serve(request: httpx.Request) -> httpx.Response:
        if request.headers.get("If-None-Match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, content=body, headers={"ETag": '"v1"'})

    first_router = _router()
    first_router.add(BULK_URL, serve)
    first = _source(settings, first_router)
    entries = first.filing_index()
    assert first.bulk_not_modified == 0
    # Every per-CIK cache gone, the bulk zip and its sidecar kept: the next run
    # asks for `submissions.zip` again, conditionally.
    for path in (tmp_path / "cache").iterdir():
        if path.name != "bulk":
            shutil.rmtree(path) if path.is_dir() else path.unlink()
    second_router = _router()
    second_router.add(BULK_URL, serve)
    second = _source(settings, second_router)
    assert second.filing_index() == entries
    assert second_router.urls.count(BULK_URL) == 1 and second.bulk_not_modified == 1


# --- the companies snapshot and provenance ---------------------------------------


def test_snapshot_rows_are_known_when_fetched(settings: Settings) -> None:
    entries = _source(settings, _router()).companies_snapshot()
    assert entries and all(e.fetched_at == CLOCK for e in entries)
    assert entries == sorted(entries, key=lambda e: (e.fetched_at, e.ticker, e.cik))
    assert {"AAPL", "GOOGL"} <= {e.ticker for e in entries}


def test_the_master_stamps_filing_and_snapshot_provenance(tmp_path: Path) -> None:
    """With no static columns, snapshot listings are `snapshot`, known from
    the session of the fetch (T3 left every static column on by default)."""

    class NoCovers(EdgarFilingSource):
        def cover_pages(self, cik: str) -> list[CoverPage]:
            return []

        def delistings(self, since: datetime | None = None) -> list[DelistingFiling]:
            return []  # the master reads Form 25s for relistings (#820); none here

    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={"master": settings.master.model_copy(update={"static_columns": []})}
    )
    source = NoCovers(settings, client=_router().client(), clock=lambda: CLOCK)
    master = build_master(source, settings, ingested_at=CLOCK)
    securities = {r["cik"]: r for r in master.securities if not r["benchmark"]}
    assert {r["provenance"] for r in securities.values()} == {"filing"}
    issuer_forms = settings.master.issuer_forms
    assert securities[APPLE]["known_at"] == min(
        e.accepted_at for e in source.filing_index() if e.cik == APPLE and e.form in issuer_forms
    )
    assert "snapshot" in {r["provenance"] for r in master.listings}


# --- credentials and the T11c methods ----------------------------------------------


def test_a_missing_user_agent_raises_before_any_request(tmp_path: Path) -> None:
    settings = edgar_settings(tmp_path).model_copy(update={"sec_edgar_user_agent": None})
    router = _router()
    source = _source(settings, router)
    with pytest.raises(EdgarCredentialsError):
        source.filing_index()
    assert router.urls == [] and source.requests == 0


def test_an_http_error_names_no_secret(settings: Settings) -> None:
    with pytest.raises(httpx.HTTPStatusError) as raised:
        _source(settings, _router(overrides={(2024, 1): 500})).filing_index()
    assert USER_AGENT not in str(raised.value) and "test@example.com" not in repr(raised.value)


def test_entries_are_filing_index_entries(settings: Settings) -> None:
    entries = _source(settings, _router()).filing_index()
    assert all(isinstance(e, FilingIndexEntry) for e in entries)
    assert entries == sorted(entries, key=lambda e: (e.accepted_at, e.accession, e.cik))


def test_a_corrupt_cache_file_is_fetched_again(settings: Settings) -> None:
    first = _source(settings, _router()).filing_index()
    cache = Path(settings.edgar.cache_dir)
    index = cache / "index" / "2024-QTR1.idx.gz"
    data = bytearray(index.read_bytes())
    data[10] ^= 0xFF  # the first deflate byte: zlib.error, not a gzip OSError
    index.write_bytes(bytes(data))
    [stamps] = (cache / "stamps").glob(f"*/{ALPHABET}.json")
    stamps.write_text(stamps.read_text().replace("+00:00", ""))  # naive instants
    router = _router()
    assert _source(settings, router).filing_index() == first
    assert "https://www.sec.gov/Archives/edgar/full-index/2024/QTR1/form.idx" in router.urls
    assert "CIK0001652044.json" in _submission_urls(router)


def test_quarters_and_settling_follow_eastern_time(settings: Settings) -> None:
    # 2026-10-01T02:00Z is 2026-09-30 22:00 ET: Q3 is still the open quarter,
    # so Q4 is never asked for (an unrouted URL would fail the test).
    _source(settings, _router(), clock=datetime(2026, 10, 1, 2, tzinfo=UTC)).filing_index()
    # 2026-10-04T02:00Z is 2026-10-03 22:00 ET: Q3 settles only at 2026-10-04 00:00 ET.
    router = _router(last=(2026, 4), overrides={(2026, 4): 404})
    _source(settings, router, clock=datetime(2026, 10, 4, 2, tzinfo=UTC)).filing_index()
    assert "2026-QTR3" not in _cached_quarters(settings)
    later = datetime(2026, 10, 4, 4, 1, tzinfo=UTC)
    _source(
        settings, _router(last=(2026, 4), overrides={(2026, 4): 404}), clock=later
    ).filing_index()
    assert "2026-QTR3" in _cached_quarters(settings)


def test_a_self_filed_form_25_stays_under_every_cik_that_lists_it(settings: Settings) -> None:
    """A parent's own Form 25 naming a co-registrant: only a 25-NSE's filer
    copy is dropped (quant-auditor, owner decision on #184)."""
    form_25 = "0001111111-26-000001"
    lines = (
        index_line("10-K", "Parent Corp", 1111111, "2026-08-03", "0001111111-26-000000"),
        index_line("25", "Parent Corp", 1111111, "2026-09-01", form_25),
        index_line("25", "Parent Finance LLC", 2222222, "2026-09-01", form_25),
    )
    router = _router(overrides={(2026, 3): _synthetic(KLX_LINE, *lines)})
    at = "2026-09-01T20:00:00"
    router.add(
        f"{SUBMISSIONS_URL}CIK0001111111.json",
        _payload(
            1111111, ("0001111111-26-000000", "10-K", "2026-08-03T20:00:00"), (form_25, "25", at)
        ),
    )
    router.add(f"{SUBMISSIONS_URL}CIK0002222222.json", _payload(2222222, (form_25, "25", at)))
    entries = _source(settings, router).filing_index()
    assert sorted(e.cik for e in entries if e.accession == form_25) == ["0001111111", "0002222222"]


def test_a_company_seen_only_through_its_delisting_is_kept(settings: Settings) -> None:
    """A CIK with no issuer form but named as the subject of an exchange's
    25-NSE is an issuer; the exchange, as filer, is not."""
    gone = "0001354457-26-000905"
    lines = (
        index_line("25-NSE", "Gone Corp", 3333333, "2026-09-24", gone),
        index_line("25-NSE", "Nasdaq Stock Market LLC", 1354457, "2026-09-24", gone),
    )
    router = _router(overrides={(2026, 3): _synthetic(KLX_LINE, *lines)})
    router.add(f"{SUBMISSIONS_URL}CIK0003333333.json", _payload(3333333, (gone, "25-NSE", KLX_AT)))
    source = _source(settings, router)
    entries = source.filing_index()
    assert [(e.cik, e.form) for e in entries if e.accession == gone] == [("0003333333", "25-NSE")]
    assert "0001354457" not in {e.cik for e in entries}
    assert source.skipped_filers == 3


# --- 8-K items and the stamps layout (T164c, #1358) ----------------------------

SETTLED = {(2025, 1): _synthetic(MISSING_LINE), (2026, 3): _synthetic(KLX_LINE)}
APPLE_202 = "0000320193-24-000005"  # recorded 8-K, items "2.02,9.01"
APPLE_507 = "0001140361-24-010155"  # recorded 8-K, items "5.07"
APPLE_10Q = "0000320193-24-000006"  # recorded 10-Q, items ""


def _stamps_files(settings: Settings) -> dict[str, Path]:
    root = Path(settings.edgar.cache_dir) / "stamps"
    return {p.stem: p for p in root.glob("*/*.json")}


def _to_old_layout(path: Path) -> None:
    """Rewrite a stamps file exactly as the pre-T164c writer did: no `layout`,
    no `items_refreshed`, four elements per record."""
    data = json.loads(path.read_bytes())
    old = {
        "version": data["version"],
        "cik": data["cik"],
        "records": {a: row[:4] for a, row in data["records"].items()},
    }
    path.write_bytes(json.dumps(old).encode("utf-8"))


def _old_cache(settings: Settings) -> dict[str, dict[str, list[object]]]:
    """A settled fixture cache (with MISSING as a `None` sentinel) in the old
    layout; returns each CIK's old records as written."""
    _source(settings, _router(overrides=SETTLED)).filing_index()
    old = {}
    for cik, path in _stamps_files(settings).items():
        _to_old_layout(path)
        old[cik] = json.loads(path.read_bytes())["records"]
    assert old[APPLE][MISSING] == ["8-K", "", False, None]  # the sentinel
    return old


def _file(settings: Settings, cik: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(_stamps_files(settings)[cik].read_bytes())
    return data


def _assert_old_stamps_unchanged(
    settings: Settings, old: dict[str, dict[str, list[object]]]
) -> None:
    """Every pre-existing record's form, document, iXBRL flag and acceptance
    (sentinels included) is byte-identical in the new file."""
    for cik, records in old.items():
        new = _file(settings, cik)["records"]
        assert records.keys() <= new.keys()
        for accession, row in records.items():
            assert json.dumps(new[accession][:4]) == json.dumps(row), accession


def test_reduce_keeps_items_verbatim_and_a_page_without_the_column_parses() -> None:
    records, _ = reduce_submissions(load("submissions_plain_issuer.json"))
    assert records[APPLE_202].items == "2.02,9.01"
    assert records[APPLE_507].items == "5.07"
    assert records[APPLE_10Q].items == ""
    assert (
        reduce_submissions(load("submissions_plain_issuer.json"))[0]["0001140361-26-035325"].items
        == "5.02"
    )
    with_items = _payload(int(APPLE), ("0000320193-26-000001", "8-K", KLX_AT))
    with_items["filings"]["recent"]["items"] = [""]  # type: ignore[index]
    assert reduce_submissions(with_items)[0]["0000320193-26-000001"].items == ""
    without = _payload(int(APPLE), ("0000320193-26-000001", "8-K", KLX_AT))
    [record] = reduce_submissions(without)[0].values()
    assert record.items is None
    assert record.accepted_at == datetime(2026, 9, 24, 14, 8, 40, tzinfo=UTC)


def test_the_stamps_cache_round_trips_items_under_the_new_layout(settings: Settings) -> None:
    _source(settings, _router()).filing_index()
    data = _file(settings, APPLE)
    assert (data["layout"], data["items_refreshed"]) == (STAMPS_LAYOUT, True)
    assert data["records"][APPLE_202][4] == "2.02,9.01"
    loaded = _source(settings, _router())._load_stamps(APPLE)
    assert loaded[APPLE_202].items == "2.02,9.01"
    assert loaded[APPLE_202].accepted_at == _recorded_acceptance()[APPLE_202]


def test_stamps_memo_sees_another_sources_rewrite(settings: Settings) -> None:
    _source(settings, _router()).filing_index()
    first = _source(settings, _router())
    assert first._load_stamps(APPLE)[APPLE_202].items == "2.02,9.01"
    second = _source(settings, _router())
    changed = second._load_stamps(APPLE)
    changed[APPLE_202] = replace(changed[APPLE_202], items="rewritten")
    second._save_stamps(APPLE, changed)
    assert first._load_stamps(APPLE)[APPLE_202].items == "rewritten"


def test_an_old_layout_cache_is_read_as_it_is_with_no_request(settings: Settings) -> None:
    old = _old_cache(settings)
    before = {cik: p.read_bytes() for cik, p in _stamps_files(settings).items()}
    router = _router(overrides=SETTLED)
    source = _source(settings, router)
    source.filing_index()
    # The stamping path neither refreshes nor rewrites: no submissions request.
    assert _submission_urls(router) == []
    assert {cik: p.read_bytes() for cik, p in _stamps_files(settings).items()} == before
    assert source._load_stamps(APPLE)[APPLE_202].items is None
    assert old


def test_restamping_an_old_layout_cik_keeps_every_old_stamp_byte_identical(
    settings: Settings,
) -> None:
    old = _old_cache(settings)
    path = _stamps_files(settings)[APPLE]
    data = json.loads(path.read_bytes())
    dropped = data["records"].pop(APPLE_202)
    path.write_bytes(json.dumps(data).encode("utf-8"))
    del old[APPLE][APPLE_202]
    router = _router(overrides=SETTLED)
    _source(settings, router).filing_index()
    assert "CIK0000320193.json" in _submission_urls(router)
    new = _file(settings, APPLE)
    assert (new["layout"], new["items_refreshed"]) == (STAMPS_LAYOUT, False)
    assert new["records"][APPLE_202] == [*dropped, "2.02,9.01"]  # the new stamp carries it
    _assert_old_stamps_unchanged(settings, old)
    # The old records keep `items` unknown until the refresh.
    assert all(new["records"][a][4] is None for a in old[APPLE])


def test_the_refresh_writes_items_only_once_per_cik(settings: Settings) -> None:
    old = _old_cache(settings)
    router = _router(overrides=SETTLED)
    source = _source(settings, router)
    events = source.filing_events(APPLE)
    # One read; the older page is not needed (every wanted accession is in the
    # main payload, and the sentinel is never wanted).
    assert _submission_urls(router) == ["CIK0000320193.json"]
    _assert_old_stamps_unchanged(settings, old)
    data = _file(settings, APPLE)
    assert data["items_refreshed"] is True
    assert data["records"][MISSING] == ["8-K", "", False, None, None]  # sentinel untouched
    recorded = _recorded_acceptance()
    by_accession = {e.accession: e for e in events}
    assert by_accession[APPLE_202].items == "2.02,9.01"
    assert by_accession[APPLE_202].accepted_at == recorded[APPLE_202]
    assert by_accession[APPLE_507].items == "5.07"
    assert MISSING not in by_accession
    assert set(by_accession) == {APPLE_202, APPLE_507}
    assert events == sorted(events, key=lambda e: (e.accepted_at, e.accession))
    assert (source.filing_events_unstamped, source.filing_events_items_missing) == (1, 0)
    # Asked again, here or by a new instance: no request, the same answer.
    again_router = _router(overrides=SETTLED)
    assert _source(settings, again_router).filing_events(APPLE) == events
    assert source.filing_events(APPLE) == events
    assert _submission_urls(again_router) == []
    assert (source.filing_events_unstamped, source.filing_events_items_missing) == (1, 0)
    # Untouched CIKs stay in the old layout.
    assert "layout" not in _file(settings, ALPHABET)


def test_an_accession_without_items_after_the_refresh_is_terminal_and_counted(
    settings: Settings,
) -> None:
    old = _old_cache(settings)
    router = _router(overrides=SETTLED)
    for name in ("CIK0000320193.json", "CIK0000320193-submissions-001.json"):
        payload = load(SUBMISSIONS[APPLE][0 if name.endswith("0193.json") else 1])
        columns = payload["filings"]["recent"] if "filings" in payload else payload
        del columns["items"]
        router.add(SUBMISSIONS_URL + name, payload)
    source = _source(settings, router)
    assert source.filing_events(APPLE) == []
    eight_ks = sum(
        1 for row in old[APPLE].values() if row[0] in ("8-K", "8-K/A") and row[3] is not None
    )
    assert source.filing_events_items_missing == eight_ks > 0
    assert _file(settings, APPLE)["items_refreshed"] is True
    _assert_old_stamps_unchanged(settings, old)
    again = _router(overrides=SETTLED)
    assert _source(settings, again).filing_events(APPLE) == []
    assert _submission_urls(again) == []  # never re-fetched


def test_a_failed_refresh_read_marks_nothing_and_is_tried_again(settings: Settings) -> None:
    old = _old_cache(settings)
    router = _router(overrides=SETTLED)
    router.add(SUBMISSIONS_URL + "CIK0000320193.json", {})  # SEC's "nothing here"
    source = _source(settings, router)
    assert source.filing_events(APPLE) == []
    assert source.filing_events_items_missing == 0
    assert "layout" not in _file(settings, APPLE)
    assert json.loads(_stamps_files(settings)[APPLE].read_bytes())["records"] == old[APPLE]
    assert _source(settings, _router(overrides=SETTLED)).filing_events(APPLE)


def test_the_refresh_reads_the_cached_zip_with_no_request_under_reuse_cached(
    settings: Settings,
) -> None:
    old = _old_cache(settings)
    bulk = Path(settings.edgar.cache_dir) / "bulk" / "submissions.zip"
    bulk.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(bulk, "w") as archive:
        main, page = SUBMISSIONS[APPLE]
        archive.write(FIXTURES / main, f"CIK{APPLE}.json")
        archive.write(FIXTURES / page, f"CIK{APPLE}-submissions-001.json")
    router = _router(overrides=SETTLED)
    source = EdgarFilingSource(
        settings, client=router.client(), clock=lambda: CLOCK, reuse_cached=True
    )
    events = source.filing_events(APPLE)
    assert router.urls == []
    assert events == _source(settings, _router(overrides=SETTLED)).filing_events(APPLE)
    assert {e.accession: e.items for e in events}[APPLE_202] == "2.02,9.01"
    _assert_old_stamps_unchanged(settings, old)


def test_a_cik_with_no_stamps_file_answers_nothing_and_fetches_nothing(
    settings: Settings,
) -> None:
    router = _router()
    source = _source(settings, router)
    assert source.filing_events(APPLE) == []
    assert router.urls == []


def test_event_forms_are_configurable_and_never_empty(settings: Settings) -> None:
    _source(settings, _router()).filing_index()
    source = EdgarFilingSource(settings, client=_router().client(), event_forms=["10-Q"])
    [event] = [e for e in source.filing_events(APPLE) if e.accession == APPLE_10Q]
    assert (event.form, event.items) == ("10-Q", "")
    assert {e.form for e in source.filing_events(APPLE)} == {"10-Q"}
    with pytest.raises(ValueError, match="event_forms"):
        EdgarFilingSource(settings, client=_router().client(), event_forms=[])


def test_clock_detector_reports_refresh_and_new_stamps_once(settings: Settings) -> None:
    source = _source(settings, _router())
    early = SubmissionRecord("early", "8-K", "doc.htm", False, datetime(2024, 1, 2, 20, tzinfo=UTC))
    late = SubmissionRecord("late", "8-K", "doc.htm", False, datetime(2024, 1, 3, 21, tzinfo=UTC))
    source._items_source = lambda cik, wanted: (  # type: ignore[method-assign]
        {
            "early": SubmissionRecord(
                "early", "8-K", "doc.htm", False, early.accepted_at, "2.02", date(2024, 1, 3)
            ),
            "late": SubmissionRecord(
                "late", "8-K", "doc.htm", False, late.accepted_at, "2.02", date(2024, 1, 2)
            ),
        },
        True,
    )
    source._refresh_items(APPLE, {"early": early, "late": late})
    assert source.filing_events_clock_suspect == 2
    assert source.filing_events_clock_suspect_accessions == ["early", "late"]


def test_per_cik_stamping_tolerates_bad_and_short_filing_dates(settings: Settings) -> None:
    bad, short, early, absent = (
        "0000320193-24-000101",
        "0000320193-24-000102",
        "0000320193-24-000103",
        "0000320193-24-000105",
    )
    payload = _payload(
        int(APPLE),
        (bad, "8-K", "2024-01-02T20:00:00"),
        (short, "8-K", "2024-01-02T20:00:00"),
        (early, "8-K", "2024-01-02T20:00:00"),
        (absent, "8-K", "2024-01-02T20:00:00"),
    )
    payload["filings"]["recent"]["filingDate"] = ["bad", "2024", "2024-01-03"]
    router = _router()
    router.add(f"{SUBMISSIONS_URL}CIK{APPLE}.json", payload)
    source = _source(settings, router)
    kept = {
        accession: (UnstampedFiling(APPLE, "Apple", "8-K", accession, date(2024, 1, 3)), (2024, 1))
        for accession in (bad, short, early, absent)
    }
    stamps = source._stamp({APPLE: kept})[APPLE]
    assert set(stamps) == {bad, short, early, absent}
    assert all(stamps[a].filing_date is None for a in (bad, short, absent))
    assert source.filing_events_clock_suspect_accessions == [early]


def test_bulk_stamping_runs_the_clock_detector(settings: Settings) -> None:
    accession = "0000320193-24-000104"
    payload = _payload(int(APPLE), (accession, "8-K", "2024-01-02T20:00:00"))
    payload["filings"]["recent"]["filingDate"] = ["2024-01-03"]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(f"CIK{APPLE}.json", json.dumps(payload))
    router = _router()
    router.add(BULK_URL, buffer.getvalue())
    source = _source(settings, router)
    stamps: dict[str, dict[str, SubmissionRecord]] = {APPLE: {}}
    assert source._stamp_bulk({APPLE: {accession}}, stamps) == set()
    assert accession in stamps[APPLE]
    assert source.filing_events_clock_suspect_accessions == [accession]


def _bulk_zip(settings: Settings, *members: tuple[str, bytes]) -> None:
    bulk = Path(settings.edgar.cache_dir) / "bulk" / "submissions.zip"
    bulk.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(bulk, "w") as archive:
        for name, body in members:
            archive.writestr(name, body)


def test_the_refresh_from_a_moved_zip_never_moves_a_stamp(settings: Settings) -> None:
    """#1382 guard on T164c's refresh: a cached zip whose `acceptanceDateTime`
    is moved early fills `items` only; every `accepted_at` stays the stamp
    already in the file, never the zip's early value."""
    old = _old_cache(settings)
    main, page = SUBMISSIONS[APPLE]
    _bulk_zip(
        settings,
        (f"CIK{APPLE}.json", _moved_early(main)),
        (f"CIK{APPLE}-submissions-001.json", _moved_early(page)),
    )
    router = _router(overrides=SETTLED)
    source = EdgarFilingSource(
        settings, client=router.client(), clock=lambda: CLOCK, reuse_cached=True
    )
    events = source.filing_events(APPLE)
    recorded = _recorded_acceptance()
    assert events and all(e.accepted_at == recorded[e.accession] for e in events)
    assert {e.accession: e.items for e in events}[APPLE_202] == "2.02,9.01"
    _assert_old_stamps_unchanged(settings, old)


def test_a_stale_cached_zip_fills_what_it_has_and_leaves_the_cik_unrefreshed(
    settings: Settings,
) -> None:
    old = _old_cache(settings)
    stale = load(SUBMISSIONS[APPLE][0])
    columns = stale["filings"]["recent"]
    keep = [i for i, a in enumerate(columns["accessionNumber"]) if a != APPLE_202]
    for key, values in columns.items():
        columns[key] = [values[i] for i in keep]
    stale["filings"]["files"] = []
    _bulk_zip(settings, (f"CIK{APPLE}.json", json.dumps(stale).encode()))
    router = _router(overrides=SETTLED)
    source = EdgarFilingSource(
        settings, client=router.client(), clock=lambda: CLOCK, reuse_cached=True
    )
    events = source.filing_events(APPLE)
    assert router.urls == []
    assert APPLE_202 not in {e.accession for e in events}
    assert {e.accession for e in events} == {APPLE_507}
    assert source.filing_events_items_missing == 0  # not terminal: not refreshed
    data = _file(settings, APPLE)
    assert data["items_refreshed"] is False
    assert data["records"][APPLE_202][4] is None
    _assert_old_stamps_unchanged(settings, old)
    # A later per-CIK refresh completes it and marks it refreshed.
    later = _source(settings, _router(overrides=SETTLED))
    assert {e.accession for e in later.filing_events(APPLE)} == {APPLE_202, APPLE_507}
    assert _file(settings, APPLE)["items_refreshed"] is True
    _assert_old_stamps_unchanged(settings, old)


def test_an_empty_zip_page_is_counted_not_recorded_and_marks_nothing(settings: Settings) -> None:
    old = _old_cache(settings)
    path = _stamps_files(settings)[APPLE]
    data = json.loads(path.read_bytes())
    data["records"]["0000320193-15-000001"] = ["8-K", "doc.htm", False, "2015-01-27T21:30:00+00:00"]
    path.write_bytes(json.dumps(data).encode("utf-8"))  # wanted only on the older page
    main, _ = SUBMISSIONS[APPLE]
    _bulk_zip(
        settings,
        (f"CIK{APPLE}.json", (FIXTURES / main).read_bytes()),
        (f"CIK{APPLE}-submissions-001.json", b"{}"),
    )
    source = EdgarFilingSource(
        settings, client=_router().client(), clock=lambda: CLOCK, reuse_cached=True
    )
    source.filing_events(APPLE)
    assert source.submissions_bulk_empty == 1
    assert not source.validation_failures
    assert _file(settings, APPLE)["items_refreshed"] is False
    _assert_old_stamps_unchanged(settings, old)


def test_the_missing_count_waits_for_the_refresh_that_succeeds(settings: Settings) -> None:
    _old_cache(settings)
    router = _router(overrides=SETTLED)
    payload = load(SUBMISSIONS[APPLE][0])
    del payload["filings"]["recent"]["items"]
    answers = iter([{}, payload])
    router.add(
        SUBMISSIONS_URL + "CIK0000320193.json",
        lambda request: httpx.Response(200, json=next(answers)),
    )
    source = _source(settings, router)
    assert source.filing_events(APPLE) == []  # `{}`: not refreshed, nothing counted
    assert source.filing_events_items_missing == 0
    source._submissions.clear()  # a later run's fresh memo
    assert source.filing_events(APPLE) == []
    assert source.filing_events_items_missing == 2  # both 8-Ks terminal, counted once


# --- #1541 (T178): `edgar.exchange_axis_listings` reaches both parsers ------------

_ANSYS = "0001013462"
_ANSYS_ACCESSION = "0001013462-19-000023"
_ANSYS_ACCEPTED = datetime(2019, 7, 31, 20, 30, tzinfo=UTC)
#: The spec's ANSYS shape with its member patched to name NYSE while the value
#: says Nasdaq: a listing kept and counted (spec open question 1).
_MISMATCHED_ANSYS = (
    (FIXTURES / "cover_exchange_axis" / "ansys_10q_2019q2.htm")
    .read_bytes()
    .replace(b'">exch:XNGS<', b'">exch:XNYS<')
)


def _axis_fsn_zip() -> bytes:
    from test_edgar_fsn import _dim, _fsn_zip_bytes, _sub, _txt

    adsh, dimh = _ANSYS_ACCESSION, "0x1dc0af108c94fa3ada3018ad13966aeb"
    txt = [
        _txt(adsh, tag, value, dimh=dimh, dimn="1")
        for tag, value in (
            ("Security12bTitle", "Common Stock"),
            ("TradingSymbol", "ANSS"),
            ("SecurityExchangeName", "NYSE"),  # the member names Nasdaq
        )
    ]
    return _fsn_zip_bytes(
        [_sub(adsh, "1013462", "10-Q")], [], txt, [_dim(dimh, "EntityListingsExchange=XNAS;")]
    )


def _axis_source(tmp_path: Path, on: bool) -> tuple[EdgarFilingSource, EdgarRouter]:
    from test_edgar_fsn import FSN_PAGE_URL, _fsn_zip_url

    router = EdgarRouter()
    router.add(FSN_PAGE_URL, f'<html><body><a href="{_fsn_zip_url("2019q3")}">x</a></body></html>')
    router.add(_fsn_zip_url("2019q3"), _axis_fsn_zip())
    nodash = _ANSYS_ACCESSION.replace("-", "")
    router.add(
        f"https://www.sec.gov/Archives/edgar/data/{int(_ANSYS)}/{nodash}/anss-10q.htm",
        _MISMATCHED_ANSYS,
    )
    settings = edgar_settings(tmp_path, fsn_first_year=2019, exchange_axis_listings=on)
    source = EdgarFilingSource(settings, client=router.client())
    source._filing_index_ran = True
    return source, router


@pytest.mark.parametrize("on", [False, True])
def test_the_switch_reaches_the_fsn_extraction_and_its_count(tmp_path: Path, on: bool) -> None:
    source, _ = _axis_source(tmp_path, on)
    source._ensure_fsn()
    [record] = source._load_fsn_cache(_ANSYS).values()
    assert [(i.ticker, i.exchange) for i in record.listings] == ([("ANSS", "NYSE")] if on else [])
    assert source.fsn_exchange_axis_mismatch == (1 if on else 0)


@pytest.mark.parametrize("on", [False, True])
def test_the_switch_reaches_the_per_document_parse_and_its_count(tmp_path: Path, on: bool) -> None:
    source, _ = _axis_source(tmp_path, on)
    parsed = source._fetch_cover_page(_ANSYS, _ANSYS_ACCESSION, "anss-10q.htm", _ANSYS_ACCEPTED)
    assert [(i.ticker, i.exchange) for i in parsed.cover.listings] == (
        [("ANSS", "NASDAQ")] if on else []
    )
    assert source.cover_exchange_axis_mismatch == (1 if on else 0)


@pytest.mark.parametrize("on", [False, True])
def test_the_split_contexts_switch_reaches_the_fsn_extraction(tmp_path: Path, on: bool) -> None:
    """#1660: Abbott 2020's tagging (title undimensioned, symbol and exchange on
    the exchange-axis rows) lists ABT from FSN only with `cover_split_contexts`."""
    from test_edgar_fsn import FSN_PAGE_URL, _dim, _fsn_zip_bytes, _fsn_zip_url, _sub, _txt

    adsh = "0001104659-20-121336"
    rows = [
        ("Security12bTitle", "Common Shares, Without Par Value", "", "0"),
        ("TradingSymbol", "ABT", "0x1", "1"),
        ("SecurityExchangeName", "New York Stock Exchange", "0x1", "1"),
    ]
    txt = [_txt(adsh, tag, value, dimh=dimh, dimn=dimn) for tag, value, dimh, dimn in rows]
    router = EdgarRouter()
    router.add(FSN_PAGE_URL, f'<html><body><a href="{_fsn_zip_url("2020q3")}">x</a></body></html>')
    router.add(
        _fsn_zip_url("2020q3"),
        _fsn_zip_bytes(
            [_sub(adsh, "1800", "10-Q")], [], txt, [_dim("0x1", "EntityListingsExchange=XNYS;")]
        ),
    )
    settings = edgar_settings(tmp_path, fsn_first_year=2020, cover_split_contexts=on)
    source = EdgarFilingSource(settings, client=router.client())
    source._filing_index_ran = True
    source._ensure_fsn()
    [record] = source._load_fsn_cache("0000001800").values()
    assert [(i.ticker, i.exchange) for i in record.listings] == ([("ABT", "NYSE")] if on else [])


# --- the FSN cache round-trips the symbol-only tag (#1624, T184) ------------


def _symbol_only_zip() -> bytes:
    """One FSN period with a complete listing, a symbol that names no
    exchange (T184's symbol-only tag) and a filing-less group."""
    from test_edgar_fsn import _dim, _fsn_zip_bytes, _sub, _txt

    accession = "0001193125-19-000077"
    complete, only = "0x1", "0x2"
    txt = [
        _txt(accession, "Security12bTitle", "Common Stock", dimh=complete, dimn="1"),
        _txt(accession, "TradingSymbol", "ANSS", dimh=complete, dimn="1"),
        _txt(accession, "SecurityExchangeName", "NASDAQ", dimh=complete, dimn="1"),
        _txt(accession, "TradingSymbol", "ZEN", dimh=only, dimn="1"),  # no exchange
    ]
    return _fsn_zip_bytes(
        [_sub(accession, "1013462", "10-Q")],
        [],
        txt,
        [_dim(complete, "ClassOfStock=CommonClassA;"), _dim(only, "ClassOfStock=Units;")],
    )


def test_the_fsn_cache_round_trips_the_symbol_only_tag(tmp_path: Path) -> None:
    """A filing parsed from a cached period must read back the symbol-only
    tag its parse recorded (#1624): without the round-trip a reload finds
    none, and a filename reading that asks for the tag would miss it."""
    from test_edgar_fsn import FSN_PAGE_URL, _fsn_page_html, _fsn_zip_url

    router = EdgarRouter()
    router.add(FSN_PAGE_URL, _fsn_page_html("2019q3"))
    router.add(_fsn_zip_url("2019q3"), _symbol_only_zip())
    settings = edgar_settings(tmp_path, fsn_first_year=2019)
    source = EdgarFilingSource(settings, client=router.client())
    source._filing_index_ran = True
    source._ensure_fsn()
    parsed = source._load_fsn_cache(_ANSYS)
    [record] = parsed.values()
    assert record.symbol_only == ("ZEN",)
    assert [(item.ticker, item.exchange) for item in record.listings] == [("ANSS", "NASDAQ")]

    # A fresh source reads the same period back from the cache.
    reopened = EdgarFilingSource(settings, client=router.client())
    reopened._filing_index_ran = True
    assert reopened._load_fsn_cache(_ANSYS) == parsed


def test_a_cache_entry_written_before_the_field_reads_no_tag(tmp_path: Path) -> None:
    """An entry laid out before #1624 (no `symbol_only` key) reloads with
    none recorded: the cache kept what its own parser wrote, the release's
    re-extraction rewrites it with the tag its filing carries, and no
    reading this cache already served is changed by the field."""
    settings = edgar_settings(tmp_path)
    source = EdgarFilingSource(settings)
    path = source._fsn_cache_path(_ANSYS)
    path.parent.mkdir(parents=True, exist_ok=True)
    accession = "0001193125-19-000077"
    path.write_text(
        json.dumps(
            {
                "version": FSN_VERSION,
                "cik": _ANSYS,
                "records": {
                    accession: {
                        "form": "10-Q",
                        "sic": 3711,
                        "listings": [["Common Stock", "ANSS", "NASDAQ"]],
                        "shares": [["", "12", "2019-06-30"]],
                    }
                },
            }
        )
    )
    [record] = source._load_fsn_cache(_ANSYS).values()
    assert (record.accession, record.form) == (accession, "10-Q")
    assert (record.symbol_only, record.incomplete_listings) == ((), 0)
    assert [(item.ticker, item.exchange) for item in record.listings] == [("ANSS", "NASDAQ")]


@pytest.mark.parametrize("recorded", ["ZEN", {"tag": "ZEN"}, ["ZEN", 7], [["ZEN"]]])
def test_a_cache_entry_whose_symbol_only_is_not_strings_refuses_to_read(
    tmp_path: Path, recorded: Any
) -> None:
    """safety-reviewer (#1624): the cache file is a file on disk. An entry
    whose `symbol_only` is not the list of strings the writer wrote is
    corrupt, and is refused rather than read as the letters of one symbol or
    as symbols that are not strings — the loader's own answer for an
    unreadable file, no records, and a named error when it is strict."""
    settings = edgar_settings(tmp_path)
    source = EdgarFilingSource(settings)
    path = source._fsn_cache_path(_ANSYS)
    path.parent.mkdir(parents=True, exist_ok=True)
    accession = "0001193125-19-000077"
    path.write_text(
        json.dumps(
            {
                "version": FSN_VERSION,
                "cik": _ANSYS,
                "records": {
                    accession: {
                        "form": "10-Q",
                        "sic": 3711,
                        "listings": [["Common Stock", "ANSS", "NASDAQ"]],
                        "shares": [["", "12", "2019-06-30"]],
                        "symbol_only": recorded,
                    }
                },
            }
        )
    )
    assert source._load_fsn_cache(_ANSYS) == {}
    with pytest.raises(ValueError, match="unreadable"):
        source._load_fsn_cache(_ANSYS, strict=True)


# --- the release's cache versions (T181, #1541) -----------------------------


# --- filing-name listings: the fetches and the per-CIK cache (T184b, #1597) ---

_FN_CIK = APPLE
_FN_A, _FN_B, _FN_C = "0000320193-16-000010", "0000320193-17-000020", "0000320193-18-000030"
_FN_BEFORE = "0000320193-14-000005"  # a 10-K before filename_listings_since
_FN_AFTER = "0000320193-19-000050"  # a 10-K after the first cover page
_FN_COVER = "0000320193-19-000040"  # the first cover-page filing (a 10-Q)
_FN_25_NASDAQ, _FN_25_NYSE, _FN_25_COLD = (
    "0001354457-18-000500",
    "0001354457-18-000501",
    "0001354457-18-000502",
)
_FN_AT = {
    _FN_BEFORE: datetime(2014, 10, 1, 20, 0, tzinfo=UTC),
    _FN_A: datetime(2016, 10, 26, 20, 5, tzinfo=UTC),
    _FN_B: datetime(2017, 11, 3, 20, 5, tzinfo=UTC),
    _FN_C: datetime(2018, 11, 5, 21, 5, tzinfo=UTC),
    _FN_25_NASDAQ: datetime(2018, 12, 3, 14, 0, tzinfo=UTC),
    _FN_25_NYSE: datetime(2018, 12, 4, 14, 0, tzinfo=UTC),
    _FN_25_COLD: datetime(2018, 12, 5, 14, 0, tzinfo=UTC),
    _FN_COVER: datetime(2019, 8, 1, 20, 0, tzinfo=UTC),
    _FN_AFTER: datetime(2019, 11, 1, 20, 0, tzinfo=UTC),
}
_FN_FORM = {
    _FN_25_NASDAQ: "25-NSE",
    _FN_25_NYSE: "25-NSE",
    _FN_25_COLD: "25",
    _FN_COVER: "10-Q",
}


def _fn_url(accession: str, name: str, cik: str = _FN_CIK) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{name}"


def _fn_router() -> EdgarRouter:
    """Index and document routes for the synthetic CIK: A reads the plain
    instance and a NASDAQ table, B the `_htm` instance and the two-venue
    table, C has no instance (and so no document route: asking is a failure),
    the first cover filing and the NASDAQ Form 25 their recorded indexes.
    The before/after 10-Ks and the cold Form 25 have no route at all."""
    router = EdgarRouter()
    router.add(
        _fn_url(_FN_A, "index.json"), (FIXTURES / "index_10k_plain_instance.json").read_bytes()
    )
    router.add(
        _fn_url(_FN_A, "doc.htm"),
        gzip.decompress((FIXTURES / "filing_plain_issuer_aapl-20250927.htm.gz").read_bytes()),
    )
    router.add(
        _fn_url(_FN_B, "index.json"), (FIXTURES / "index_10k_htm_instance.json").read_bytes()
    )
    router.add(
        _fn_url(_FN_B, "doc.htm"),
        gzip.decompress((FIXTURES / "filing_dual_exchange_d360924d10ka.htm.gz").read_bytes()),
    )
    router.add(_fn_url(_FN_C, "index.json"), (FIXTURES / "index_10k_no_instance.json").read_bytes())
    router.add(
        _fn_url(_FN_COVER, "index.json"), (FIXTURES / "index_10k_htm_instance.json").read_bytes()
    )
    router.add(
        _fn_url(_FN_25_NASDAQ, "index.json"), (FIXTURES / "index_25nse_nasdaq.json").read_bytes()
    )
    router.add(
        _fn_url(_FN_25_NYSE, "index.json"), (FIXTURES / "index_25nse_nyse.json").read_bytes()
    )
    return router


def _fn_source(
    tmp_path: Path, router: EdgarRouter, *, on: bool = True, **edgar: Any
) -> EdgarFilingSource:
    """A source over the synthetic CIK's stamps, FSN cache and delisting
    cache, written straight into `tmp_path / "cache"` (the fetch pass that
    fills them is other tasks'); a second source over the same directory is a
    re-run."""
    settings = edgar_settings(tmp_path / "cache", filename_listings=on, **edgar)
    source = EdgarFilingSource(settings, client=router.client(), clock=lambda: CLOCK)
    source._fsn_ready = True
    source._fsn_loaded_periods = ("2019q3",)
    if source._load_stamps(_FN_CIK):
        return source
    records = {
        accession: SubmissionRecord(
            accession, _FN_FORM.get(accession, "10-K"), "doc.htm", False, accepted_at
        )
        for accession, accepted_at in _FN_AT.items()
    }
    source._save_stamps(_FN_CIK, records)
    own_listing = [["Common Stock", "AAPL", "NASDAQ"]]
    fsn = {
        # A tags its own symbol; B's entry predates #1624 (no symbol_only key).
        _FN_A: {"form": "10-K", "sic": None, "listings": [], "shares": [], "symbol_only": ["AAPL"]},
        _FN_B: {"form": "10-K", "sic": None, "listings": [], "shares": []},
        _FN_COVER: {"form": "10-Q", "sic": None, "listings": own_listing, "shares": []},
    }
    edgar_raw.write_atomic(
        source._fsn_cache_path(_FN_CIK),
        json.dumps(
            {"version": edgar_source_module.FSN_VERSION, "cik": _FN_CIK, "records": fsn}
        ).encode(),
    )
    for accession in (_FN_25_NASDAQ, _FN_25_NYSE):
        source._save_delisting_cache(
            accession,
            DelistingFiling(
                _FN_CIK,
                "25-NSE",
                "Common Stock, $0.01 par value per share",
                "NASDAQ",
                accession,
                _FN_AT[accession],
                date(2018, 12, 13),
            ),
        )
    return source


def _fn_keys(listings: list[Any]) -> list[tuple[str, str, str, str | None, str | None]]:
    return [(e.accession, e.form, e.ticker, e.exchange, e.dei_symbol) for e in listings]


def test_filename_listings_reads_the_window_from_the_extract_and_the_stamps(
    tmp_path: Path,
) -> None:
    router = _fn_router()
    source = _fn_source(tmp_path, router)
    listings = source.filename_listings(_FN_CIK)

    assert _fn_keys(listings) == [
        (_FN_A, "10-K", "aapl", "NASDAQ", "AAPL"),
        (_FN_B, "10-K", "a10-k20199282019", "NASDAQ", None),
        (_FN_25_NASDAQ, "25-NSE", "spdc", "NASDAQ", None),
        (_FN_COVER, "10-Q", "a10-k20199282019", None, None),
    ]
    # accepted_at is the filing's own stamp; valid_from its New York session.
    by_accession = {e.accession: e for e in listings}
    assert by_accession[_FN_A].accepted_at == _FN_AT[_FN_A]
    assert by_accession[_FN_A].valid_from == date(2016, 10, 26)
    assert by_accession[_FN_B].valid_from == date(2017, 11, 3)
    assert by_accession[_FN_A].class_title.startswith("Common Stock")  # type: ignore[union-attr]
    assert by_accession[_FN_25_NASDAQ].class_title == "Common Stock, $0.01 par value per share"
    # The window: the 2014 10-K (before `since`), the one after the first
    # cover page, the NYSE exhibit (no ticker) and the uncached Form 25 are out.
    assert _FN_BEFORE not in by_accession and _FN_AFTER not in by_accession
    assert _FN_25_NYSE not in by_accession and _FN_25_COLD not in by_accession
    assert (
        source.filename_10ks_read,
        source.filename_no_instance,
        source.filename_no_exchange,
        source.filename_form25_read,
        source.filename_form25_no_exhibit,
        source.filename_form25_uncached,
    ) == (3, 1, 0, 1, 1, 1)
    assert (source.filename_index_fetches, source.filename_document_fetches) == (6, 2)
    # One index per accession read, one document per 10-K with an instance.
    urls = [u for u in router.urls if "/Archives/" in u]
    assert sorted(urls) == sorted(
        [
            _fn_url(a, "index.json")
            for a in (_FN_A, _FN_B, _FN_C, _FN_COVER, _FN_25_NASDAQ, _FN_25_NYSE)
        ]
        + [_fn_url(_FN_A, "doc.htm"), _fn_url(_FN_B, "doc.htm")]
    )


def test_filename_cache_holds_only_the_extract_and_a_rerun_makes_no_request(
    tmp_path: Path,
) -> None:
    router = _fn_router()
    first = _fn_source(tmp_path, router).filename_listings(_FN_CIK)
    asked = len(router.urls)

    cache_dir = tmp_path / "cache" / "filename" / "v1"
    assert [p.name for p in cache_dir.iterdir()] == [f"{_FN_CIK}.json"]
    stored = json.loads((cache_dir / f"{_FN_CIK}.json").read_text())
    assert set(stored) == {"version", "cik", "records"}
    assert stored["records"][_FN_A]["name"] == "aapl"
    assert stored["records"][_FN_A]["pairs"][0][1] == "NASDAQ"
    assert stored["records"][_FN_C] == {
        "name": None,
        "pairs": [],
        "document_read": False,
    }  # no instance, still cached
    assert max(len(json.dumps(r)) for r in stored["records"].values()) < 2000  # no document kept
    # No downloaded document anywhere under the cache directory.
    assert {p.suffix for p in (tmp_path / "cache").rglob("*") if p.is_file()} == {".json"}

    again = _fn_source(tmp_path, router)
    assert again.filename_listings(_FN_CIK) == first
    assert len(router.urls) == asked
    assert (again.filename_index_fetches, again.filename_document_fetches) == (0, 0)
    assert again.filename_10ks_read == 3  # the readings are counted, the fetches are not


def test_filename_switch_off_makes_no_request_and_writes_no_cache(tmp_path: Path) -> None:
    router = _fn_router()
    source = _fn_source(tmp_path, router, on=False)
    assert source.filename_listings(_FN_CIK) == []
    assert router.urls == []
    assert not (tmp_path / "cache" / "filename").exists()
    assert source.filename_index_fetches == 0


def test_filename_fsn_entry_without_symbol_only_is_counted_not_read_as_no_tag(
    tmp_path: Path,
) -> None:
    source = _fn_source(tmp_path, _fn_router())
    listings = {e.accession: e for e in source.filename_listings(_FN_CIK)}
    assert listings[_FN_A].dei_symbol == "AAPL"  # recorded and equal to the prefix's case
    assert listings[_FN_B].dei_symbol is None  # B's entry never recorded the field
    assert source.filename_fsn_no_symbol_only == 1  # B, named, never silent
    assert source.filename_fsn_missing == 0


def test_filename_tag_that_names_another_symbol_is_the_filings_dei_symbol(
    tmp_path: Path,
) -> None:
    source = _fn_source(tmp_path, _fn_router())
    path = source._fsn_cache_path(_FN_CIK)
    data = json.loads(path.read_text())
    data["records"][_FN_B]["symbol_only"] = ["ZEN"]
    path.write_text(json.dumps(data))
    listings = {e.accession: e for e in source.filename_listings(_FN_CIK)}
    assert listings[_FN_B].dei_symbol == "ZEN"
    assert source.filename_fsn_no_symbol_only == 0


def test_filename_ten_k_missing_from_fsn_is_counted_apart(tmp_path: Path) -> None:
    source = _fn_source(tmp_path, _fn_router())
    path = source._fsn_cache_path(_FN_CIK)
    data = json.loads(path.read_text())
    del data["records"][_FN_B]
    path.write_text(json.dumps(data))
    source.filename_listings(_FN_CIK)
    assert (source.filename_fsn_missing, source.filename_fsn_no_symbol_only) == (1, 0)


def test_filename_ten_k_fsn_keys_to_another_cik_is_a_coregistrants(tmp_path: Path) -> None:
    """#2941: a combined 10-K FSN extracted under another CIK (the filer
    whose instance it is) is read as a co-registrant's copy; one FSN holds
    under this CIK, or never extracted, is not."""
    source = _fn_source(tmp_path, _fn_router())
    path = source._fsn_cache_path(_FN_CIK)
    data = json.loads(path.read_text())
    del data["records"][_FN_A]  # FSN keys A to the parent, not to this CIK
    path.write_text(json.dumps(data))
    source._fsn_extracted_accessions = frozenset({_FN_A, _FN_B, _FN_COVER})
    listings = {e.accession: e for e in source.filename_listings(_FN_CIK)}
    assert listings[_FN_A].coregistrant
    assert listings[_FN_A].dei_symbol is None
    assert not listings[_FN_B].coregistrant  # FSN holds B under this CIK
    assert not listings[_FN_25_NASDAQ].coregistrant
    assert source.filename_fsn_missing == 0  # a co-registrant's copy is not missing

    missing = _fn_source(tmp_path / "other", _fn_router())
    path = missing._fsn_cache_path(_FN_CIK)
    data = json.loads(path.read_text())
    del data["records"][_FN_A]  # FSN never extracted A at all: no evidence either way
    path.write_text(json.dumps(data))
    assert not {e.accession: e for e in missing.filename_listings(_FN_CIK)}[_FN_A].coregistrant
    assert missing.filename_fsn_missing == 1


def test_filename_ten_k_whose_cover_cache_names_another_entity_is_a_coregistrants(
    tmp_path: Path,
) -> None:
    """#2941: the per-document cover cache naming another entity marks the
    copy too, with no FSN entry anywhere."""
    source = _fn_source(tmp_path, _fn_router())
    path = source._fsn_cache_path(_FN_CIK)
    data = json.loads(path.read_text())
    del data["records"][_FN_A]
    path.write_text(json.dumps(data))
    edgar_raw.write_atomic(
        source._cover_cache_path(_FN_A),
        json.dumps(
            {
                "version": edgar_source_module.COVER_VERSION,
                "accession": _FN_A,
                "cik": _FN_CIK,
                "entity_cik": "0000006201",
                "listings": [],
                "facts": [],
            }
        ).encode(),
    )
    listings = {e.accession: e for e in source.filename_listings(_FN_CIK)}
    assert listings[_FN_A].coregistrant
    assert not listings[_FN_B].coregistrant
    assert source.filename_fsn_missing == 0


@pytest.mark.parametrize("broken", ["index_404", "index_malformed", "document_404"])
def test_filename_failed_fetch_is_counted_cached_nowhere_and_asked_again(
    tmp_path: Path, broken: str
) -> None:
    router = _fn_router()
    if broken == "index_404":
        router.add(_fn_url(_FN_A, "index.json"), 404)
    elif broken == "index_malformed":
        router.add(_fn_url(_FN_A, "index.json"), b'{"directory": {"item": "oops"}}')
    else:
        router.add(_fn_url(_FN_A, "doc.htm"), 404)
    source = _fn_source(tmp_path, router)
    listings = source.filename_listings(_FN_CIK)

    assert _FN_A not in {e.accession for e in listings}  # never a guessed ticker
    assert {_FN_B, _FN_25_NASDAQ, _FN_COVER} <= {e.accession for e in listings}
    assert source.failed_filings == 1
    stored = json.loads((tmp_path / "cache" / "filename" / "v1" / f"{_FN_CIK}.json").read_text())
    assert _FN_A not in stored["records"]

    router.add(
        _fn_url(_FN_A, "index.json"), (FIXTURES / "index_10k_plain_instance.json").read_bytes()
    )
    router.add(
        _fn_url(_FN_A, "doc.htm"),
        gzip.decompress((FIXTURES / "filing_plain_issuer_aapl-20250927.htm.gz").read_bytes()),
    )
    before = len(router.urls)
    healed = _fn_source(tmp_path, router).filename_listings(_FN_CIK)
    assert _FN_A in {e.accession for e in healed}
    asked = {u for u in router.urls[before:]}
    assert asked == {_fn_url(_FN_A, "index.json"), _fn_url(_FN_A, "doc.htm")}  # only the failed one


def test_filename_dei_symbol_survives_the_real_fsn_cache_writer(tmp_path: Path) -> None:
    """The tag reaches `FilenameListing.dei_symbol` through `_save_fsn_cache`,
    not through a hand-written key: without the writer's `symbol_only` every
    entry reads as "never recorded" and the filing's own tag is lost."""
    source = _fn_source(tmp_path, _fn_router())
    records = {
        accession: FsnFiling(accession, _FN_CIK, "10-K", None, (), (), symbol_only=tags)
        for accession, tags in ((_FN_A, ("AAPL",)), (_FN_B, ("ZEN",)))
    }
    records[_FN_COVER] = FsnFiling(
        _FN_COVER, _FN_CIK, "10-Q", None, (CoverListing("Common Stock", "AAPL", "NASDAQ"),), ()
    )
    source._save_fsn_cache(_FN_CIK, records)
    listings = {e.accession: e for e in source.filename_listings(_FN_CIK)}
    assert (listings[_FN_A].dei_symbol, listings[_FN_B].dei_symbol) == ("AAPL", "ZEN")
    assert source.filename_fsn_no_symbol_only == 0


def test_a_prefix_only_cache_entry_is_a_miss_for_a_ten_k_read(tmp_path: Path) -> None:
    """An accession first cached as the first cover filing (prefix only) and
    later asked as a 10-K is read again, not served with no 12(b) pairs."""
    router = _fn_router()
    source = _fn_source(tmp_path, router)
    source._save_filename_cache(
        _FN_CIK,
        {_FN_A: edgar_source_module._FilenameExtract("aapl", (), False)},
    )
    listing = {e.accession: e for e in source.filename_listings(_FN_CIK)}[_FN_A]
    assert listing.exchange == "NASDAQ"
    assert _fn_url(_FN_A, "doc.htm") in router.urls
    stored = json.loads((tmp_path / "cache" / "filename" / "v1" / f"{_FN_CIK}.json").read_text())
    assert stored["records"][_FN_A]["document_read"] is True


def test_filename_incomplete_ciks_names_a_partial_answer(tmp_path: Path) -> None:
    router = _fn_router()
    # The cold Form 25 has no delisting-cache entry: the answer is partial.
    source = _fn_source(tmp_path, router)
    source.filename_listings(_FN_CIK)
    assert source.filename_incomplete_ciks == {_FN_CIK}

    # The same Form 25 as the exchange's copy of another company's: skipped, complete.
    clean = _fn_source(tmp_path, router)
    clean._save_delisting_cache(
        _FN_25_COLD,
        DelistingFiling(KLX, "25", "Common Stock", "NASDAQ", _FN_25_COLD, _FN_AT[_FN_25_COLD]),
    )
    clean.filename_listings(_FN_CIK)
    assert clean.filename_incomplete_ciks == set()

    # A failed fetch makes it partial again.
    router.add(_fn_url(_FN_B, "index.json"), 404)
    failing = _fn_source(tmp_path / "other", router)
    failing.filename_listings(_FN_CIK)
    assert failing.filename_incomplete_ciks == {_FN_CIK}


class _CountedBody(httpx.SyncByteStream):
    def __init__(self, chunk: bytes, total: int) -> None:
        self._chunk, self._total, self.pulled = chunk, total, 0

    def __iter__(self) -> Any:
        for _ in range(self._total):
            self.pulled += 1
            yield self._chunk


def test_filename_document_read_stops_at_the_configured_cap(tmp_path: Path) -> None:
    router = _fn_router()
    body = _CountedBody(b"<p>front matter with no table</p>" * 30, total=2_000)
    router.add(_fn_url(_FN_A, "doc.htm"), lambda request: httpx.Response(200, stream=body))
    source = _fn_source(tmp_path, router, filename_document_max_bytes=5000)
    listings = {e.accession: e for e in source.filename_listings(_FN_CIK)}
    assert body.pulled <= 6  # ~1 KB chunks against a 5 KB cap, not 100,000
    assert listings[_FN_A].exchange is None  # the table was never reached: no exchange
    assert source.filename_no_exchange >= 1


# --- filing-name listings: the bounded fetch pool (#2932) -------------------


def _fn_run(tmp_path: Path, router: EdgarRouter, workers: int) -> dict[str, Any]:
    """One `filename_listings` run at `workers`: the answer, the cache file's
    bytes and every count the run leaves, for a byte-for-byte comparison."""
    source = _fn_source(tmp_path, router, filename_fetch_workers=workers)
    listings = source.filename_listings(_FN_CIK)
    cache_file = tmp_path / "cache" / "filename" / "v1" / f"{_FN_CIK}.json"
    return {
        "listings": listings,
        "cache": cache_file.read_bytes(),
        "counts": (
            source.filename_10ks_read,
            source.filename_no_instance,
            source.filename_no_exchange,
            source.filename_form25_read,
            source.filename_form25_no_exhibit,
            source.filename_form25_uncached,
            source.filename_fsn_no_symbol_only,
            source.filename_fsn_missing,
            source.filename_index_fetches,
            source.filename_document_fetches,
            source.failed_filings,
            source.requests,
        ),
        "incomplete": set(source.filename_incomplete_ciks),
        "failures": dict(source._pending_failures),
    }


def test_filename_fetch_workers_defaults_to_four_and_refuses_zero() -> None:
    assert Settings(_env_file=None).edgar.filename_fetch_workers == 4
    with pytest.raises(ValueError):
        Settings(_env_file=None, edgar={"filename_fetch_workers": 0})


@pytest.mark.timeout(60)
@pytest.mark.parametrize("workers", [2, 4, 8])
def test_filename_pool_answer_is_byte_identical_to_the_sequential_fetch(
    tmp_path: Path, workers: int
) -> None:
    """The pool only prefetches: the answer (order included), the cache
    file's bytes and every count equal the one-at-a-time run's."""
    sequential = _fn_run(tmp_path / "one", _fn_router(), 1)
    router = _fn_router()
    pooled = _fn_run(tmp_path / "pool", router, workers)
    assert pooled == sequential
    assert [e.accession for e in pooled["listings"]] == [_FN_A, _FN_B, _FN_25_NASDAQ, _FN_COVER]
    # The same requests, each asked once (the order across threads is free).
    seq_router = _fn_router()
    _fn_run(tmp_path / "again", seq_router, 1)
    assert sorted(router.urls) == sorted(seq_router.urls)


@pytest.mark.timeout(60)
def test_filename_pool_finishes_after_a_leaked_limiter_stamp(tmp_path: Path) -> None:
    """#3039: the CI hang. Another test's fake clock left the process-wide
    limiter's stamp far ahead of the real `time.monotonic()`; the pool's
    first request slept the whole gap under the limiter lock and every
    worker queued behind it. Each wait is now at most one interval."""
    edgar_raw._LIMITER._last_request_monotonic = time.monotonic() + 100_000.0
    started = time.monotonic()
    result = _fn_run(tmp_path, _fn_router(), 2)
    assert time.monotonic() - started < 30.0
    assert [e.accession for e in result["listings"]] == [_FN_A, _FN_B, _FN_25_NASDAQ, _FN_COVER]


@pytest.mark.timeout(30)
@pytest.mark.parametrize("workers", [2, 4])
def test_filename_pool_job_started_after_its_turn_still_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: int
) -> None:
    """#3039: the second CI hang. The caller takes each prefetched future in
    order, removing it from the dict it was handed; a job a worker picked up
    only after its turn came found no future, died in the pool unseen, and
    the caller waited on that future forever. Here every job starts late, so
    every turn comes first: the answer is still the sequential one."""
    real_pool = edgar_source_module.ThreadPoolExecutor

    class LateStart(real_pool):  # type: ignore[misc, valid-type]
        def map(self, fn: Any, *iterables: Any, **kwargs: Any) -> Any:
            def late(*args: Any) -> Any:
                time.sleep(0.2)  # the caller reaches its turn first
                return fn(*args)

            return super().map(late, *iterables, **kwargs)

    sequential = _fn_run(tmp_path / "one", _fn_router(), 1)
    monkeypatch.setattr(edgar_source_module, "ThreadPoolExecutor", LateStart)
    assert _fn_run(tmp_path / "pool", _fn_router(), workers) == sequential


def test_filename_pool_of_one_is_todays_sequential_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`filename_fetch_workers = 1` starts no thread and asks in stamp order."""

    def no_pool(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a pool of one starts no thread pool")

    monkeypatch.setattr(edgar_source_module, "ThreadPoolExecutor", no_pool)
    router = _fn_router()
    _fn_run(tmp_path, router, 1)
    asked = [u for u in router.urls if "/Archives/" in u]
    assert asked == [
        _fn_url(_FN_A, "index.json"),
        _fn_url(_FN_A, "doc.htm"),
        _fn_url(_FN_B, "index.json"),
        _fn_url(_FN_B, "doc.htm"),
        _fn_url(_FN_C, "index.json"),
        _fn_url(_FN_COVER, "index.json"),
        _fn_url(_FN_25_NASDAQ, "index.json"),
        _fn_url(_FN_25_NYSE, "index.json"),
    ]


def test_filename_pool_runs_requests_concurrently(tmp_path: Path) -> None:
    """At 4 workers more than one request is in flight at once (the point)."""
    router = _fn_router()
    lock = threading.Lock()
    state = {"now": 0, "max": 0}

    def slow(inner: Any) -> Any:
        def handler(request: httpx.Request) -> httpx.Response:
            with lock:
                state["now"] += 1
                state["max"] = max(state["max"], state["now"])
            time.sleep(0.05)
            with lock:
                state["now"] -= 1
            return cast(httpx.Response, inner(request))

        return handler

    for accession in (_FN_A, _FN_B, _FN_C, _FN_COVER):
        url = _fn_url(accession, "index.json")
        router.add(url, slow(router._routes[url]))
    _fn_run(tmp_path, router, 4)
    assert state["max"] >= 2


class _FakeClock:
    """`edgar_raw`'s `time`: a fake clock that `sleep` moves on to the
    sleeper's own wake time, so the limiter's spacing is measured without
    waiting for it. Two threads sleeping at once overlap (the clock moves to
    the later wake time, never the sum), as real sleeps do, so a limiter that
    let two requests through on one stale stamp would show a short gap."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._now = 1000.0

    def monotonic(self) -> float:
        with self._lock:
            return self._now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            wake = self._now + max(seconds, 0.0)
        time.sleep(0.002)  # real: let another thread run while this one sleeps
        with self._lock:
            self._now = max(self._now, wake)


class _StampingLock:
    """The limiter's own lock, recording the request stamp it leaves inside
    its critical section, so the stamps are the real limiter's."""

    def __init__(self, limiter: Any) -> None:
        self._lock = threading.Lock()
        self._limiter = limiter
        self.stamps: list[float] = []

    def __enter__(self) -> None:
        self._lock.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.stamps.append(self._limiter._last_request_monotonic)
        self._lock.release()


def test_filename_pool_never_exceeds_requests_per_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Four threads share the one process-wide limiter: every request start
    is at least `1 / requests_per_second` after the one before it."""
    clock = _FakeClock()
    monkeypatch.setattr(edgar_raw, "time", clock)
    limiter = edgar_raw._RateLimiter()
    stamping = _StampingLock(limiter)
    limiter._lock = stamping  # type: ignore[assignment]
    monkeypatch.setattr(edgar_raw, "_LIMITER", limiter)
    router = _fn_router()

    def slow(inner: Any) -> Any:
        def handler(request: httpx.Request) -> httpx.Response:
            time.sleep(0.01)  # real latency, so the threads overlap
            return cast(httpx.Response, inner(request))

        return handler

    for url in list(router._routes):
        router.add(url, slow(router._routes[url]))
    source = _fn_source(tmp_path, router, filename_fetch_workers=4, requests_per_second=9.0)
    source.filename_listings(_FN_CIK)

    archive_requests = [u for u in router.urls if "/Archives/" in u]
    assert len(archive_requests) == 8
    assert len(stamping.stamps) == len(router.urls)
    gaps = [b - a for a, b in itertools.pairwise(stamping.stamps)]
    assert min(gaps) >= 1 / 9.0 - 1e-9


@pytest.mark.parametrize("workers", [1, 4])
def test_filename_pool_one_failed_request_fails_closed_for_its_cik(
    tmp_path: Path, workers: int
) -> None:
    """A 404 on one filing: counted, not cached, the CIK listed partial,
    exactly as the sequential fetch does."""
    router = _fn_router()
    router.add(_fn_url(_FN_B, "doc.htm"), 404)
    run = _fn_run(tmp_path, router, workers)
    assert _FN_B not in {e.accession for e in run["listings"]}
    assert run["incomplete"] == {_FN_CIK}
    assert set(run["failures"]) == {_FN_B}
    assert _FN_B not in json.loads(run["cache"])["records"]
    reference = _fn_router()
    reference.add(_fn_url(_FN_B, "doc.htm"), 404)
    assert run == _fn_run(tmp_path / "seq", reference, 1)


@pytest.mark.parametrize("workers", [1, 4])
@pytest.mark.parametrize("failure", ["500", "503", "timeout", "connect"])
def test_filename_fetch_failing_past_retries_fails_its_cik_closed(
    tmp_path: Path, workers: int, failure: str
) -> None:
    """#2932: a 5xx or transport error that survives the retries fails this
    CIK closed: no answer, listed incomplete and fetch-failed with its error,
    the failed filing uncached (the ones before it in stamp order cached as
    the sequential run caches them), and no raise, so the run's other CIKs
    go on. A healed rerun asks only what was not cached and answers fully."""
    router = _fn_router()
    url = _fn_url(_FN_C, "index.json")
    if failure in ("500", "503"):
        router.add(url, int(failure))
    else:
        error = httpx.ReadTimeout if failure == "timeout" else httpx.ConnectError

        def broken(request: httpx.Request) -> httpx.Response:
            raise error("down", request=request)

        router.add(url, broken)
    fast = {"retry_max_attempts": 2, "retry_backoff_seconds": 0.001}
    source = _fn_source(tmp_path, router, filename_fetch_workers=workers, **fast)
    assert source.filename_listings(_FN_CIK) == []
    assert source.filename_incomplete_ciks == {_FN_CIK}
    assert list(source.filename_fetch_failed_ciks) == [_FN_CIK]
    assert source.failed_filings == 0  # not a per-filing failure: nothing quarantines
    assert source.filename_10ks_read == 0  # a failed CIK's readings are not counted
    stored = json.loads((tmp_path / "cache" / "filename" / "v1" / f"{_FN_CIK}.json").read_text())
    assert set(stored["records"]) == {_FN_A, _FN_B}

    healed_router = _fn_router()
    healed = _fn_source(tmp_path, healed_router, filename_fetch_workers=workers, **fast)
    clean = _fn_source(tmp_path / "clean", _fn_router(), filename_fetch_workers=1)
    assert healed.filename_listings(_FN_CIK) == clean.filename_listings(_FN_CIK)
    assert healed.filename_fetch_failed_ciks == {}
    assert _fn_url(_FN_A, "index.json") not in healed_router.urls  # cached, not re-asked


def test_filename_pool_sends_nothing_while_a_block_is_waited_out(tmp_path: Path) -> None:
    """Pool workers send nothing during a block; the resulting listings and
    request counts match a sequential fetch regardless of thread order."""
    edgar_raw._RATE_LIMIT_BLOCK.set()
    try:
        router = _fn_router()
        worker_requests_during_block: list[str] = []
        for url, original in list(router._routes.items()):

            def checked(request: httpx.Request, original: Any = original) -> httpx.Response:
                if edgar_raw.rate_limit_blocked() and threading.current_thread().name.startswith(
                    "edgar-filename"
                ):
                    worker_requests_during_block.append(str(request.url))
                return cast(httpx.Response, original(request))

            router.add(url, checked)
        listings = _fn_source(tmp_path, router, filename_fetch_workers=4).filename_listings(_FN_CIK)
    finally:
        edgar_raw._RATE_LIMIT_BLOCK.clear()
    sequential = _fn_router()
    assert listings == _fn_source(tmp_path / "seq", sequential).filename_listings(_FN_CIK)
    assert worker_requests_during_block == []
    assert Counter(router.urls) == Counter(sequential.urls)


def test_filename_fetch_block_given_up_on_still_raises(tmp_path: Path) -> None:
    """A `403` the block policy gives up on is not a CIK failure: it raises."""
    router = _fn_router()
    router.add(_fn_url(_FN_C, "index.json"), 403)
    source = _fn_source(tmp_path, router, rate_limit_wait_seconds=0.001)
    with pytest.raises(httpx.HTTPStatusError):
        source.filename_listings(_FN_CIK)
    edgar_raw._RATE_LIMIT_BLOCK.clear()


@pytest.mark.parametrize(("asked", "fails"), [(50, False), (49, True)])
def test_filename_fetch_failures_past_the_share_fail_the_run(
    tmp_path: Path, asked: int, fails: bool
) -> None:
    """One failed CIK of 50 asked is the 2% default and passes; of 49 it is
    over and `check_failures` fails the run, naming the CIK and its error."""
    router = _fn_router()
    router.add(_fn_url(_FN_C, "index.json"), 503)
    source = _fn_source(tmp_path, router, retry_max_attempts=1)
    source.filename_listings(_FN_CIK)
    source._filename_ciks_asked |= {f"{n:010d}" for n in range(1, asked)}
    if fails:
        with pytest.raises(
            FilingFailuresError, match=rf"filename fetch incomplete: 1 of 49.*{_FN_CIK}"
        ):
            source.check_failures()
    else:
        source.check_failures()


def test_filename_fetch_share_counts_only_ciks_that_sent_a_fetch(tmp_path: Path) -> None:
    """A fully cached CIK sends no filename request and is not in the share's
    denominator, so a mostly cached build cannot dilute an outage."""
    router = _fn_router()
    warm = _fn_source(tmp_path, router)
    warm.filename_listings(_FN_CIK)
    assert warm._filename_ciks_asked == {_FN_CIK}
    cached = _fn_source(tmp_path, router)
    cached.filename_listings(_FN_CIK)
    assert cached._filename_ciks_asked == set()


@pytest.mark.parametrize("workers", [1, 4])
def test_filename_fetch_stops_after_consecutive_failed_ciks(tmp_path: Path, workers: int) -> None:
    """#2934: in a full SEC outage the pass stops once
    `edgar.filename_fetch_outage_ciks` CIKs in a row failed past the
    retries, instead of retrying every remaining CIK; the raise fails the
    run closed, naming the outage. Each call here is one more failed CIK."""
    router = _fn_router()
    router.add(_fn_url(_FN_C, "index.json"), 503)
    source = _fn_source(
        tmp_path,
        router,
        filename_fetch_workers=workers,
        retry_max_attempts=1,
        filename_fetch_outage_ciks=3,
    )
    assert source.filename_listings(_FN_CIK) == []
    assert source.filename_listings(_FN_CIK) == []
    with pytest.raises(
        edgar_source_module.FilenameFetchOutageError,
        match=r"3 CIKs in a row.*edgar\.filename_fetch_outage_ciks.*HTTPStatusError",
    ):
        source.filename_listings(_FN_CIK)
    assert source.filename_incomplete_ciks == {_FN_CIK}
    stored = json.loads((tmp_path / "cache" / "filename" / "v1" / f"{_FN_CIK}.json").read_text())
    assert _FN_C not in stored["records"]  # the failed filing stays uncached


def test_filename_fetch_outage_streak_resets_on_an_answer(tmp_path: Path) -> None:
    """A CIK whose fetch answers ends the streak; a fully cached CIK sends
    nothing and leaves it as it is (it is no evidence either way)."""
    down = [True]
    router = _fn_router()
    url = _fn_url(_FN_C, "index.json")
    healthy = router._routes[url]

    def flaky(request: httpx.Request) -> httpx.Response:
        if down[0]:
            return httpx.Response(503, request=request)
        return cast(httpx.Response, healthy(request))

    router.add(url, flaky)
    source = _fn_source(tmp_path, router, retry_max_attempts=1, filename_fetch_outage_ciks=2)
    source.filename_listings(_FN_CIK)
    assert source._filename_failed_streak == 1
    down[0] = False
    source.filename_listings(_FN_CIK)
    assert source._filename_failed_streak == 0
    source._filename_failed_streak = 1
    source.filename_listings(_FN_CIK)  # fully cached now: nothing sent
    assert source._filename_failed_streak == 1


def test_filename_fetch_outage_ciks_defaults_and_refuses_zero() -> None:
    assert Settings(_env_file=None).edgar.filename_fetch_outage_ciks == 20
    with pytest.raises(ValueError):
        Settings(_env_file=None, edgar={"filename_fetch_outage_ciks": 0})


def _done(result: Any = None, error: BaseException | None = None) -> Any:
    future: Any = edgar_source_module.Future()
    if error is None:
        future.set_result(result)
    else:
        future.set_exception(error)
    return future


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", _fn_url(_FN_A, "index.json"))
    return httpx.HTTPStatusError("x", request=request, response=httpx.Response(status))


@pytest.mark.parametrize(
    ("error", "reusable"),
    [
        (None, True),
        (_status_error(404), True),
        (_status_error(410), True),
        (_status_error(500), True),
        (_status_error(503), True),
        (ValueError("malformed"), True),
        (httpx.ConnectError("down"), True),
        (_status_error(403), False),
        (_status_error(429), False),
    ],
)
def test_filename_prefetch_reuses_all_but_a_rate_limit_block(
    error: BaseException | None, reusable: bool
) -> None:
    """A block's `403`/`429` depends on the other threads (the shared block
    flag), so it is asked again in order; every other outcome is the one the
    sequential fetch would get, and is taken as it is."""
    assert edgar_source_module._prefetch_reusable(_done(error=error)) is reusable


@pytest.mark.parametrize("workers", [1, 4])
def test_filename_pool_a_block_waited_out_reads_as_the_sequential_fetch(
    tmp_path: Path, workers: int
) -> None:
    """A `403` block on one filing, waited out (`rate_limit_wait_seconds`),
    then served: the answer is the clean run's at either pool size."""
    router = _fn_router()
    url = _fn_url(_FN_C, "index.json")
    served = router._routes[url]
    calls = {"n": 0}

    def blocked_once(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(403) if calls["n"] == 1 else cast(httpx.Response, served(request))

    router.add(url, blocked_once)
    source = _fn_source(
        tmp_path, router, filename_fetch_workers=workers, rate_limit_wait_seconds=0.01
    )
    listings = source.filename_listings(_FN_CIK)
    clean = _fn_source(tmp_path / "clean", _fn_router(), filename_fetch_workers=1)
    assert listings == clean.filename_listings(_FN_CIK)
    assert source.failed_filings == 0


def test_a_cached_v5_cover_page_is_no_longer_served(settings: Settings) -> None:
    """T181 (#1541), T198: the caches went to version 6 when the owner backed
    `cover_split_contexts` out and to 7 when `rederive-1682` turned it back on,
    so a per-document cover page cached under v5 (or v6) is never served: it
    is fetched and parsed again."""
    assert (FSN_VERSION, COVER_VERSION) == (7, 7)
    accession = "0000320193-24-000123"
    for stale in (5, 6):
        old = Path(settings.edgar.cache_dir) / "cover" / f"v{stale}" / f"{accession}.json"
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text(
            json.dumps(
                {
                    "version": stale,
                    "accession": accession,
                    "cik": "0000320193",
                    "entity_cik": "0000320193",
                    "listings": [],
                    "facts": [],
                }
            )
        )
    source = _source(settings, EdgarRouter())
    assert source._load_cover_cache(accession) is None


def _seeded_store_settings(tmp_path: Path, clock: datetime) -> Settings:
    base = edgar_settings(tmp_path)
    settings = base.model_copy(
        update={"store": base.store.model_copy(update={"path": str(tmp_path / "store.duckdb")})}
    )
    conn = duckdb.connect(settings.store.path)
    schema.init_schema(conn)
    conn.execute(
        "INSERT INTO ingestion_runs (run_id, source, started_at, status, mode) "
        "VALUES ('seed', 'edgar_index', ?, 'ok', 'rebuild')",
        [clock],
    )
    conn.close()
    return settings


def test_released_repair_index_frees_the_store_and_reopens_for_the_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2822 safety: after the fetch pass a read-only open in this process
    succeeds (the master-retract dry run, the price read); a raw-source read
    meanwhile fails closed; the write step's raw reads (`chain_candidates`'
    form query) reopen the same table beside the writer, never the
    quarterly walk."""
    from tradepartner.store.db import StoreLockedError, open_for_write, open_read_only
    from tradepartner.store.master import SUCCESSOR_EVIDENCE_FORMS, _filing_index_for_forms

    settings = _seeded_store_settings(tmp_path, CLOCK)
    conn = duckdb.connect(settings.store.path)
    stored_index.insert_listings(
        conn,
        [
            stored_index.Listing(
                APPLE,
                "0000320193-26-000150",
                "8-K12B",
                "Apple",
                date(2026, 9, 24),
                CLOCK - timedelta(days=1),
                date(2026, 9, 24),
                True,
            ),
            stored_index.Listing(
                APPLE,
                "0000320193-26-000151",
                "10-K",
                "Apple",
                date(2026, 9, 24),
                CLOCK - timedelta(days=1),
                date(2026, 9, 24),
                True,
            ),
        ],
        CLOCK,
    )
    conn.close()
    source = EdgarFilingSource(settings, clock=lambda: CLOCK, prefer_stored_index=True)
    monkeypatch.setattr(source, "_rows", lambda *_args: pytest.fail("quarter walk"))
    before = _filing_index_for_forms(source, SUCCESSOR_EVIDENCE_FORMS)
    assert [entry.accession for entry in before] == ["0000320193-26-000150"]
    source.release_index()
    with open_read_only(settings) as read:
        assert read.execute("SELECT count(*) FROM ingestion_runs").fetchone() == (1,)
        with pytest.raises(StoreLockedError, match="store busy"):
            source.delistings()
    with open_for_write(settings):
        assert _filing_index_for_forms(source, SUCCESSOR_EVIDENCE_FORMS) == before
    source.close()


def _repair_index_source(tmp_path: Path) -> tuple[Settings, EdgarFilingSource]:
    """A seeded store with one listing and a `prefer_stored_index` source."""
    settings = _seeded_store_settings(tmp_path, CLOCK)
    conn = duckdb.connect(settings.store.path)
    stored_index.insert_listings(
        conn,
        [
            stored_index.Listing(
                APPLE,
                "0000320193-26-000151",
                "10-K",
                "Apple",
                date(2026, 9, 24),
                CLOCK - timedelta(days=1),
                date(2026, 9, 24),
                True,
            ),
        ],
        CLOCK,
    )
    conn.close()
    return settings, EdgarFilingSource(settings, clock=lambda: CLOCK, prefer_stored_index=True)


def test_repair_index_handle_does_not_lock_out_readers_during_the_fetch_pass(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#3626: the repair's stored-index handle is read-only for the fetch
    pass, so a read-only open (the dashboard, `paper run`, the dry run)
    succeeds while the handle is still held."""
    from tradepartner.store.db import open_read_only

    settings, source = _repair_index_source(tmp_path)
    monkeypatch.setattr(source, "_rows", lambda *_args: pytest.fail("quarter walk"))
    try:
        assert [entry.accession for entry in source.filing_index()] == ["0000320193-26-000151"]
        assert source._owned_index_conn is not None  # the handle is still held
        with open_read_only(settings) as read:
            assert read.execute("SELECT count(*) FROM ingestion_runs").fetchone() == (1,)
    finally:
        source.close()


def test_repair_index_first_open_inside_a_write_chunk_falls_back_to_the_writers_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#3626: a first open made while this process already holds the store
    read-write (inside a write chunk) takes the writer's mode, not a
    `StoreLockedError`; the process already holds the lock."""
    from tradepartner.store.db import open_for_write

    settings, source = _repair_index_source(tmp_path)
    monkeypatch.setattr(source, "_rows", lambda *_args: pytest.fail("quarter walk"))
    try:
        with open_for_write(settings):
            assert [entry.accession for entry in source.filing_index()] == ["0000320193-26-000151"]
    finally:
        source.close()


def test_pending_settle_check_uses_first_known_filed_on_quarter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Quant S1 (#2822): a filing of Apr 1 first listed by a quarterly file
    dated Mar 31 settles with Q2, not Q1, so a lagging submissions answer
    on Apr 5 writes no unstampable marker for the 13D or the Form 25."""
    settings = edgar_settings(tmp_path)
    settings = settings.model_copy(
        update={
            "events": settings.events.model_copy(
                update={"sec_forms_enabled": True, "sec_forms_backfill_start": date(2026, 1, 1)}
            )
        }
    )
    clock = datetime(2026, 4, 5, 16, tzinfo=UTC)
    source = EdgarFilingSource(settings, clock=lambda: clock)
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    rows = [
        ("0000000003", "SC 13D", "0000000003-26-000140"),
        ("0000000004", "25", "0000000005-26-000141"),
    ]
    conn.executemany(
        "INSERT INTO filing_index_pending "
        "(cik, accession, form, company_name, filed_on, listed_on) "
        "VALUES (?, ?, ?, 'Issuer', ?, ?)",
        [
            (cik, accession, form, date(2026, 4, 1), date(2026, 3, 31))
            for cik, form, accession in rows
        ],
    )
    source.use_index(conn)
    other = SubmissionRecord("0000000009-26-000001", "8-K", "x.htm", False, clock)
    monkeypatch.setattr(
        source,
        "_fetch_submissions",
        lambda _cik, _wanted: edgar_source_module._Submissions({other.accession: other}, [], clock),
    )
    monkeypatch.setattr(source, "_sgml_checked", lambda _cik, records: dict(records))
    cik_13d, _, accession_13d = rows[0]
    assert source.sec_form_stamp(cik_13d, accession_13d, date(2026, 4, 1)) is None
    assert accession_13d not in source._load_stamps(cik_13d)
    assert source.delistings() == []
    cik_25, _, accession_25 = rows[1]
    assert accession_25 not in source._load_stamps(cik_25)


# --- #2920: the per-CIK fallback groups the walked index once ---------------


class _CountingEntries(tuple[FilingIndexEntry, ...]):
    """The walked index, counting each full pass over it."""

    passes = 0

    def __iter__(self) -> Iterator[FilingIndexEntry]:
        type(self).passes += 1
        return super().__iter__()


def _interleaved_index(ciks: int, per_cik: int) -> list[FilingIndexEntry]:
    """`ciks * per_cik` entries in the walk's (accepted_at, accession, cik)
    order, each CIK's rows spread across the whole list."""
    start = datetime(2001, 1, 2, 14, 30, tzinfo=UTC)
    entries = [
        FilingIndexEntry(
            f"{c + 1:010d}",
            f"CO {c}",
            ("10-K", "8-K", "10-Q")[(c + n) % 3],
            f"{c + 1:010d}-{n // 100:02d}-{n:06d}",
            start + timedelta(minutes=n * ciks + (c * 7919) % ciks),
        )
        for c in range(ciks)
        for n in range(per_cik)
    ]
    return sorted(entries, key=lambda e: (e.accepted_at, e.accession, e.cik))


def test_per_cik_fallback_equals_the_full_index_filter_in_order(settings: Settings) -> None:
    """#2920: with no stored index, each CIK's rows are exactly the old
    `[e for e in filing_index() if e.cik == cik]`, in the same order, an
    unknown CIK has none, and a caller's edit never reaches the next read."""
    source = _source(settings, EdgarRouter())
    walked = _interleaved_index(ciks=60, per_cik=25)
    source._filing_index_entries = tuple(walked)
    for cik in sorted({e.cik for e in walked}):
        assert source.filing_index_for_cik(cik) == [e for e in walked if e.cik == cik]
    assert source.filing_index_for_cik("0000999999") == []
    first = walked[0].cik
    source.filing_index_for_cik(first).clear()
    assert source.filing_index_for_cik(first) == [e for e in walked if e.cik == first]


def test_per_cik_fallback_follows_a_rebuilt_index(settings: Settings) -> None:
    """#2920: the grouping is of the entries the source holds now; a rebuilt
    index (a new walk, `use_index`) is never answered from the old one."""
    source = _source(settings, EdgarRouter())
    walked = _interleaved_index(ciks=5, per_cik=4)
    source._filing_index_entries = tuple(walked)
    cik = walked[0].cik
    assert len(source.filing_index_for_cik(cik)) == 4
    kept = tuple(e for e in walked if e.cik != cik or e.form == "10-K")
    source._filing_index_entries = kept
    assert source.filing_index_for_cik(cik) == [e for e in kept if e.cik == cik]


def test_per_cik_fallback_on_the_real_walk_equals_the_filter(settings: Settings) -> None:
    """#2920: on the quarterly walk itself, every CIK's answer is the filter."""
    source = _source(settings, _router())
    entries = source.filing_index()
    assert entries
    for cik in {e.cik for e in entries}:
        assert source.filing_index_for_cik(cik) == [e for e in entries if e.cik == cik]


def test_per_cik_fallback_reads_the_whole_index_once_for_every_cik(settings: Settings) -> None:
    """#2920 (T323a regression): `classify._evidence` asks once per issuer CIK.
    With `edgar.incremental_index` off each ask copied and scanned the whole
    multi-million-row index, about 1.2 s per CIK over ~58k CIKs. 200k entries
    over 20k CIKs now take one pass, however many CIKs are asked."""
    source = _source(settings, EdgarRouter())
    walked = _interleaved_index(ciks=20_000, per_cik=10)
    _CountingEntries.passes = 0
    source._filing_index_entries = _CountingEntries(walked)
    ciks = sorted({e.cik for e in walked})
    answered = sum(len(source.filing_index_for_cik(cik)) for cik in ciks)
    assert answered == len(walked)
    assert _CountingEntries.passes == 1


# --- #2920: the stored index is read once per binding, not once per CIK -----


class _CountingConn:
    """A store connection counting each query the source sends it."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self._conn = conn
        self.queries = 0

    def execute(self, sql: str, params: Any = None) -> Any:
        self.queries += 1
        return self._conn.execute(sql, params or [])


_EXCHANGE = "0000000777"  # an exchange: files 25-NSEs listed under itself and the issuer


def _stored_index_fixture(ciks: int) -> tuple[duckdb.DuckDBPyConnection, list[str]]:
    """Issuers with 10-K/8-K/4 history, some delisted by the exchange's
    shared 25-NSE (the exchange's copy), a revision, filer-only CIKs and
    pending rows."""
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    names = [f"{9000 + c:010d}" for c in range(ciks)]
    listings: list[stored_index.Listing] = []
    for c, cik in enumerate(names):
        for n, form in enumerate(("10-K", "8-K", "4") if c % 5 else ("SC 13D", "4")):
            on = date(2026, 9, 1) + timedelta(days=(c + n) % 20)
            listings.append(
                stored_index.Listing(
                    cik,
                    f"{cik}-26-{n:06d}",
                    form,
                    f"Co {c}",
                    on,
                    datetime(2026, 9, 1, 14, tzinfo=UTC) + timedelta(minutes=(c * 37 + n) % 900),
                    on,
                    True,
                    n,
                )
            )
        if c % 7 == 3:
            accession = f"{_EXCHANGE}-26-{c:06d}"
            for position, listed in enumerate((_EXCHANGE, cik)):
                listings.append(
                    stored_index.Listing(
                        listed,
                        accession,
                        "25-NSE",
                        "Exchange" if listed == _EXCHANGE else f"Co {c}",
                        date(2026, 9, 21),
                        datetime(2026, 9, 21, 15, tzinfo=UTC),
                        date(2026, 9, 21),
                        True,
                        position,
                    )
                )
    stored_index.insert_listings(conn, listings, CLOCK - timedelta(days=2))
    revised = [
        replace(row, filed_on=row.filed_on + timedelta(days=1), listed_on=date(2026, 9, 23))
        for row in listings[:: max(1, len(listings) // 10)]
    ]
    stored_index.insert_listings(conn, revised, CLOCK - timedelta(days=1))
    conn.executemany(
        "INSERT INTO filing_index_pending "
        "(cik, accession, form, company_name, filed_on, listed_on) "
        "VALUES (?, ?, ?, 'Issuer', ?, ?)",
        [
            (cik, f"{cik}-26-{900:06d}", "10-K", date(2026, 9, 24), date(2026, 9, 24))
            for cik in names[1::9]
        ],
    )
    return conn, [*names, _EXCHANGE]


def _stored_answers(source: EdgarFilingSource, ciks: list[str]) -> list[Any]:
    return [
        (
            cik,
            source.filing_index_for_cik(cik),
            source._index_for_cik(cik, first=True),
            source._is_issuer_cik(cik),
        )
        for cik in ciks
    ]


def test_stored_reads_in_one_scan_equal_the_per_cik_reads(tmp_path: Path) -> None:
    """#2920: the one-scan reads give every CIK exactly what reading it alone
    gives (rows, order, issuer rule, the exchange's 25-NSE copy dropped), and
    the full history equals the per-CIK answers."""
    settings = edgar_settings(tmp_path)
    conn, ciks = _stored_index_fixture(60)
    fresh = stored_index.Listing(
        ciks[2], f"{ciks[2]}-26-000500", "8-K", "Co 2", CLOCK.date(), CLOCK, CLOCK.date(), True
    )
    bulk = EdgarFilingSource(settings, clock=lambda: CLOCK)
    bulk.use_index(conn, [fresh])
    alone = EdgarFilingSource(settings, clock=lambda: CLOCK)
    alone.use_index(conn, [fresh], touched_ciks=frozenset())  # every CIK read by itself
    expected = _stored_answers(alone, ciks)
    assert _stored_answers(bulk, ciks) == expected
    assert any(not issuer for *_, issuer in expected) and any(e[1] for e in expected)
    shared = [e for e in bulk.filing_index() if e.form == "25-NSE"]
    assert shared and all(e.cik != _EXCHANGE for e in shared)
    for accession in {e.accession for e in shared}:
        assert bulk._table_ciks_of(accession) == {
            row.cik for row in stored_index.accession_listing_order(conn, accession, CLOCK)
        }
    walked = bulk.filing_index()
    for cik in ciks:
        assert [e for e in walked if e.cik == cik] == alone.filing_index_for_cik(cik)
    assert sorted(bulk.unstamped_filings, key=lambda r: r.accession) == sorted(
        alone._pending_rows(), key=lambda r: r.accession
    )


def test_a_touched_binding_reads_its_touched_issuers_in_one_scan(tmp_path: Path) -> None:
    """#2920: an incremental binding reads its touched issuers together and
    any other CIK alone, never the whole table for a few CIKs."""
    settings = edgar_settings(tmp_path)
    conn, ciks = _stored_index_fixture(40)
    counting = _CountingConn(conn)
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    touched = frozenset(ciks[:10])
    source.use_index(cast(duckdb.DuckDBPyConnection, counting), touched_ciks=touched)
    for cik in sorted(touched):
        source.filing_index_for_cik(cik)
    after_touched = counting.queries
    source.filing_index_for_cik(ciks[21])
    assert source._stored.loaded >= touched & source._stored_issuer_ciks()
    assert ciks[30] not in source._stored.loaded
    assert counting.queries > after_touched  # the untouched CIK was read alone


@pytest.mark.parametrize("ciks", [50, 500])
def test_stored_form_reads_order_shared_accessions_in_one_scan(
    tmp_path: Path, ciks: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2921: `filing_index_for_forms` and the delisting read ordered each
    accession shared by more than one CIK (every exchange 25-NSE pair) with
    its own `accession_listing_order` scan. Now one scan per read, same rows."""
    settings = edgar_settings(tmp_path)
    conn, _names = _stored_index_fixture(ciks)
    fresh = stored_index.Listing(
        _EXCHANGE,
        f"{_EXCHANGE}-26-000003",
        "25-NSE",
        "Exchange",
        CLOCK.date(),
        CLOCK,
        CLOCK.date(),
        True,
        9,
    )  # an uncommitted copy of a stored shared accession
    forms = {"25-NSE", "10-K", "SC 13D"}

    def answers(source: EdgarFilingSource) -> list[Any]:
        return [
            source.filing_index_for_forms(forms),
            source._stored_form_rows(forms, first=False),
            source._stored_form_rows({"25", "25-NSE"}, first=True),
        ]

    old = EdgarFilingSource(settings, clock=lambda: CLOCK)
    old.use_index(conn, [fresh])
    with monkeypatch.context() as patched:  # the pre-#2921 read: one scan per accession
        patched.setattr(
            stored_index,
            "accession_listing_orders",
            lambda c, accessions, t: {
                a: rows
                for a in accessions
                if (rows := stored_index.accession_listing_order(c, a, t))
            },
        )
        expected = answers(old)
    counting = _CountingConn(conn)
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    source.use_index(cast(duckdb.DuckDBPyConnection, counting), [fresh])
    assert answers(source) == expected
    shared = {r.accession for r in expected[1] if r.form == "25-NSE"}
    assert len(shared) >= ciks // 7
    # 17 at either size: a form scan per form, one order scan per read. It was
    # those plus one scan per shared accession per read (about ciks / 7 each).
    assert counting.queries <= 20, counting.queries


@pytest.mark.parametrize("ciks", [50, 500])
def test_stored_per_cik_reads_take_a_fixed_number_of_queries(tmp_path: Path, ciks: int) -> None:
    """#2920 (T323a): once T324 seeds the table, every `cik=` read is a scan
    of ~15M rows, and `classify._evidence`, `_read_stamps` and the full
    history asked one or more per CIK (~58k). The queries per run no longer
    grow with the CIK count."""
    settings = edgar_settings(tmp_path)
    conn, names = _stored_index_fixture(ciks)
    counting = _CountingConn(conn)
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    source.use_index(cast(duckdb.DuckDBPyConnection, counting))
    issuers = 0
    for cik in names:
        source.filing_index_for_cik(cik)
        if source._is_issuer_cik(cik):  # a filer-only CIK is still read alone
            issuers += 1
            source._index_for_cik(cik, first=True)
    source.filing_index()
    assert issuers > ciks // 2
    assert counting.queries <= 10, counting.queries  # was 337 (50 CIKs), 3,280 (500)


def _first_known_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    real = stored_index.first_known

    def spy(conn: Any, t: datetime, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return real(conn, t, **kwargs)

    monkeypatch.setattr(stored_index, "first_known", spy)
    return calls


def test_preload_first_known_reads_every_asked_cik_in_one_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fetch pass preloads the master's CIKs: the stamps of non-issuer and
    unknown CIKs equal the per-CIK reads, with no single-CIK scan, and a row
    known after `now` is never seen."""
    settings = edgar_settings(tmp_path)
    conn, names = _stored_index_fixture(60)
    late = f"{9999:010d}"
    stored_index.insert_listings(
        conn,
        [
            stored_index.Listing(
                late,
                f"{late}-26-000001",
                "10-K",
                "Late",
                date(2026, 9, 5),
                CLOCK + timedelta(days=1),  # accepted, so known, after the clock
                date(2026, 9, 5),
                True,
                0,
            )
        ],
        CLOCK + timedelta(days=1),  # known after the clock
    )
    asked = [*names, late, f"{1234:010d}"]  # a CIK with no rows, one known too late
    alone = EdgarFilingSource(settings, clock=lambda: CLOCK)
    alone.use_index(conn, touched_ciks=frozenset())  # every CIK read by itself
    expected = [alone._index_for_cik(cik, first=True) for cik in asked]

    calls = _first_known_calls(monkeypatch)
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    source.use_index(conn)
    source.preload_first_known(asked)
    assert [source._index_for_cik(cik, first=True) for cik in asked] == expected
    assert any(not source._is_issuer_cik(cik) for cik in names)  # non-issuers are in it
    assert [c for c in calls if "cik" in c] == []
    assert source._stored.loaded >= set(asked)
    assert source._index_for_cik(late, first=True) == []  # no look-ahead
    assert source._index_for_cik(f"{1234:010d}", first=True) == []


def test_preload_first_known_without_an_index_is_a_noop(tmp_path: Path) -> None:
    source = EdgarFilingSource(edgar_settings(tmp_path), clock=lambda: CLOCK)
    source._index_checked = True
    source.preload_first_known(["0000000001"])
    assert source._stored.loaded == set()


def test_first_known_rows_equal_the_driver_built_rows() -> None:
    """#4009: `first_known` reads UTC timestamps without pytz; every row equals
    the one the driver's TIMESTAMPTZ path gives, field by field, offset included."""
    conn, names = _stored_index_fixture(60)
    conn.execute("SET TimeZone='UTC'")
    base = (
        "WITH ranked AS (SELECT *, row_number() OVER (PARTITION BY cik, accession "
        "ORDER BY known_at ASC) AS rn FROM filing_index WHERE known_at <= ?{} ) "
        f"SELECT {stored_index._SELECT} FROM ranked WHERE rn = 1" + stored_index._ORDER
    )
    cases: list[tuple[dict[str, Any], str, list[Any]]] = [
        ({}, "", []),
        ({"ciks": names}, " AND cik IN (SELECT unnest(?::VARCHAR[]))", [sorted(names)]),
        ({"cik": names[3]}, " AND cik = ?", [names[3]]),
        ({"form": "10-K"}, " AND form = ?", ["10-K"]),
    ]
    for kwargs, clause, params in cases:
        new = stored_index.first_known(conn, CLOCK, **kwargs)
        old = stored_index._rows(conn, base.format(clause), [CLOCK, *params])
        assert new and new == old
        assert [
            (r.accepted_at.isoformat(), r.known_at.isoformat(), r.ingested_at.isoformat())
            for r in new
        ] == [
            (r.accepted_at.isoformat(), r.known_at.isoformat(), r.ingested_at.isoformat())
            for r in old
        ]


def test_gc_paused_restores_the_collector() -> None:
    import gc

    from tradepartner.ingest import _gc_paused

    assert gc.isenabled()
    with _gc_paused():
        assert not gc.isenabled()
    assert gc.isenabled()
    gc.disable()
    try:
        with _gc_paused():
            pass
        assert not gc.isenabled()
    finally:
        gc.enable()


#: #4085's delisting index: (lister CIK, accession, form, list position).
_TOUCHED, _SHARED_FIRST, _OTHER, _EXCHANGE = "0000000001", "0000000009", "0000000005", "0000000007"
_OWN, _SHARED, _ELSE = "0000000001-26-000001", "0000000009-26-000001", "0000000005-26-000001"
_EXCHANGE_ONLY, _CACHED_ELSEWHERE = "0000000007-26-000001", "0000000005-26-000002"
_FAILING = "0000000005-26-000003"
_LISTINGS = (
    (_TOUCHED, _OWN, "25", 0),
    (_SHARED_FIRST, _SHARED, "25", 0),
    (_TOUCHED, _SHARED, "25", 1),
    (_OTHER, _ELSE, "25", 0),
    (_EXCHANGE, _EXCHANGE_ONLY, "25-NSE", 0),  # only the exchange lists it
    (_OTHER, _CACHED_ELSEWHERE, "25", 0),
    (_OTHER, _FAILING, "25", 0),
)
#: The issuer each document names (the parser reads it from the XML, not the index).
_ISSUER = {_EXCHANGE_ONLY: _TOUCHED, _CACHED_ELSEWHERE: _TOUCHED}


def _delisting_index(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **bind: Any
) -> tuple[EdgarFilingSource, list[str]]:
    """#4085's index: the touched CIK's own Form 25; one CIK 9 lists first and the
    touched CIK second; an untouched CIK's own; an exchange-only 25-NSE whose
    document names the touched CIK; an untouched CIK's Form 25 whose cached parse
    names the touched CIK; and an untouched CIK's Form 25 in the failure store.
    Returns the source bound with `bind` and the CIKs whose stamps were loaded."""
    settings = edgar_settings(tmp_path)
    source = EdgarFilingSource(settings, clock=lambda: CLOCK)
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    rows = [
        stored_index.Listing(
            cik,
            accession,
            form,
            "Issuer",
            date(2026, 9, 24),
            CLOCK - timedelta(days=1),
            date(2026, 9, 24),
            True,
            position,
        )
        for cik, accession, form, position in _LISTINGS
    ]
    stored_index.insert_listings(conn, rows, CLOCK)
    for cik in {row.cik for row in rows}:
        source._save_stamps(
            cik,
            {
                row.accession: SubmissionRecord(
                    row.accession, row.form, "form25.xml", False, row.accepted_at
                )
                for row in rows
                if row.cik == cik
            },
        )
    accepted = CLOCK - timedelta(days=1)
    source._save_delisting_cache(
        _CACHED_ELSEWHERE,
        DelistingFiling(_TOUCHED, "25", "Common", "NYSE", _CACHED_ELSEWHERE, accepted),
    )
    source._failed_filings_cache = {
        _FAILING: {
            "error_class": "ValueError",
            "base_form": "25",
            "message_hash": "x",
            "message": "m",
            "count": 1,
            "last_counted_day": "2026-09-20",
            "accepted": False,
            "kind": "fetch",
        }
    }
    source.use_index(conn, **bind)
    monkeypatch.setattr(
        source,
        "_fetch_delisting",
        lambda cik, accession, form, _document, accepted: DelistingFiling(
            _ISSUER.get(accession, cik), form, "Common", "NYSE", accession, accepted
        ),
    )
    loaded: list[str] = []
    load = source._load_stamps

    def counted(cik: str) -> Any:
        loaded.append(cik)
        return load(cik)

    monkeypatch.setattr(source, "_load_stamps", counted)
    return source, loaded


def test_a_touched_only_binding_returns_every_row_naming_a_touched_cik(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#4085: maintain's batch binding (`touched_only`) returns exactly the rows an
    unrestricted pass returns for its CIKs, by the rule `_Recorded` keeps them
    (`row.cik` touched): its own Form 25, an exchange-only 25-NSE whose document
    names it, and a Form 25 another CIK lists whose cached parse names it. The
    shared accession is still served from its first-listed CIK, and an
    untouched CIK's own Form 25 is never stamped."""
    touched = frozenset({_TOUCHED})
    full, _ = _delisting_index(monkeypatch, tmp_path / "full")
    batch, loaded = _delisting_index(
        monkeypatch, tmp_path / "batch", touched_ciks=touched, touched_only=True
    )
    expected = [row for row in full.delistings() if row.cik in touched]
    got = [row for row in batch.delistings() if row.cik in touched]
    assert got == expected
    assert {row.accession for row in got} == {_OWN, _EXCHANGE_ONLY, _CACHED_ELSEWHERE}
    served = {row.accession: row.cik for row in batch.delistings()}
    assert served[_SHARED] == _SHARED_FIRST
    assert _ELSE not in served
    # The failure store's accession is still stamped (its bookkeeping is unchanged).
    assert _OTHER in loaded
    assert batch._pre_floor_accessions == full._pre_floor_accessions


def test_a_touched_only_binding_skips_untouched_accessions_it_cannot_need(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#4085: with no failure-store entry and no cached parse naming the batch, an
    untouched CIK's own delisting is never stamped by a `touched_only` binding."""
    batch, loaded = _delisting_index(
        monkeypatch,
        tmp_path / "batch",
        touched_ciks=frozenset({_TOUCHED}),
        touched_only=True,
    )
    batch._failed_filings_cache = {}
    (
        Path(batch._settings.edgar.cache_dir) / "delisting" / "v1" / f"{_CACHED_ELSEWHERE}.json"
    ).unlink()
    batch.delistings()
    assert _OTHER not in loaded
    assert set(loaded) == {_TOUCHED, _SHARED_FIRST, _EXCHANGE}


def test_a_touched_binding_without_touched_only_reads_every_delisting_as_before(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#4085: the nightly's touched binding is unchanged: every delisting CIK is
    stamped, and the rows and counters equal an unrestricted binding's."""
    full, _ = _delisting_index(monkeypatch, tmp_path / "full")
    nightly, loaded = _delisting_index(
        monkeypatch, tmp_path / "nightly", touched_ciks=frozenset({_TOUCHED})
    )
    assert nightly.delistings() == full.delistings()
    assert _OTHER in loaded
    counters = ("pre_xml_delistings", "pre_floor_delistings", "unstamped_delistings")
    assert [getattr(nightly, c) for c in counters] == [getattr(full, c) for c in counters]
    with pytest.raises(ValueError):
        nightly.use_index(duckdb.connect(":memory:"), touched_only=True)


def test_delisting_acceptance_cursor_precedes_document_scan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source, loaded = _delisting_index(monkeypatch, tmp_path)
    assert source.delistings(CLOCK - timedelta(hours=12)) == []
    assert loaded == []


def test_delisting_accession_scope_fetches_only_selected_document(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source, loaded = _delisting_index(monkeypatch, tmp_path)
    assert [row.accession for row in source.delistings(accessions={_OWN})] == [_OWN]
    assert loaded == [_TOUCHED]


def test_nightly_delisting_cursor_skips_historical_documents(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source, loaded = _delisting_index(monkeypatch, tmp_path)
    source.use_delisting_cursor(CLOCK)
    assert source.delistings() == []
    assert loaded == []


def test_nightly_reused_episode_is_visible_only_after_its_known_at(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source, _ = _delisting_index(monkeypatch, tmp_path)
    assert source._index_conn is not None
    late = CLOCK + timedelta(days=1)
    source._index_conn.execute(
        "INSERT INTO delistings VALUES (?, '25', 'Common', 'NYSE', ?, ?, ?, ?, 'edgar', 'filing')",
        [_TOUCHED, CLOCK - timedelta(days=1), date(2026, 10, 4), late, late],
    )
    source.use_delisting_cursor(CLOCK)
    assert source.delistings() == []
    source._clock = lambda: late
    assert [(row.cik, row.accepted_at) for row in source.delistings()] == [
        (_TOUCHED, CLOCK - timedelta(days=1))
    ]


def test_nightly_cursor_reads_form25_indexed_after_acceptance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source, _ = _delisting_index(monkeypatch, tmp_path)
    assert source._index_conn is not None
    late = CLOCK + timedelta(days=1)
    accession = "0000000001-26-000099"
    accepted = CLOCK - timedelta(days=2)
    stored_index.insert_listings(
        source._index_conn,
        [
            stored_index.Listing(
                _TOUCHED,
                accession,
                "25",
                "Issuer",
                accepted.date(),
                accepted,
                late.date(),
                True,
            )
        ],
        late,
    )
    source._save_stamps(
        _TOUCHED,
        {accession: SubmissionRecord(accession, "25", "form25.xml", False, accepted)},
    )
    source._save_delisting_cache(
        accession, DelistingFiling(_TOUCHED, "25", "Common", "NYSE", accession, accepted)
    )
    source._clock = lambda: late
    source.use_delisting_cursor(CLOCK)
    assert accession in {row.accession for row in source.delistings()}


def test_nightly_cursor_retries_unresolved_form25_on_touched_cik(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source, _ = _delisting_index(monkeypatch, tmp_path, touched_ciks=frozenset({_TOUCHED}))
    source.use_delisting_cursor(CLOCK)
    assert _OWN in {row.accession for row in source.delistings()}


def test_nightly_cursor_preserves_stored_form25_accession_for_master(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source, _ = _delisting_index(monkeypatch, tmp_path, touched_ciks=frozenset({_TOUCHED}))
    assert source._index_conn is not None
    accession = "0000000001-26-000099"
    accepted = CLOCK - timedelta(days=2)
    stored_index.insert_listings(
        source._index_conn,
        [
            stored_index.Listing(
                _TOUCHED,
                accession,
                "25",
                "Issuer",
                accepted.date(),
                accepted,
                CLOCK.date(),
                True,
            )
        ],
        CLOCK,
    )
    source._index_conn.execute(
        "INSERT INTO delistings VALUES (?, '25', 'Common', 'NYSE', ?, ?, ?, ?, 'edgar', 'filing')",
        [_TOUCHED, accepted, date(2026, 10, 4), CLOCK, CLOCK],
    )
    source.use_delisting_cursor(CLOCK)
    assert accession in {row.accession for row in source.delistings()}


def test_nightly_reuses_only_latest_delisting_revision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source, _ = _delisting_index(monkeypatch, tmp_path, touched_ciks=frozenset({_TOUCHED}))
    assert source._index_conn is not None
    later = CLOCK + timedelta(days=1)
    accession = "0000000001-26-000099"
    accepted = CLOCK - timedelta(days=2)
    stored_index.insert_listings(
        source._index_conn,
        [
            stored_index.Listing(
                _TOUCHED,
                accession,
                "25",
                "Issuer",
                accepted.date(),
                accepted,
                CLOCK.date(),
                True,
            )
        ],
        CLOCK,
    )
    for known, effective in ((CLOCK, date(2026, 10, 4)), (later, date(2026, 10, 5))):
        source._index_conn.execute(
            "INSERT INTO delistings VALUES (?, '25', 'Common', 'NYSE', ?, ?, ?, ?, "
            "'edgar', 'filing')",
            [_TOUCHED, accepted, effective, known, later],
        )
    source._clock = lambda: later
    source.use_delisting_cursor(later)
    rows = [row for row in source.delistings() if row.accession == accession]
    assert len(rows) == 1
    assert rows[0].effective_on == date(2026, 10, 5)


def test_paired_8a_document_names_new_exchange_for_form25(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source, _ = _delisting_index(monkeypatch, tmp_path)
    assert source._index_conn is not None
    registration = "0000000001-26-000002"
    stored_index.insert_listings(
        source._index_conn,
        [
            stored_index.Listing(
                _TOUCHED,
                registration,
                "8-A12B",
                "Issuer",
                date(2026, 9, 24),
                CLOCK - timedelta(days=1),
                date(2026, 9, 24),
                True,
            )
        ],
        CLOCK,
    )
    filings = source.delistings(accessions={_OWN})
    monkeypatch.setattr(
        source,
        "_read_stamps",
        lambda _cik: {
            registration: SubmissionRecord(
                registration, "8-A12B", "registration.htm", False, CLOCK - timedelta(days=1)
            )
        },
    )
    document = tmp_path / "registration.htm"
    document.write_text(
        "<p>Securities to be registered pursuant to Section 12(b) of the Act:</p>"
        "<table><tr><td>Common Stock</td><td>The Nasdaq Stock Market LLC</td></tr></table>"
        "<p>If this form relates to the registration...</p>"
        "<p>The issuer confirms the transfer of the listing from NYSE to Nasdaq.</p>"
    )
    monkeypatch.setattr(edgar_raw, "download_filing_file", lambda *args, **kwargs: document)
    found = source.transfer_registrations(filings)
    assert [(row.form25_accession, row.exchange) for row in found] == [(_OWN, "NASDAQ")]
