"""Tests for single-session ingest (spec reqs 1, 9, 10; plan T16).

Scenarios run `ingest_session` against a real DuckDB file under `tmp_path`,
with a `FixtureFilingSource` of synthetic filings and `_Prices`, a stub
`PriceSource` whose bars, omissions and failures each test states.
"""

from __future__ import annotations

import csv
import fcntl
import gzip
import hashlib
import json
import os
import subprocess
import sys
import textwrap
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import duckdb
import httpx
import pytest
from pydantic import SecretStr

from tradepartner import ingest as ingest_module
from tradepartner.adapters.alpaca_raw import AssetsFetch
from tradepartner.adapters.edgar import (
    StatementConflict,
    UnstampedFiling,
    parse_form4,
    parse_statement_facts,
)
from tradepartner.adapters.edgar_insider_bulk import BulkAccession, InsiderBulk
from tradepartner.adapters.edgar_source import (
    EdgarFilingSource,
    FilingFailuresError,
    SubmissionRecord,
)
from tradepartner.adapters.edgar_validation import InputValidationError, ValidationFailures
from tradepartner.adapters.filings import (
    CompanySnapshotEntry,
    CoverListing,
    CoverPage,
    DelistingFiling,
    FactRecord,
    FilenameListing,
    FilingEvent,
    FilingHeader,
    FilingIndexEntry,
    FilingSource,
    SecFormFiling,
    StatementFactRecord,
)
from tradepartner.adapters.fixture_filings import FixtureFilingSource
from tradepartner.adapters.fixture_rates import FixtureRateSource
from tradepartner.adapters.form4_bulk_route import BulkRouteResult
from tradepartner.adapters.prices import (
    ActionType,
    Bar,
    CorporateAction,
    PriceSource,
    action_first_seen_known_at,
    bar_known_at,
)
from tradepartner.adapters.rates import RateObservation, rate_known_at
from tradepartner.calendar import all_sessions
from tradepartner.config import BorrowConfig, Settings, secret_values
from tradepartner.health import (
    NON_OVERLAPPING_LISTINGS,
    filing_event_counts,
    integrity_checks,
    statement_counts,
)
from tradepartner.ingest import (
    DARK,
    FACT_NAMES,
    FAILED,
    LOCKED,
    OK,
    SKIPPED,
    STALE,
    STALE_LISTINGS,
    ConflictKey,
    IngestResult,
    SourceRun,
    StatementCounts,
    StatementKey,
    StatementVintage,
    _add_rows,
    _build_filings,
    _fetched,
    _ingest_filings,
    _may_count,
    _prefetch,
    _Recorded,
    _types_known,
    expected_session,
    fact_rows,
    ingest_session,
    insert_statement_frame,
    statement_fact_rows,
    statement_frame,
)
from tradepartner.progress import Progress
from tradepartner.store.asof import (
    ASSETS_SOURCE,
    facts_as_of,
    live_actions_as_of,
    prices_as_of,
    statement_facts_as_of,
)
from tradepartner.store.build_fingerprint import build_fingerprint
from tradepartner.store.classify import build_classifications, classifications_as_of
from tradepartner.store.db import insert_row, open_for_write
from tradepartner.store.filing_index import FilingRow
from tradepartner.store.filing_index import by_cik as stored_index_by_cik
from tradepartner.store.master import Chain, MasterBuild, build_chains, build_master, security_cik
from tradepartner.store.retraction import retraction
from tradepartner.store.schema import init_schema


def test_older_store_ingest_refusal_creates_no_run(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from tradepartner import cli
    from tradepartner.store import schema

    with open_for_write(settings) as conn:
        init_schema(conn)
        conn.execute("UPDATE schema_version SET version = ?", [schema.CURRENT_SCHEMA_VERSION - 1])
    monkeypatch.setattr(schema, "_ALLOW_MIGRATION", False)
    monkeypatch.setattr(cli, "_missing_secrets", lambda *_: [])
    from tradepartner.store import backup

    def refuse(_settings: Settings) -> None:
        raise backup.BackupError("copy refused")

    monkeypatch.setattr(backup, "check_backup_disk_space", refuse)
    result = CliRunner().invoke(
        cli.make_app(settings=lambda: settings), ["ingest", "--source", "fred"]
    )
    assert result.exit_code != 0
    assert "copy refused" in result.output
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM ingestion_runs").fetchone() == (0,)


def test_openfigi_revisions_errors_and_unmapped(settings: Settings) -> None:
    from tradepartner.store.registry import data_vintage

    enabled = settings.model_copy(
        update={"openfigi": settings.openfigi.model_copy(update={"enabled": True})}
    )
    t0 = datetime(2026, 10, 15, 20, tzinfo=UTC)
    with open_for_write(enabled) as conn:
        init_schema(conn)
        conn.execute(
            "CREATE TEMP TABLE figi_jobs AS SELECT * FROM (VALUES "
            "('S1', 'VZ'), ('S2', 'BF.B'), ('S3', 'CRH')) AS v(sid, ticker)"
        )
        conn.execute(
            "INSERT INTO securities (security_id, cik, name, benchmark, known_at, "
            "ingested_at, source, provenance) "
            "SELECT sid, sid, sid, FALSE, ?, ?, 'test', 'filing' FROM figi_jobs",
            [t0, t0],
        )
        conn.execute(
            "INSERT INTO listings (security_id, ticker, exchange, valid_from, known_at, "
            "ingested_at, source, provenance) "
            "SELECT sid, ticker, 'NYSE', DATE '2025-01-01', ?, ?, 'test', 'filing' FROM figi_jobs",
            [t0, t0],
        )
        conn.execute(
            "INSERT INTO prices_daily (security_id, session, open, high, low, close, "
            "volume, known_at, ingested_at, source, provenance) "
            "SELECT sid, DATE '2026-10-15', 10, 11, 9, 10, 1000, ?, ?, "
            "'test', 'bar' FROM figi_jobs",
            [t0, t0],
        )
        before = data_vintage(conn, datetime(2026, 10, 16, 23, tzinfo=UTC))

    calls = [0]
    response_type = ["Common Stock"]
    stamp_override: list[datetime | None] = [None]
    s3_maps = [False]

    def fake_mapping(
        tickers: list[str], _config: object, **_kwargs: object
    ) -> list[tuple[list[object], datetime, datetime]]:
        assert tickers == ["VZ", "BF/B", "CRH"]
        calls[0] += 1
        stamp = stamp_override[0] or datetime(2026, 10, 16, 20, tzinfo=UTC) + timedelta(
            minutes=calls[0]
        )
        item = {
            "figi": "BBG1",
            "compositeFIGI": "BBG1",
            "exchCode": "US",
            "securityType": response_type[0],
        }
        payload = [
            {"data": [item]},
            {"error": "per-job failure"},
            {"data": [{**item, "figi": "BBG3", "securityType": "ADR"}]}
            if s3_maps[0]
            else {"warning": "No identifier found."},
        ]
        return [(payload, stamp, stamp + timedelta(seconds=1))]

    now = datetime(2026, 10, 16, 21, tzinfo=UTC)
    for expected in (2, 0, 1):
        if calls[0] == 2:
            response_type[0] = "Medium Term Note"
        result = ingest_module.ingest_openfigi(enabled, clock=lambda: now, mapping=fake_mapping)
        assert len(result.runs) == 1
        assert result.runs[0].rows_added == expected
        assert "unmapped=1; errors=1" in result.runs[0].message
    with open_for_write(enabled) as conn:
        rows = conn.execute(
            "SELECT security_type, known_at, ingested_at FROM openfigi_types "
            "WHERE security_id = 'S1' ORDER BY known_at"
        ).fetchall()
        assert [row[0] for row in rows] == ["Common Stock", "Medium Term Note"]
        assert all(row[1] <= row[2] for row in rows)
        assert rows[0][1] > datetime(2026, 10, 16, 20, 1, tzinfo=UTC)
        assert rows[1][1] > datetime(2026, 10, 16, 20, 3, tzinfo=UTC)
        # S3 never mapped: one stored `mapped = FALSE` row; S2 (per-job error) none.
        assert conn.execute(
            "SELECT security_id, mapped, figi FROM openfigi_types WHERE security_id <> 'S1'"
        ).fetchall() == [("S3", False, "")]
        assert data_vintage(conn, datetime(2026, 10, 16, 23, tzinfo=UTC)) == before
        assert conn.execute(
            "SELECT count(*) FROM ingestion_runs WHERE source='openfigi'"
        ).fetchone() == (3,)
    stamp_override[0] = datetime(2026, 10, 16, 20, 2, tzinfo=UTC)
    response_type[0] = "Preferred Stock"
    failed = ingest_module.ingest_openfigi(enabled, clock=lambda: now, mapping=fake_mapping)
    assert failed.runs[0].status == FAILED
    with open_for_write(enabled) as conn:
        assert conn.execute("SELECT COUNT(*) FROM openfigi_types").fetchone() == (3,)
    # S3 starts mapping (a row), then stops mapping again (another row): the
    # latest state is stored, not a stale type.
    stamp_override[0] = None
    response_type[0] = "Medium Term Note"
    s3_maps[0] = True
    calls[0] = 10
    assert (
        ingest_module.ingest_openfigi(enabled, clock=lambda: now, mapping=fake_mapping)
        .runs[0]
        .rows_added
        == 1
    )
    s3_maps[0] = False
    calls[0] = 20
    assert (
        ingest_module.ingest_openfigi(enabled, clock=lambda: now, mapping=fake_mapping)
        .runs[0]
        .rows_added
        == 1
    )
    with open_for_write(enabled) as conn:
        assert conn.execute(
            "SELECT mapped, figi FROM openfigi_types WHERE security_id = 'S3' ORDER BY known_at"
        ).fetchall() == [(False, ""), (True, "BBG3"), (False, "")]


def test_openfigi_partial_run_writes_the_prefix_only(settings: Settings) -> None:
    from tradepartner.adapters.openfigi_raw import OpenfigiPartialError

    enabled = settings.model_copy(
        update={"openfigi": settings.openfigi.model_copy(update={"enabled": True})}
    )
    t0 = datetime(2026, 10, 15, 20, tzinfo=UTC)
    with open_for_write(enabled) as conn:
        init_schema(conn)
        conn.execute(
            "CREATE TEMP TABLE figi_jobs AS SELECT * FROM (VALUES "
            "('S1', 'VZ'), ('S2', 'BAC'), ('S3', 'CRH')) AS v(sid, ticker)"
        )
        conn.execute(
            "INSERT INTO securities (security_id, cik, name, benchmark, known_at, "
            "ingested_at, source, provenance) "
            "SELECT sid, sid, sid, FALSE, ?, ?, 'test', 'filing' FROM figi_jobs",
            [t0, t0],
        )
        conn.execute(
            "INSERT INTO listings (security_id, ticker, exchange, valid_from, known_at, "
            "ingested_at, source, provenance) "
            "SELECT sid, ticker, 'NYSE', DATE '2025-01-01', ?, ?, 'test', 'filing' FROM figi_jobs",
            [t0, t0],
        )
        conn.execute(
            "INSERT INTO prices_daily (security_id, session, open, high, low, close, "
            "volume, known_at, ingested_at, source, provenance) "
            "SELECT sid, DATE '2026-10-15', 10, 11, 9, 10, 1000, ?, ?, "
            "'test', 'bar' FROM figi_jobs",
            [t0, t0],
        )

    def fake_mapping(
        tickers: list[str], _config: object, **_kwargs: object
    ) -> list[tuple[list[object], datetime, datetime]]:
        assert len(tickers) == 3
        stamp = datetime(2026, 10, 16, 20, tzinfo=UTC)
        item = {"figi": "BBG1", "compositeFIGI": "BBG1", "exchCode": "US"}
        batch: list[object] = [{"data": [{**item, "securityType": "Common Stock"}]}]
        raise OpenfigiPartialError([(batch, stamp, stamp + timedelta(seconds=1))])

    now = datetime(2026, 10, 16, 21, tzinfo=UTC)
    result = ingest_module.ingest_openfigi(enabled, clock=lambda: now, mapping=fake_mapping)
    run = result.runs[0]
    assert run.status == "partial"
    assert run.rows_added == 1
    assert "unasked=2" in run.message
    with open_for_write(enabled) as conn:
        assert conn.execute(
            "SELECT security_id, mapped FROM openfigi_types ORDER BY security_id"
        ).fetchall() == [("S1", True)]
        assert conn.execute(
            "SELECT status FROM ingestion_runs WHERE source='openfigi'"
        ).fetchall() == [("partial",)]
        assert conn.execute("SELECT known_at FROM openfigi_types").fetchall() == [
            (datetime(2026, 10, 16, 20, 0, 1, tzinfo=UTC),)
        ]

    def first_batch_fails(
        tickers: list[str], _config: object, **_kwargs: object
    ) -> list[tuple[list[object], datetime, datetime]]:
        raise OpenfigiPartialError([])

    failed = ingest_module.ingest_openfigi(enabled, clock=lambda: now, mapping=first_batch_fails)
    assert failed.runs[0].status == FAILED


def test_openfigi_selection_leaves_out_delisted_and_barless_names(settings: Settings) -> None:
    """The universe-size set: a live listing on a `universe.exchanges` exchange
    with a bar in the `min_history_months` window. A line a Form 25 ended before
    the run, and a live line with no bar in the window, are not mapped."""
    enabled = settings.model_copy(
        update={"openfigi": settings.openfigi.model_copy(update={"enabled": True})}
    )
    t0 = datetime(2026, 10, 15, 20, tzinfo=UTC)
    with open_for_write(enabled) as conn:
        init_schema(conn)
        conn.execute(
            "CREATE TEMP TABLE figi_jobs AS SELECT * FROM (VALUES "
            "('S_LIVE', 'LIVE'), ('S_NOBAR', 'NBAR'), ('S_DELIST', 'DELS')) AS v(sid, ticker)"
        )
        conn.execute(
            "INSERT INTO securities (security_id, cik, name, benchmark, known_at, "
            "ingested_at, source, provenance) "
            "SELECT sid, sid, sid, FALSE, ?, ?, 'test', 'filing' FROM figi_jobs",
            [t0, t0],
        )
        conn.execute(
            "INSERT INTO listings (security_id, ticker, exchange, valid_from, known_at, "
            "ingested_at, source, provenance) "
            "SELECT sid, ticker, 'NYSE', DATE '2025-01-01', ?, ?, 'test', 'filing' FROM figi_jobs",
            [t0, t0],
        )
        conn.execute(
            "INSERT INTO prices_daily (security_id, session, open, high, low, close, "
            "volume, known_at, ingested_at, source, provenance) VALUES "
            "('S_LIVE', DATE '2026-10-15', 10, 11, 9, 10, 1000, ?, ?, 'test', 'bar'), "
            "('S_DELIST', DATE '2026-06-09', 10, 11, 9, 10, 1000, ?, ?, 'test', 'bar')",
            [t0, t0, t0, t0],
        )
        conn.execute(
            "INSERT INTO delistings (security_id, form, class_title, exchange, filed_at, "
            "effective_on, known_at, ingested_at, source, provenance) VALUES "
            "('S_DELIST', '25', 'Common Stock', 'NYSE', TIMESTAMPTZ '2026-06-01 20:30:00+00', "
            "DATE '2026-06-10', ?, ?, 'test', 'filing')",
            [t0, t0],
        )

    seen: list[list[str]] = []

    def fake_mapping(
        tickers: list[str], _config: object, **_kwargs: object
    ) -> list[tuple[list[object], datetime, datetime]]:
        seen.append(tickers)
        sent = datetime(2026, 10, 16, 20, tzinfo=UTC)
        return [
            (
                [{"figi": f"BBG{i}", "exchCode": "US", "securityType": "Common Stock"}],
                sent,
                sent + timedelta(seconds=1),
            )
            for i in range(len(tickers))
        ]

    now = datetime(2026, 10, 16, 21, tzinfo=UTC)
    result = ingest_module.ingest_openfigi(enabled, clock=lambda: now, mapping=fake_mapping)
    assert seen == [["LIVE"]]
    assert result.runs[0].rows_added == 1
    with open_for_write(enabled) as conn:
        assert conn.execute(
            "SELECT security_id FROM openfigi_types ORDER BY security_id"
        ).fetchall() == [("S_LIVE",)]


def test_openfigi_history_window_anchors_to_last_completed_session(settings: Settings) -> None:
    """The history window's first_bar uses the last completed NY session, not UTC date.

    At 2026-10-28 00:30 UTC (2026-10-27 20:30 ET), UTC date is 2026-10-28 but the
    last completed NY session is 2026-10-27. With min_history_months=12, the window
    should start at 2025-10-27 (session - 12 months), not 2025-10-28 (UTC date - 12
    months). A security with a bar on 2025-10-27 must be included.
    """
    enabled = settings.model_copy(
        update={"openfigi": settings.openfigi.model_copy(update={"enabled": True})}
    )
    # 2026-10-28 00:30 UTC = 2026-10-27 20:30 ET (after 20:00 ET close + settle)
    now = datetime(2026, 10, 28, 0, 30, tzinfo=UTC)
    # Last completed NY session at this time is 2026-10-27 (Tuesday)
    # min_history_months=12 -> window starts at 2025-10-27 (session - 12 months)
    # NOT 2025-10-28 (UTC date - 12 months)
    t0 = datetime(2025, 10, 27, 20, tzinfo=UTC)
    with open_for_write(enabled) as conn:
        init_schema(conn)
        conn.execute(
            "CREATE TEMP TABLE figi_jobs AS SELECT * FROM (VALUES "
            "('S_BOUNDARY', 'BOUND'), ('S_LATER', 'LATER')) AS v(sid, ticker)"
        )
        conn.execute(
            "INSERT INTO securities (security_id, cik, name, benchmark, known_at, "
            "ingested_at, source, provenance) "
            "SELECT sid, sid, sid, FALSE, ?, ?, 'test', 'filing' FROM figi_jobs",
            [t0, t0],
        )
        conn.execute(
            "INSERT INTO listings (security_id, ticker, exchange, valid_from, known_at, "
            "ingested_at, source, provenance) "
            "SELECT sid, ticker, 'NYSE', DATE '2025-01-01', ?, ?, 'test', 'filing' FROM figi_jobs",
            [t0, t0],
        )
        # S_BOUNDARY has a bar on 2025-10-27 (the boundary session that should be included
        # with the fix but excluded with the bug using UTC date)
        # S_LATER has a bar on 2025-10-28 (included by both calculations)
        conn.execute(
            "INSERT INTO prices_daily (security_id, session, open, high, low, close, "
            "volume, known_at, ingested_at, source, provenance) VALUES "
            "('S_BOUNDARY', DATE '2025-10-27', 10, 11, 9, 10, 1000, ?, ?, 'test', 'bar'), "
            "('S_LATER', DATE '2025-10-28', 10, 11, 9, 10, 1000, ?, ?, 'test', 'bar')",
            [t0, t0, t0, t0],
        )

    seen: list[list[str]] = []
    keys: list[object] = []

    def fake_mapping(
        tickers: list[str], _config: object, **kwargs: object
    ) -> list[tuple[list[object], datetime, datetime]]:
        seen.append(tickers)
        keys.append(kwargs.get("api_key"))
        sent = datetime(2026, 10, 28, 1, tzinfo=UTC)
        return [
            (
                [{"figi": f"BBG{i}", "exchCode": "US", "securityType": "Common Stock"}],
                sent,
                sent + timedelta(seconds=1),
            )
            for i in range(len(tickers))
        ]

    # #3153: the key is the one `Settings` read (shell or `.env`), passed through.
    key = SecretStr("figi-synthetic-key")
    enabled = enabled.model_copy(update={"openfigi_api_key": key})
    result = ingest_module.ingest_openfigi(enabled, clock=lambda: now, mapping=fake_mapping)
    assert keys == [key]
    # Both securities should be mapped because the history window correctly starts
    # at 2025-10-27 (last completed session - 12 months), which includes S_BOUNDARY's bar.
    assert seen == [["BOUND", "LATER"]]
    assert result.runs[0].rows_added == 2
    with open_for_write(enabled) as conn:
        assert conn.execute(
            "SELECT security_id FROM openfigi_types ORDER BY security_id"
        ).fetchall() == [("S_BOUNDARY",), ("S_LATER",)]


def test_rates_backfill_is_point_in_time_and_idempotent(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """A future vintage waits; a changed value becomes a second row."""
    first = RateObservation("DTB3", date(2020, 6, 29), 0.10, date(2020, 6, 30))
    revision = RateObservation("DTB3", date(2020, 6, 29), 0.12, date(2020, 7, 1))
    source = FixtureRateSource([first, revision], missing=[("DTB3", date(2020, 6, 30))])
    early = datetime(2020, 7, 1, 19, 0, tzinfo=UTC)
    result = ingest_module.ingest_rates(
        settings, source, since=date(2020, 6, 29), clock=lambda: early
    )
    assert result.runs[0].rows_added == 0
    assert "rates_not_yet_known=2" in result.runs[0].message
    assert read("SELECT count(*) FROM rates") == [(0,)]

    later = datetime(2020, 7, 3, 22, 0, tzinfo=UTC)
    result = ingest_module.ingest_rates(
        settings, source, since=date(2020, 6, 29), clock=lambda: later
    )
    assert result.runs[0].rows_added == 2
    assert "rates_revisions=1" in result.runs[0].message
    assert "rates_missing_values=1" in result.runs[0].message
    assert read("SELECT value, vintage_date, known_at FROM rates ORDER BY known_at") == [
        (first.value, first.vintage_date, rate_known_at(first.vintage_date)),
        (revision.value, revision.vintage_date, rate_known_at(revision.vintage_date)),
    ]
    assert (
        ingest_module.ingest_rates(settings, source, since=date(2020, 6, 29), clock=lambda: later)
        .runs[0]
        .rows_added
        == 0
    )


def test_rates_daily_window_catches_a_lapse_and_counts_late_rows(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """A lapse starts the query after the latest stored observation."""
    old = RateObservation("DTB3", date(2020, 6, 1), 0.1, date(2020, 6, 2))
    ingest_module.ingest_rates(
        settings,
        FixtureRateSource([old]),
        since=old.observation_date,
        clock=lambda: datetime(2020, 6, 5, 22, tzinfo=UTC),
    )
    hole = RateObservation("DTB3", date(2020, 6, 3), 0.15, date(2020, 6, 4))
    recent = RateObservation("DTB3", date(2020, 6, 29), 0.2, date(2020, 6, 30))
    requests: list[tuple[str, date, date]] = []

    class RecordingRates(FixtureRateSource):
        def observations(
            self, series: str, realtime_start: date, observation_start: date
        ) -> list[RateObservation]:
            requests.append((series, realtime_start, observation_start))
            return super().observations(series, realtime_start, observation_start)

    source = RecordingRates([hole, recent])
    result = ingest_module.ingest_rates(
        settings, source, clock=lambda: datetime(2020, 7, 2, 22, tzinfo=UTC)
    )
    assert requests[-1][1:] == (date(2020, 6, 2), date(2020, 6, 2))
    assert result.runs[0].rows_added == 2
    assert "rates_late_rows=1" in result.runs[0].message
    assert read("SELECT count(*) FROM rates") == [(3,)]


def test_rates_stale_rolls_back_and_daily_needs_backfill(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """No daily bootstrap and no stale fact commit."""
    now = datetime(2020, 7, 9, 22, tzinfo=UTC)
    source = FixtureRateSource([RateObservation("DTB3", date(2020, 6, 29), 0.1, date(2020, 6, 30))])
    absent = ingest_module.ingest_rates(settings, source, clock=lambda: now)
    assert absent.exit_code == 1
    assert "--backfill" in absent.runs[0].message
    ingest_module.ingest_rates(settings, source, since=date(2020, 6, 29), clock=lambda: now)
    stale = ingest_module.ingest_rates(settings, source, clock=lambda: now)
    assert stale.runs[0].status == STALE
    assert read("SELECT count(*) FROM rates") == [(1,)]


def test_rates_dry_run_writes_nothing(settings: Settings) -> None:
    """Dry runs fetch without opening a persistent rate or run row."""
    source = FixtureRateSource([RateObservation("DTB3", date(2020, 6, 29), 0.1, date(2020, 6, 30))])
    with open_for_write(settings) as conn:
        init_schema(conn)
    result = ingest_module.ingest_rates(
        settings,
        source,
        since=date(2020, 6, 29),
        clock=lambda: datetime(2020, 7, 3, 22, tzinfo=UTC),
        dry_run=True,
    )
    assert result.runs[0].rows_added == 1
    with duckdb.connect(str(settings.store.path), read_only=True) as conn:
        assert conn.execute("SELECT count(*) FROM rates").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM ingestion_runs").fetchone() == (0,)


def test_rates_recent_window_captures_an_in_window_revision(settings: Settings) -> None:
    """The normal daily window re-fetches recent observations and revisions."""
    first = RateObservation("DTB3", date(2020, 6, 29), 0.1, date(2020, 6, 29))
    changed = RateObservation("DTB3", date(2020, 6, 29), 0.2, date(2020, 7, 1))
    ingest_module.ingest_rates(
        settings,
        FixtureRateSource([first]),
        since=date(2020, 6, 29),
        clock=lambda: datetime(2020, 7, 1, 22, tzinfo=UTC),
    )
    requests: list[tuple[str, date, date]] = []

    class RecordingRates(FixtureRateSource):
        def observations(
            self, series: str, realtime_start: date, observation_start: date
        ) -> list[RateObservation]:
            requests.append((series, realtime_start, observation_start))
            return super().observations(series, realtime_start, observation_start)

    result = ingest_module.ingest_rates(
        settings,
        RecordingRates([first, changed]),
        clock=lambda: datetime(2020, 7, 2, 22, tzinfo=UTC),
    )
    assert requests == [("DTB3", date(2020, 6, 22), date(2020, 6, 22))]
    assert result.runs[0].rows_added == 1
    assert "rates_revisions=1" in result.runs[0].message
    with duckdb.connect(str(settings.store.path), read_only=True) as conn:
        assert conn.execute("SELECT value, known_at FROM rates ORDER BY known_at").fetchall() == [
            (first.value, rate_known_at(first.vintage_date)),
            (changed.value, rate_known_at(changed.vintage_date)),
        ]


def test_rates_same_value_at_later_vintage_writes_nothing(settings: Settings) -> None:
    """A later reported vintage alone is not a value revision."""
    first = RateObservation("DTB3", date(2020, 6, 29), 0.1, date(2020, 6, 29))
    repeat = RateObservation("DTB3", date(2020, 6, 29), 0.1, date(2020, 7, 1))
    ingest_module.ingest_rates(
        settings,
        FixtureRateSource([first]),
        since=date(2020, 6, 29),
        clock=lambda: datetime(2020, 7, 1, 22, tzinfo=UTC),
    )
    result = ingest_module.ingest_rates(
        settings,
        FixtureRateSource([first, repeat]),
        clock=lambda: datetime(2020, 7, 2, 22, tzinfo=UTC),
    )
    assert result.runs[0].rows_added == 0
    assert "rates_revisions=0" in result.runs[0].message


def test_rates_old_value_refetched_after_revision_adds_no_duplicate(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """Daily re-fetches of an earlier value do not repeat a stored revision."""
    first = RateObservation("DTB3", date(2020, 7, 2), 0.1, date(2020, 7, 2))
    revised = RateObservation("DTB3", date(2020, 7, 2), 0.2, date(2020, 7, 7))
    recent = RateObservation("DTB3", date(2020, 7, 8), 0.3, date(2020, 7, 9))
    ingest_module.ingest_rates(
        settings,
        FixtureRateSource([first, revised]),
        since=first.observation_date,
        clock=lambda: datetime(2020, 7, 9, 22, tzinfo=UTC),
    )
    assert read("SELECT count(*) FROM rates WHERE observation_date = '2020-07-02'") == [(2,)]

    for day in (9, 10, 11):
        # The source re-serves the old value at a window-clamped vintage.
        clamped = RateObservation("DTB3", first.observation_date, first.value, date(2020, 7, 6))
        result = ingest_module.ingest_rates(
            settings,
            FixtureRateSource([clamped, revised, recent]),
            clock=lambda day=day: datetime(2020, 7, day, 22, tzinfo=UTC),
        )
        assert result.runs[0].status == OK
        assert "rates_revisions=0" in result.runs[0].message
        assert read("SELECT count(*) FROM rates WHERE observation_date = '2020-07-02'") == [(2,)]


@pytest.mark.parametrize("newest_first", [False, True])
def test_rates_colliding_vintage_stamps_are_counted(settings: Settings, newest_first: bool) -> None:
    """Two changed weekend vintages at one session close cannot both be stored."""
    saturday = RateObservation("DTB3", date(2020, 10, 9), 0.1, date(2020, 10, 10))
    sunday = RateObservation("DTB3", date(2020, 10, 9), 0.2, date(2020, 10, 11))
    result = ingest_module.ingest_rates(
        settings,
        FixtureRateSource([sunday, saturday] if newest_first else [saturday, sunday]),
        since=date(2020, 10, 9),
        clock=lambda: datetime(2020, 10, 13, 22, tzinfo=UTC),
    )
    assert result.runs[0].rows_added == 1
    assert "rates_colliding_vintages=1" in result.runs[0].message
    with duckdb.connect(str(settings.store.path), read_only=True) as conn:
        assert conn.execute(
            "SELECT value, vintage_date FROM rates WHERE observation_date = '2020-10-09'"
        ).fetchall() == [(sunday.value, sunday.vintage_date)]


def test_rates_stored_stamp_is_immutable_on_later_collision(settings: Settings) -> None:
    """A later run counts a same-stamp conflict without changing the stored row."""
    saturday = RateObservation("DTB3", date(2020, 10, 9), 0.1, date(2020, 10, 10))
    sunday = RateObservation("DTB3", date(2020, 10, 9), 0.2, date(2020, 10, 11))

    def clock() -> datetime:
        return datetime(2020, 10, 13, 22, tzinfo=UTC)

    ingest_module.ingest_rates(
        settings, FixtureRateSource([saturday]), since=saturday.observation_date, clock=clock
    )
    result = ingest_module.ingest_rates(
        settings, FixtureRateSource([sunday]), since=sunday.observation_date, clock=clock
    )
    assert result.runs[0].rows_added == 0
    assert "rates_colliding_vintages=1" in result.runs[0].message
    with duckdb.connect(str(settings.store.path), read_only=True) as conn:
        assert conn.execute(
            "SELECT value, vintage_date FROM rates WHERE observation_date = '2020-10-09'"
        ).fetchall() == [(saturday.value, saturday.vintage_date)]


def test_rates_fixture_backfill_matches_every_stamp_and_reruns(settings: Settings) -> None:
    """All generated fixture cases round-trip under the ingest stamp rule."""
    fixture = Path(__file__).parent / "fixtures/universe/rates.csv"
    with fixture.open(newline="") as handle:
        expected = [
            (
                date.fromisoformat(row["observation_date"]),
                float(row["value"]),
                date.fromisoformat(row["vintage_date"]),
                datetime.fromisoformat(row["known_at"]),
            )
            for row in csv.DictReader(handle)
        ]
    source = FixtureRateSource.from_csv(fixture)
    run = ingest_module.ingest_rates(
        settings,
        source,
        since=min(row[0] for row in expected),
        clock=lambda: datetime(2020, 7, 3, 22, tzinfo=UTC),
    )
    assert run.runs[0].rows_added == len(expected)
    with duckdb.connect(str(settings.store.path), read_only=True) as conn:
        actual = conn.execute(
            "SELECT observation_date, value, vintage_date, known_at FROM rates "
            "ORDER BY observation_date, known_at"
        ).fetchall()
    assert actual == sorted(expected, key=lambda row: (row[0], row[3]))
    rerun = ingest_module.ingest_rates(
        settings,
        source,
        since=min(row[0] for row in expected),
        clock=lambda: datetime(2020, 7, 3, 22, tzinfo=UTC),
    )
    assert rerun.runs[0].rows_added == 0


def test_source_all_runs_fred_after_prices_when_seeded(settings: Settings) -> None:
    """The session path appends FRED after EDGAR and Alpaca."""
    old = RateObservation("DTB3", date(2019, 6, 26), 0.1, date(2019, 6, 26))
    new = RateObservation("DTB3", date(2019, 6, 27), 0.2, date(2019, 6, 27))
    ingest_module.ingest_rates(
        settings,
        FixtureRateSource([old]),
        since=old.observation_date,
        clock=lambda: datetime(2019, 6, 28, 22, tzinfo=UTC),
    )
    result = _run(settings, source="all", rates=FixtureRateSource([new]))
    assert [run.source for run in result.runs] == ["edgar", "alpaca", "fred"]
    assert result.ok
    with duckdb.connect(str(settings.store.path), read_only=True) as conn:
        assert conn.execute(
            "SELECT count(*) FROM ingestion_runs WHERE source='fred'"
        ).fetchone() == (2,)


def test_source_all_runs_fred_when_edgar_fails(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """A failed EDGAR leaves FRED to run: rates do not depend on it (#3552)."""

    class Failing(FixtureFilingSource):
        def check_failures(self) -> None:
            raise RuntimeError("too many failures")

    old = RateObservation("DTB3", date(2019, 6, 26), 0.1, date(2019, 6, 26))
    new = RateObservation("DTB3", date(2019, 6, 27), 0.2, date(2019, 6, 27))
    ingest_module.ingest_rates(
        settings,
        FixtureRateSource([old]),
        since=old.observation_date,
        clock=lambda: datetime(2019, 6, 28, 22, tzinfo=UTC),
    )
    assert _run(settings).ok  # seed the master so the price side has names to read
    result = _run(
        settings, filings=_filings(cls=Failing), source="all", rates=FixtureRateSource([new])
    )
    assert [(run.source, run.status) for run in result.runs] == [
        ("edgar", FAILED),
        ("alpaca", OK),
        ("fred", OK),
    ]
    assert not result.ok and result.exit_code != 0
    assert read(
        "SELECT status, rows_added FROM ingestion_runs WHERE source = 'fred' "
        "ORDER BY started_at DESC"
    )[0] == (OK, 1)
    assert read("SELECT observation_date, value, known_at FROM rates ORDER BY known_at") == [
        (old.observation_date, old.value, rate_known_at(old.vintage_date)),
        (new.observation_date, new.value, rate_known_at(new.vintage_date)),
    ]
    assert all(known_at <= NOW for (known_at,) in read("SELECT known_at FROM rates"))


def test_source_all_runs_fred_when_prices_are_stale(settings: Settings) -> None:
    """A stale Alpaca leaves FRED to run too."""
    old = RateObservation("DTB3", date(2019, 6, 26), 0.1, date(2019, 6, 26))
    new = RateObservation("DTB3", date(2019, 6, 27), 0.2, date(2019, 6, 27))
    ingest_module.ingest_rates(
        settings,
        FixtureRateSource([old]),
        since=old.observation_date,
        clock=lambda: datetime(2019, 6, 28, 22, tzinfo=UTC),
    )
    result = _run(settings, _Prices(missing={SPY}), source="all", rates=FixtureRateSource([new]))
    assert [(run.source, run.status) for run in result.runs] == [
        ("edgar", OK),
        ("alpaca", STALE),
        ("fred", OK),
    ]
    assert not result.ok and result.exit_code != 0


def test_source_all_a_locked_store_stops_before_fred(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """A locked EDGAR chunk no longer stops prices (#4058); a locked price chunk means
    the store itself is held, so FRED would only wait out the same lock and stays skipped."""
    old = RateObservation("DTB3", date(2019, 6, 26), 0.1, date(2019, 6, 26))
    new = RateObservation("DTB3", date(2019, 6, 27), 0.2, date(2019, 6, 27))
    ingest_module.ingest_rates(
        settings,
        FixtureRateSource([old]),
        since=old.observation_date,
        clock=lambda: datetime(2019, 6, 28, 22, tzinfo=UTC),
    )
    proc = _hold(settings.store.path, read_only=False, seconds=30)
    try:
        result = _run(settings, source="all", rates=FixtureRateSource([new]))
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    assert [(run.source, run.status) for run in result.runs] == [
        ("edgar", LOCKED),
        ("alpaca", LOCKED),
    ]
    assert read("SELECT count(*) FROM rates") == [(1,)]


def test_source_all_skips_fred_without_seeded_rate(settings: Settings) -> None:
    """The unseeded optional series cannot fail the daily price chunk."""
    result = _run(settings, source="all", rates=FixtureRateSource())
    assert result.ok
    assert [run.source for run in result.runs] == ["edgar", "alpaca"]
    with duckdb.connect(str(settings.store.path), read_only=True) as conn:
        assert conn.execute(
            "SELECT count(*) FROM ingestion_runs WHERE source='fred'"
        ).fetchone() == (0,)


ACME = "0000000001"  # one class, NYSE
DUAL = "0000000002"  # Class A and Class B, NASDAQ
SPY_TRUST = "0000884394"
DUAL_B = f"{DUAL}:class-b-common-stock"
SPY = "BENCH:SPY"
#: Every security id the daily price run fetches.
IDS = (ACME, DUAL, DUAL_B, SPY)

SESSION = date(2019, 6, 28)  # a Friday
NOW = datetime(2019, 6, 29, 2, 0, tzinfo=UTC)  # Friday 22:00 ET, after close + settle
FETCHED_AT = datetime(2019, 6, 28, 23, 0, tzinfo=UTC)


def _at(year: int, month: int, day: int) -> datetime:
    return datetime(year, month, day, 20, 30, tzinfo=UTC)


def _filings(
    fetched_at: datetime = FETCHED_AT,
    cls: type[FixtureFilingSource] = FixtureFilingSource,
    *,
    acme_title: str = "Common Stock",
    acme_extra: tuple[CoverListing, ...] = (),
    dual_listings: tuple[CoverListing, ...] | None = None,
    delistings: Sequence[DelistingFiling] = (),
    extra_facts: Sequence[FactRecord] = (),
    extra_index: Sequence[FilingIndexEntry] = (),
    extra_headers: Sequence[FilingHeader] = (),
    extra_snapshot: Sequence[CompanySnapshotEntry] = (),
    extra_covers: Sequence[CoverPage] = (),
) -> FixtureFilingSource:
    dual = dual_listings or (
        CoverListing("Class A Common Stock", "DUA", "NASDAQ"),
        CoverListing("Class B Common Stock", "DUB", "NASDAQ"),
    )
    return cls(
        delistings=delistings,
        index=[
            FilingIndexEntry(ACME, "Acme Corp", "10-K", f"{ACME}-18-000001", _at(2018, 3, 1)),
            FilingIndexEntry(DUAL, "Dual Corp", "10-K", f"{DUAL}-18-000001", _at(2018, 3, 2)),
            *extra_index,
        ],
        cover_pages=[
            CoverPage(
                ACME,
                f"{ACME}-19-000001",
                _at(2019, 3, 1),
                (CoverListing(acme_title, "ACME", "NYSE"), *acme_extra),
            ),
            CoverPage(
                DUAL,
                f"{DUAL}-19-000001",
                _at(2019, 3, 4),
                dual,
            ),
            *extra_covers,
        ],
        headers=[
            FilingHeader(ACME, f"{ACME}-19-000001", "10-K", 3571, _at(2019, 3, 1)),
            FilingHeader(DUAL, f"{DUAL}-19-000001", "10-K", 7372, _at(2019, 3, 4)),
            *extra_headers,
        ],
        facts=[
            _fact(ACME, "", 5_000_000, f"{ACME}-19-000001", _at(2019, 3, 1)),
            _fact(DUAL, "us-gaap:CommonClassAMember", 9_000_000, f"{DUAL}-19-1", _at(2019, 3, 4)),
            _fact(DUAL, "us-gaap:CommonClassBMember", 1_000_000, f"{DUAL}-19-1", _at(2019, 3, 4)),
            *extra_facts,
        ],
        snapshot=[
            CompanySnapshotEntry(SPY_TRUST, "SPDR S&P 500", "SPY", "NYSE_ARCA", fetched_at),
            *extra_snapshot,
        ],
    )


def _fact(cik: str, member: str, value: float, accession: str, at: datetime) -> FactRecord:
    return FactRecord(
        cik, "EntityCommonStockSharesOutstanding", date(2019, 2, 15), member, value, accession, at
    )


@dataclass
class _Prices(PriceSource):
    """Bars at `close` for every requested id and session, except `missing`;
    `fail` names a method that raises after the other has run."""

    close: float = 20.0
    missing: set[str] = field(default_factory=set)
    fail: str | None = None
    actions: list[CorporateAction] = field(default_factory=list)
    calls: list[tuple[str, tuple[str, ...], date, date]] = field(default_factory=list)

    def bars(self, security_ids: Sequence[str], start: date, end: date) -> list[Bar]:
        self.calls.append(("bars", tuple(security_ids), start, end))
        if self.fail == "bars":
            raise RuntimeError("bars endpoint down")
        c = self.close
        return [
            Bar(sid, day, c, c + 1, c - 1, c, 1_000_000, bar_known_at(day), "alpaca")
            for sid in sorted(security_ids)
            for day in _sessions(start, end)
            if sid not in self.missing
        ]

    def corporate_actions(
        self, security_ids: Sequence[str], start: date, end: date
    ) -> list[CorporateAction]:
        self.calls.append(("actions", tuple(security_ids), start, end))
        if self.fail == "actions":
            raise RuntimeError("actions endpoint down")
        return [a for a in self.actions if a.security_id in security_ids]


@pytest.fixture(autouse=True)
def _store_under_tmp(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Fail any DuckDB file opened outside pytest's temp root (T323).

    A test whose settings fell back to the default store path would otherwise
    open, or create, the owner's real store.
    """
    root = tmp_path_factory.getbasetemp().resolve()
    connect = duckdb.connect

    def guarded(database: Any = ":memory:", *args: Any, **kwargs: Any) -> Any:
        name = str(database)
        in_memory = name == "" or name.startswith(":memory:")
        if not in_memory and not Path(name).resolve().is_relative_to(root):
            raise AssertionError(f"test opened a store outside tmp_path: {name}")
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(duckdb, "connect", guarded)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        store={"path": str(tmp_path / "store.duckdb"), "lock_retry_seconds": 1},
        # On by default since T184h; these tests are about the other counts.
        edgar={"filename_listings": False},
    )


def _run(
    settings: Settings,
    prices: PriceSource | None = None,
    *,
    now: datetime = NOW,
    filings: FixtureFilingSource | None = None,
    **kwargs: Any,
) -> IngestResult:
    return ingest_session(
        settings,
        prices=prices if prices is not None else _Prices(),
        filings=filings if filings is not None else _filings(),
        clock=lambda: now,
        **kwargs,
    )


@pytest.fixture
def read(settings: Settings) -> Iterator[Callable[[str], list[tuple[Any, ...]]]]:
    def query(sql: str) -> list[tuple[Any, ...]]:
        with duckdb.connect(settings.store.path, read_only=True) as conn:
            conn.execute("SET TimeZone='UTC'")
            return conn.execute(sql).fetchall()

    yield query


def _counts(read: Callable[[str], list[tuple[Any, ...]]]) -> dict[str, int]:
    tables = ("securities", "listings", "classifications", "delistings", "facts")
    tables += ("prices_daily", "corporate_actions")
    return {t: read(f"SELECT count(*) FROM {t}")[0][0] for t in tables}


# --- expected session (spec req 10) -----------------------------------------


def _et(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    # June/July and November dates below: EDT (UTC-4) and EST (UTC-5).
    offset = 5 if month in (11, 12, 1, 2) else 4
    return datetime(year, month, day, hour + offset, minute, tzinfo=UTC)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (_et(2019, 6, 29, 12), date(2019, 6, 28)),  # weekend: Saturday -> Friday
        (_et(2019, 7, 4, 18), date(2019, 7, 3)),  # holiday: Independence Day -> the half day
        (_et(2019, 7, 2, 15), date(2019, 7, 1)),  # pre-close: Tuesday 15:00 -> Monday
        (_et(2019, 7, 2, 16, 30), date(2019, 7, 1)),  # inside the settle delay after the close
        (_et(2019, 7, 2, 17, 1), date(2019, 7, 2)),  # past close + 60 minutes
        (_et(2018, 11, 23, 13, 30), date(2018, 11, 21)),  # half day, 13:00 close + 30 min
        (_et(2018, 11, 23, 14, 1), date(2018, 11, 23)),  # half day, past its early close + 60
    ],
)
def test_expected_session_is_the_last_completed_one(
    settings: Settings, now: datetime, expected: date
) -> None:
    assert expected_session(now, settings) == expected


def test_settle_delay_comes_from_config() -> None:
    now = _et(2019, 7, 2, 16, 30)
    short = Settings(_env_file=None, ingest={"settle_delay_minutes": 15})
    assert expected_session(now, short) == date(2019, 7, 2)


# --- a normal run and a re-run ----------------------------------------------


def test_first_run_writes_both_sources_and_their_run_rows(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    prices = _Prices()
    result = _run(settings, prices)
    assert result.ok and result.exit_code == 0
    assert [(r.source, r.status) for r in result.runs] == [("edgar", OK), ("alpaca", OK)]
    rows = read("SELECT source, status, mode, rows_added, chunk_cursor FROM ingestion_runs")
    by_source = {r[0]: r[1:] for r in rows}
    assert by_source["alpaca"] == (OK, "session", 4, "2019-06-28")
    assert by_source["edgar"][:2] == (OK, "session") and by_source["edgar"][2] > 0
    fetched = {sid for call in prices.calls for sid in call[1]}
    assert fetched == {ACME, DUAL, DUAL_B, SPY}
    assert ("bars", tuple(sorted(fetched)), SESSION, SESSION) in prices.calls
    assert ("actions", tuple(sorted(fetched)), date(2019, 6, 1), SESSION) in prices.calls


def test_every_row_is_known_by_its_ingested_at_which_is_the_run_clock(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    _run(settings)
    for table in ("securities", "listings", "classifications", "facts", "prices_daily"):
        for known_at, ingested_at in read(f"SELECT known_at, ingested_at FROM {table}"):
            assert known_at <= ingested_at == NOW


def test_rerun_of_a_completed_session_adds_no_fact_rows(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    _run(settings)
    before = _counts(read)
    result = _run(settings, now=NOW + timedelta(hours=1))
    assert result.ok
    assert [r.rows_added for r in result.runs] == [0, 0]
    assert _counts(read) == before
    assert read("SELECT count(*) FROM ingestion_runs")[0][0] == 4


def test_a_later_snapshot_with_the_same_values_adds_nothing(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    _run(settings)
    before = _counts(read)
    later = FETCHED_AT + timedelta(days=3)
    _run(settings, filings=_filings(fetched_at=later), now=NOW + timedelta(days=3))
    after = _counts(read)
    assert after["securities"] == before["securities"]
    assert after["listings"] == before["listings"]


def test_a_re_fetched_bar_with_a_new_close_is_a_revision_at_ingested_at(
    settings: Settings,
) -> None:
    _run(settings, _Prices(close=20.0))
    later = NOW + timedelta(days=1)
    result = _run(settings, _Prices(close=21.0), now=later)
    assert result.runs[1].rows_added == 4
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        conn.execute("SET TimeZone='UTC'")
        first = prices_as_of(conn, NOW, [ACME])
        second = prices_as_of(conn, later, [ACME])
    assert first["close"].to_list() == [20.0]
    assert second["close"].to_list() == [21.0]
    assert second["known_at"].to_list() == [later]


def test_a_revised_dividend_keeps_its_announcement_and_is_stamped_at_ingest(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    ex = date(2019, 6, 14)

    def dividend(amount: float) -> CorporateAction:
        known = action_first_seen_known_at(ex)
        return CorporateAction(ACME, ActionType.DIVIDEND, ex, amount, known, "alpaca")

    _run(settings, _Prices(actions=[dividend(0.10)]))
    later = NOW + timedelta(days=1)
    _run(settings, _Prices(actions=[dividend(0.12)]), now=later)
    rows = read("SELECT ratio_or_amount, known_at FROM corporate_actions ORDER BY known_at")
    assert rows == [(0.10, action_first_seen_known_at(ex)), (0.12, later)]


def test_a_re_dated_action_is_one_event_after_ingest(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    # #181: the same Alpaca id on a new ex-date is a revision, not a second split.
    def split(ex: date) -> CorporateAction:
        known = action_first_seen_known_at(ex)
        return CorporateAction(
            ACME, ActionType.SPLIT, ex, 2.0, known, "alpaca", source_action_id="a1"
        )

    _run(settings, _Prices(actions=[split(date(2019, 6, 14))]))
    later = NOW + timedelta(days=1)
    _run(settings, _Prices(actions=[split(date(2019, 6, 21))]), now=later)
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        live = live_actions_as_of(conn, later)
    assert live.select("ex_date", "source_action_id").rows() == [(date(2019, 6, 21), "a1")]


# --- staleness (spec req 10) ------------------------------------------------


def test_stale_reference_symbol_writes_only_the_run_row(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    result = _run(settings, _Prices(missing={SPY}))
    assert not result.ok and result.exit_code != 0
    alpaca = result.runs[-1]
    assert (alpaca.source, alpaca.status) == ("alpaca", STALE)
    assert "SPY" in alpaca.message
    assert _counts(read)["prices_daily"] == 0
    assert read("SELECT status, rows_added FROM ingestion_runs WHERE source = 'alpaca'") == [
        (STALE, 0)
    ]


def test_stale_leaves_earlier_bars_unchanged(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    _run(settings)
    before = read("SELECT * FROM prices_daily ORDER BY security_id")
    result = _run(settings, _Prices(close=30.0, missing={SPY}), now=NOW + timedelta(days=1))
    assert result.runs[-1].status == STALE
    assert read("SELECT * FROM prices_daily ORDER BY security_id") == before


@pytest.mark.parametrize(("share", "status"), [(0.2, STALE), (0.5, OK)])
def test_too_many_listed_names_missing_is_stale(
    settings: Settings, share: float, status: str
) -> None:
    # One of four listed names (ACME, DUAL, DUAL_B, SPY) missing: 25%.
    tuned = settings.model_copy(
        update={"ingest": settings.ingest.model_copy(update={"max_missing_share": share})}
    )
    assert _run(tuned, _Prices(missing={ACME})).runs[-1].status == status


def test_reference_symbol_comes_from_config(settings: Settings) -> None:
    tuned = settings.model_copy(
        update={
            "ingest": settings.ingest.model_copy(
                update={"reference_symbol": "ACME", "max_missing_share": 0.5}
            )
        }
    )
    assert _run(tuned, _Prices(missing={SPY})).runs[-1].status == OK
    assert _run(tuned, _Prices(missing={ACME})).runs[-1].status == STALE


# --- failures and atomic chunks (spec req 9) --------------------------------


def test_a_mid_chunk_failure_commits_nothing_from_that_chunk(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    # Bars are fetched, then actions raise: no bar of this chunk is stored,
    # while the earlier (EDGAR) chunk stands.
    result = _run(settings, _Prices(fail="actions"))
    assert [(r.source, r.status) for r in result.runs] == [("edgar", OK), ("alpaca", FAILED)]
    assert "actions endpoint down" in result.runs[-1].message
    counts = _counts(read)
    assert counts["prices_daily"] == 0 and counts["securities"] > 0
    assert read("SELECT status FROM ingestion_runs WHERE source = 'alpaca'") == [(FAILED,)]


def test_a_failed_source_still_runs_the_next_and_fails_the_run(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    class Broken(FixtureFilingSource):
        def facts(self, cik: str, names: Sequence[str]) -> list[FactRecord]:
            raise RuntimeError("companyfacts 503")

    prices = _Prices()
    result = _run(settings, prices, filings=_filings(cls=Broken))
    # Empty store: no master to read, so the price side fails on its own account.
    assert [(r.source, r.status) for r in result.runs] == [("edgar", FAILED), ("alpaca", FAILED)]
    assert result.exit_code == 1
    assert prices.calls == []
    assert _counts(read)["securities"] == 0
    assert read("SELECT source, status FROM ingestion_runs ORDER BY source") == [
        ("alpaca", FAILED),
        ("edgar", FAILED),
    ]


def test_an_edgar_only_failure_still_ingests_prices(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """#2180: EDGAR down on a later evening; the price side reads the last good
    master, lands the session, and the run still exits non-zero."""

    class Broken(FixtureFilingSource):
        def companies_snapshot(self) -> Any:
            raise RuntimeError("SEC 403")

    assert _run(settings).ok
    broken = _filings(cls=Broken)
    prices = _Prices()
    fetched: list[str] = []

    def assets_fetch() -> Any:
        fetched.append("assets")
        raise AssertionError("assets snapshot must wait for every source ok")

    rates = FixtureRateSource([])
    result = _run(settings, prices, filings=broken, rates=rates, assets=assets_fetch)
    assert [(r.source, r.status) for r in result.runs] == [("edgar", FAILED), ("alpaca", OK)]
    assert prices.calls
    assert result.exit_code == 1
    assert fetched == []  # rates and the assets snapshot were skipped
    rows = read("SELECT source, status, mode FROM ingestion_runs ORDER BY source, status")
    # the first (ok) run's two rows, then this evening's failed edgar and ok alpaca
    assert rows == [
        ("alpaca", OK, "session"),
        ("alpaca", OK, "session"),
        ("edgar", FAILED, "session"),
        ("edgar", OK, "session"),
    ]


def test_incremental_index_requires_a_completed_seed_before_fetch(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """An opt-in without an ok seed fails EDGAR before asking the source."""

    class NoFetch(FixtureFilingSource):
        def filing_index(self, since: datetime | None = None) -> list[FilingIndexEntry]:
            raise AssertionError("the fingerprint gate must run before SEC fetch")

    enabled = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"incremental_index": True})}
    )
    result = _run(enabled, filings=_filings(cls=NoFetch), source="edgar")
    assert result.runs[0].status == FAILED
    assert "--rebuild-index" in result.runs[0].message
    assert read("SELECT count(*) FROM filing_index") == [(0,)]


def test_rebuild_index_seeds_and_unlocks_incremental_ingest(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """A quarter seed is idempotent and leaves first-known filing rows intact."""
    edgar = settings.edgar.model_copy(update={"index_first_year": 2018})
    configured = settings.model_copy(update={"edgar": edgar})
    with open_for_write(configured) as conn:
        init_schema(conn)
    source = _filings()
    first = source.filing_index()[0]
    source._incremental_rows = (
        FilingRow(
            first.cik,
            first.accession,
            first.form,
            first.company_name,
            date(2018, 3, 1),
            first.accepted_at,
            date(2018, 3, 1),
            first.accepted_at,
            NOW,
        ),
    )
    seed = _run(configured, filings=source, source="edgar", rebuild_index=True)
    assert seed.ok, seed.runs[0].message
    before = read("SELECT cik, accession, filed_on, known_at FROM filing_index")
    assert len(before) == 1
    enabled = configured.model_copy(
        update={"edgar": edgar.model_copy(update={"incremental_index": True})}
    )
    nightly = _run(enabled, filings=source, source="edgar")
    assert nightly.ok, nightly.runs[0].message
    assert read("SELECT cik, accession, filed_on, known_at FROM filing_index") == before


def test_incremental_fingerprint_mismatch_fails_edgar_but_prices_run(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    assert _run(settings).ok
    enabled = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"incremental_index": True})}
    )
    with open_for_write(enabled) as conn:
        insert_row(
            conn,
            "ingestion_runs",
            {
                "run_id": "old-index-seed",
                "started_at": NOW,
                "finished_at": NOW,
                "source": "edgar_index",
                "status": "ok",
                "mode": "rebuild_index",
                "rows_added": 0,
                "chunk_cursor": "2019Q2",
                "message": "rule_fingerprint: obsolete",
            },
        )
    result = _run(enabled)
    assert [(run.source, run.status) for run in result.runs] == [("edgar", FAILED), ("alpaca", OK)]
    assert "rules changed" in result.runs[0].message
    assert "--rebuild-index" in result.runs[0].message
    assert read("SELECT count(*) FROM filing_index") == [(0,)]
    assert build_fingerprint(enabled).hash != "obsolete"
    # `--rebuild-index` writes an ok row with today's fingerprint and clears the gate.
    short = enabled.model_copy(
        update={"edgar": enabled.edgar.model_copy(update={"index_first_year": 2018})}
    )
    assert _run(short, source="edgar", rebuild_index=True).ok
    cleared = _run(short)
    assert [(run.source, run.status) for run in cleared.runs] == [("edgar", OK), ("alpaca", OK)]


def test_partial_rebuild_keeps_incremental_gate_closed(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    configured = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"index_first_year": 2018})}
    )
    with open_for_write(configured) as conn:
        init_schema(conn)
    assert _run(configured, source="edgar", rebuild_index=True).ok
    enabled = configured.model_copy(
        update={"edgar": configured.edgar.model_copy(update={"incremental_index": True})}
    )
    with open_for_write(enabled) as conn:
        insert_row(
            conn,
            "ingestion_runs",
            {
                "run_id": "unfinished-seed",
                "started_at": NOW,
                "finished_at": NOW,
                "source": "edgar_index",
                "status": "partial",
                "mode": "rebuild_index",
                "rows_added": 0,
                "chunk_cursor": "2018Q1",
                "message": "unfinished",
            },
        )
    result = _run(enabled, source="edgar")
    assert result.runs[0].status == FAILED
    assert "--rebuild-index" in result.runs[0].message
    assert read("SELECT source, status FROM ingestion_runs WHERE run_id = 'unfinished-seed'") == [
        ("edgar_index", "partial")
    ]


def test_rebuild_index_after_close_acceptance_is_invisible_at_that_close(
    settings: Settings,
) -> None:
    configured = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"index_first_year": 2019})}
    )
    with open_for_write(configured) as conn:
        init_schema(conn)
    close = datetime(2019, 6, 28, 20, tzinfo=UTC)
    accepted = close + timedelta(minutes=10)
    cik = "0000009999"
    accession = f"{cik}-19-000001"
    source = FixtureFilingSource(
        index=[FilingIndexEntry(cik, "Late Corp", "10-K", accession, accepted)],
        cover_pages=[
            CoverPage(cik, accession, accepted, (CoverListing("Common Stock", "LATE", "NYSE"),))
        ],
        incremental_rows=[
            FilingRow(
                cik,
                accession,
                "10-K",
                "Late Corp",
                date(2019, 6, 28),
                accepted,
                date(2019, 6, 28),
                accepted,
                NOW,
            )
        ],
    )
    result = _run(configured, filings=source, source="edgar", rebuild_index=True)
    assert result.ok, result.runs[0].message
    with duckdb.connect(configured.store.path, read_only=True) as conn:
        assert stored_index_by_cik(conn, cik, close) == []
        assert len(stored_index_by_cik(conn, cik, accepted)) == 1
        assert conn.execute(
            "SELECT count(*) FROM securities WHERE cik = ? AND known_at <= ?", [cik, close]
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT count(*) FROM securities WHERE cik = ? AND known_at <= ?", [cik, accepted]
        ).fetchone() == (1,)


def test_rebuild_index_failed_chunk_rolls_back_rows_and_retries(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[str], list[tuple[Any, ...]]],
) -> None:
    configured = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"index_first_year": 2019})}
    )
    with open_for_write(configured) as conn:
        init_schema(conn)
    cik = "0000009999"
    accepted = _at(2019, 3, 1)
    source = FixtureFilingSource(
        incremental_rows=[
            FilingRow(
                cik,
                f"{cik}-19-000001",
                "10-K",
                "Retry Corp",
                date(2019, 3, 1),
                accepted,
                date(2019, 3, 1),
                accepted,
                NOW,
            )
        ]
    )
    original = ingest_module._write_index_state

    def broken(*args: Any, **kwargs: Any) -> tuple[int, str]:
        original(*args, **kwargs)
        raise RuntimeError("failed after the index insert")

    monkeypatch.setattr(ingest_module, "_write_index_state", broken)
    failed = _run(configured, filings=source, source="edgar", rebuild_index=True)
    assert failed.runs[0].status == FAILED
    assert read("SELECT count(*) FROM filing_index") == [(0,)]
    assert read("SELECT count(*) FROM edgar_index_files") == [(0,)]
    monkeypatch.setattr(ingest_module, "_write_index_state", original)
    assert _run(configured, filings=source, source="edgar", rebuild_index=True).ok
    assert read("SELECT count(*) FROM filing_index") == [(1,)]
    repeated = _run(configured, filings=source, source="edgar", rebuild_index=True)
    assert repeated.ok
    assert read("SELECT count(*) FROM filing_index") == [(1,)]


def test_rebuild_index_dry_run_writes_nothing(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    configured = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"index_first_year": 2019})}
    )
    with open_for_write(configured) as conn:
        init_schema(conn)
    source = _filings()
    before = read("SELECT count(*) FROM ingestion_runs")
    assert _run(configured, filings=source, source="edgar", rebuild_index=True, dry_run=True).runs
    assert read("SELECT count(*) FROM ingestion_runs") == before
    assert read("SELECT count(*) FROM filing_index") == [(0,)]
    assert read("SELECT count(*) FROM edgar_index_files") == [(0,)]


@pytest.mark.parametrize("raced_step", ["_prepare_index", "_prepare_indexed_filings"])
def test_incremental_snapshot_change_refuses_before_index_write(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[str], list[tuple[Any, ...]]],
    raced_step: str,
) -> None:
    """Another writer after the fetch snapshot fails EDGAR with nothing written.

    The raced row is an `alpaca` run, so the fingerprint gate stays open and the
    snapshot check (before the bind, and again under the lock) is what fires.
    """
    configured = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"index_first_year": 2019})}
    )
    with open_for_write(configured) as conn:
        init_schema(conn)
    source = _filings()
    assert _run(configured, filings=source, source="edgar", rebuild_index=True).ok
    enabled = configured.model_copy(
        update={"edgar": configured.edgar.model_copy(update={"incremental_index": True})}
    )
    cik = "0000009999"
    accepted = _at(2019, 6, 3)
    source._incremental_rows = (
        FilingRow(
            cik,
            f"{cik}-19-000001",
            "10-K",
            "New Corp",
            date(2019, 6, 3),
            accepted,
            date(2019, 6, 3),
            accepted,
            NOW,
        ),
    )
    original = getattr(ingest_module, raced_step)

    def raced(*args: Any, **kwargs: Any) -> Any:
        batch = original(*args, **kwargs)
        with open_for_write(enabled) as conn:
            insert_row(
                conn,
                "ingestion_runs",
                {
                    "run_id": "other-writer",
                    "started_at": NOW,
                    "finished_at": NOW,
                    "source": "alpaca",
                    "status": "ok",
                    "mode": "session",
                    "rows_added": 0,
                    "chunk_cursor": "other",
                    "message": "other writer",
                },
            )
        return batch

    runs_before = read("SELECT count(*) FROM ingestion_runs")[0][0]
    monkeypatch.setattr(ingest_module, raced_step, raced)
    result = _run(enabled, filings=source, source="edgar")
    assert result.runs[0].status == FAILED
    assert "changed since the fetch snapshot" in result.runs[0].message
    assert read("SELECT count(*) FROM filing_index") == [(0,)]
    assert read("SELECT count(*) FROM edgar_index_files") == [(0,)]
    # Only the raced row was added: the failed run writes no row of its own.
    assert read("SELECT count(*) FROM ingestion_runs")[0][0] == runs_before + 1


def test_daily_index_cursor_preserves_listed_modification_and_size() -> None:
    from tradepartner.adapters.daily_index import parse_daily_listing

    listing = json.loads(
        (Path(__file__).parent / "fixtures/edgar/daily_index/index.json").read_text()
    )
    files = parse_daily_listing(listing, 2026, 2)
    first = ingest_module._daily_cursor(files[0])
    assert first.last_modified == "2026-04-01 22:08:11"
    assert first.size == str(1251 * 1024)


def test_seed_records_daily_file_cursor_and_next_read_skips_it(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.adapters import edgar_raw

    run_at = datetime(2026, 1, 3, tzinfo=UTC)
    edgar = settings.edgar.model_copy(
        update={"index_first_year": 2026, "cache_dir": str(tmp_path / "edgar-cache")}
    )
    configured = settings.model_copy(update={"edgar": edgar})
    with open_for_write(configured) as conn:
        init_schema(conn)
    source = EdgarFilingSource(configured, clock=lambda: run_at)
    cik = "0000009999"
    accession = f"{cik}-26-000001"
    file_name = "form.20260102.idx"
    listing = {
        "directory": {
            "item": [{"name": file_name, "last-modified": "01/02/2026 10:00:00 PM", "size": "1 KB"}]
        }
    }
    monkeypatch.setattr(edgar_raw, "daily_index_listing", lambda *_a, **_k: listing)
    path = edgar_raw.daily_index_file_path(2026, 1, file_name, settings=configured)
    path.parent.mkdir(parents=True)
    path.write_text("fixture daily index", encoding="utf-8")
    reads: list[str] = []

    def rows(file: Any) -> tuple[UnstampedFiling, ...]:
        reads.append(file.path)
        return (UnstampedFiling(cik, "New Corp", "10-K", accession, date(2026, 1, 2)),)

    monkeypatch.setattr(source, "_incremental_daily_rows", rows)
    monkeypatch.setattr(
        source, "_incremental_stamps", lambda _rows: {(cik, accession): run_at - timedelta(days=1)}
    )
    batch = ingest_module._prepare_index(configured, source, run_at, quarter_filter=(2026, 1))
    assert len(batch.files) == 1
    with open_for_write(configured) as conn:
        added, _ = ingest_module._write_index_state(conn, batch, run_at, "seed-index-chunk")
        assert added == 1
    reads.clear()
    next_batch = ingest_module._prepare_index(configured, source, run_at)
    assert next_batch.files == ()
    assert reads == []
    with duckdb.connect(configured.store.path, read_only=True) as conn:
        assert conn.execute("SELECT path, size FROM edgar_index_files").fetchall() == [
            ("daily-index/2026/QTR1/form.20260102.idx", 1024)
        ]


def _daily_quarter_source(
    configured: Settings,
    monkeypatch: pytest.MonkeyPatch,
    run_at: datetime,
    files: Mapping[str, Callable[[], tuple[UnstampedFiling, ...]]],
    stamps: Mapping[tuple[str, str], datetime],
) -> tuple[EdgarFilingSource, list[str]]:
    """An EDGAR source over cached 2026 Q1 daily files (tmp cache, no network)."""
    from tradepartner.adapters import edgar_raw

    listing = {
        "directory": {
            "item": [
                {
                    "name": name,
                    "last-modified": f"{name[9:11]}/{name[11:13]}/2026 10:00:00 PM",
                    "size": "1 KB",
                }
                for name in files
            ]
        }
    }
    monkeypatch.setattr(edgar_raw, "daily_index_listing", lambda *_a, **_k: listing)
    for name in files:
        path = edgar_raw.daily_index_file_path(2026, 1, name, settings=configured)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"fixture {name}", encoding="utf-8")
    source = EdgarFilingSource(configured, clock=lambda: run_at)
    reads: list[str] = []

    def rows(file: Any) -> tuple[UnstampedFiling, ...]:
        reads.append(file.name)
        return files[file.name]()

    monkeypatch.setattr(source, "_incremental_daily_rows", rows)
    monkeypatch.setattr(source, "_incremental_stamps", lambda _rows: dict(stamps))
    return source, reads


def test_rebuild_chunk_rereads_its_quarters_daily_files_under_todays_rules(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rule change reaches an unsettled quarter: the rebuild re-reads its daily
    files although their cursors are stored, adds only the newly kept row, and
    never rewrites a stored one."""
    run_at = datetime(2026, 1, 10, tzinfo=UTC)
    edgar = settings.edgar.model_copy(
        update={"index_first_year": 2026, "cache_dir": str(tmp_path / "edgar-cache")}
    )
    configured = settings.model_copy(update={"edgar": edgar})
    with open_for_write(configured) as conn:
        init_schema(conn)
    cik, other = "0000009999", "0000008888"
    kept = UnstampedFiling(cik, "New Corp", "10-K", f"{cik}-26-000001", date(2026, 1, 2))
    newly_kept = UnstampedFiling(
        other, "Other Corp", "10-K", f"{other}-26-000001", date(2026, 1, 2)
    )
    rule = {"rows": (kept,)}
    stamps = {
        (cik, kept.accession): _at(2026, 1, 2),
        (other, newly_kept.accession): _at(2026, 1, 2),
    }
    source, reads = _daily_quarter_source(
        configured, monkeypatch, run_at, {"form.20260102.idx": lambda: rule["rows"]}, stamps
    )
    seed = ingest_module._prepare_index(configured, source, run_at, quarter_filter=(2026, 1))
    with open_for_write(configured) as conn:
        assert ingest_module._write_index_state(conn, seed, run_at, "seed")[0] == 1
        first = conn.execute("SELECT * FROM filing_index").fetchall()
    # Today's rules keep a row the seed's rules dropped (say, a form added to
    # `events.sec_forms`); the nightly would never read this file again.
    rule["rows"] = (kept, newly_kept)
    reads.clear()
    later = run_at + timedelta(days=1)
    rebuilt = ingest_module._prepare_index(configured, source, later, quarter_filter=(2026, 1))
    assert set(reads) == {"form.20260102.idx"}
    assert [path for path, *_ in rebuilt.files] == ["daily-index/2026/QTR1/form.20260102.idx"]
    with open_for_write(configured) as conn:
        assert ingest_module._write_index_state(conn, rebuilt, later, "rebuild")[0] == 1
        rows = conn.execute("SELECT * FROM filing_index ORDER BY cik").fetchall()
        assert [row[0] for row in rows] == [other, cik]
        assert [row for row in rows if row[0] == cik] == first
    again = ingest_module._prepare_index(configured, source, later, quarter_filter=(2026, 1))
    with open_for_write(configured) as conn:
        assert ingest_module._write_index_state(conn, again, later, "rebuild-2")[0] == 0


def test_rebuild_unsettled_quarter_over_a_stored_revision_writes_no_row(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2703: re-reading the first listing and its corrected re-listing from the
    daily files adds nothing to a store that already holds both revisions."""
    run_at = datetime(2026, 2, 15, tzinfo=UTC)
    edgar = settings.edgar.model_copy(
        update={"index_first_year": 2026, "cache_dir": str(tmp_path / "edgar-cache")}
    )
    configured = settings.model_copy(update={"edgar": edgar})
    cik = "0000009999"
    accession = f"{cik}-26-000001"
    accepted = datetime(2026, 1, 13, 21, tzinfo=UTC)
    first = ingest_module.stored_index.Listing(
        cik, accession, "S-8", "New Corp", date(2026, 1, 13), accepted, date(2026, 1, 13), True, 0
    )
    corrected = replace(first, filed_on=date(2026, 1, 9), listed_on=date(2026, 1, 30))
    with open_for_write(configured) as conn:
        init_schema(conn)
        ingest_module.stored_index.insert_listings(conn, [first], accepted + timedelta(hours=3))
        ingest_module.stored_index.insert_listings(conn, [corrected], _at(2026, 1, 31))
        before = conn.execute("SELECT * FROM filing_index ORDER BY known_at").fetchall()
    assert len(before) == 2
    source, reads = _daily_quarter_source(
        configured,
        monkeypatch,
        run_at,
        {
            "form.20260113.idx": lambda: (
                UnstampedFiling(cik, "New Corp", "S-8", accession, date(2026, 1, 13)),
            ),
            "form.20260130.idx": lambda: (
                UnstampedFiling(cik, "New Corp", "S-8", accession, date(2026, 1, 9)),
            ),
        },
        {(cik, accession): accepted},
    )
    batch = ingest_module._prepare_index(configured, source, run_at, quarter_filter=(2026, 1))
    assert set(reads) == {"form.20260113.idx", "form.20260130.idx"}
    with open_for_write(configured) as conn:
        assert ingest_module._write_index_state(conn, batch, run_at, "rebuild")[0] == 0
        assert conn.execute("SELECT * FROM filing_index ORDER BY known_at").fetchall() == before


def test_incremental_rotation_reports_unchanged_issuers(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    edgar = settings.edgar.model_copy(update={"index_first_year": 2018, "verify_rotation_days": 1})
    configured = settings.model_copy(update={"edgar": edgar})
    with open_for_write(configured) as conn:
        init_schema(conn)
    source = _filings()
    assert _run(configured, filings=source, source="edgar", rebuild_index=True).ok
    enabled = configured.model_copy(
        update={"edgar": edgar.model_copy(update={"incremental_index": True})}
    )
    result = _run(enabled, filings=source, source="edgar")
    assert result.ok, result.runs[0].message
    messages = read(
        "SELECT message FROM ingestion_runs WHERE source = 'edgar_index' ORDER BY rowid"
    )
    assert "incremental_drift: 0" in messages[-1][0]


def test_incremental_rotation_reports_drift_without_writing_untouched_cik(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    edgar = settings.edgar.model_copy(update={"index_first_year": 2018, "verify_rotation_days": 1})
    configured = settings.model_copy(update={"edgar": edgar})
    with open_for_write(configured) as conn:
        init_schema(conn)
    assert _run(configured, filings=_filings(), source="edgar", rebuild_index=True).ok
    before = read("SELECT count(*) FROM listings")
    enabled = configured.model_copy(
        update={"edgar": edgar.model_copy(update={"incremental_index": True})}
    )
    result = _run(enabled, filings=_filings(acme_title="Different Stock"), source="edgar")
    assert result.ok, result.runs[0].message
    assert read("SELECT count(*) FROM listings") == before
    message = read(
        "SELECT message FROM ingestion_runs WHERE source = 'edgar_index' ORDER BY rowid"
    )[-1][0]
    assert "incremental_drift: 1" in message
    assert ACME in message


def test_per_name_edit_touches_only_named_cik_without_fingerprint_gate(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[str], list[tuple[Any, ...]]],
) -> None:
    edgar = settings.edgar.model_copy(update={"index_first_year": 2018})
    configured = settings.model_copy(update={"edgar": edgar})
    with open_for_write(configured) as conn:
        init_schema(conn)
    source = _filings()
    assert _run(configured, filings=source, source="edgar", rebuild_index=True).ok
    edited = edgar.model_copy(
        update={"incremental_index": True, "class_member_overrides": {ACME: "CommonClassA"}}
    )
    enabled = configured.model_copy(update={"edgar": edited})
    assert build_fingerprint(configured).hash == build_fingerprint(enabled).hash
    touched: list[frozenset[str]] = []
    original = ingest_module._touched_for_index

    def recording(*args: Any, **kwargs: Any) -> tuple[frozenset[str], frozenset[str]]:
        selected = original(*args, **kwargs)
        touched.append(selected[0])
        return selected

    monkeypatch.setattr(ingest_module, "_touched_for_index", recording)
    result = _run(enabled, filings=source, source="edgar")
    assert result.ok, result.runs[0].message
    assert len(touched) == 1 and ACME in touched[0] and DUAL not in touched[0]
    cursor = read(
        "SELECT chunk_cursor FROM ingestion_runs WHERE source = 'edgar_index' ORDER BY rowid"
    )[-1][0]
    assert json.loads(cursor)["per_name"]["edgar.class_member_overrides"] == {ACME: "CommonClassA"}


def test_seed_row_carries_touch_cursor_so_night_one_touches_incomplete_cik(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[str], list[tuple[Any, ...]]],
) -> None:
    """T320's filename trigger survives the seed: a CIK whose filename answer was
    partial in the seed's full build is touched on the first nightly."""
    edgar = settings.edgar.model_copy(update={"index_first_year": 2018})
    configured = settings.model_copy(update={"edgar": edgar})
    with open_for_write(configured) as conn:
        init_schema(conn)
    source = _filings()
    source.filename_incomplete_ciks = {DUAL}  # type: ignore[attr-defined]
    assert _run(configured, filings=source, source="edgar", rebuild_index=True).ok
    seed = json.loads(
        read(
            "SELECT chunk_cursor FROM ingestion_runs WHERE source = 'edgar_index' "
            "AND status = 'ok' ORDER BY rowid DESC LIMIT 1"
        )[0][0]
    )
    assert seed["touch"]["filename_incomplete"] == [DUAL]
    assert seed["snapshot"] == {
        cik: [list(pair) for pair in sorted(pairs)]
        for cik, pairs in ingest_module._snapshot_values(source.companies_snapshot()).items()
    }
    assert seed["snapshot"]
    del source.filename_incomplete_ciks  # type: ignore[attr-defined]
    enabled = configured.model_copy(
        update={"edgar": edgar.model_copy(update={"incremental_index": True})}
    )
    touched: list[frozenset[str]] = []
    original = ingest_module._touched_for_index

    def recording(*args: Any, **kwargs: Any) -> tuple[frozenset[str], frozenset[str]]:
        selected = original(*args, **kwargs)
        touched.append(selected[0])
        return selected

    monkeypatch.setattr(ingest_module, "_touched_for_index", recording)
    result = _run(enabled, filings=source, source="edgar")
    assert result.ok, result.runs[0].message
    assert len(touched) == 1 and DUAL in touched[0]


def test_touched_only_nightly_records_the_same_underived_set_as_a_full_run(
    settings: Settings, tmp_path: Path
) -> None:
    """T321's carry-forward in the driver: untouched CIKs are not marked underived."""
    edgar = settings.edgar.model_copy(update={"index_first_year": 2018})
    incremental = settings.model_copy(update={"edgar": edgar})
    full = incremental.model_copy(
        update={"store": incremental.store.model_copy(update={"path": str(tmp_path / "full.db")})}
    )

    def underived(configured: Settings) -> list[tuple[Any, ...]]:
        with duckdb.connect(configured.store.path, read_only=True) as conn:
            return conn.execute(
                "SELECT table_name, security_id, ticker, exchange, valid_from, known_at "
                "FROM master_underived WHERE run_id = (SELECT run_id FROM ingestion_runs "
                "WHERE source = 'edgar' ORDER BY rowid DESC LIMIT 1) ORDER BY ALL"
            ).fetchall()

    for configured in (incremental, full):
        with open_for_write(configured) as conn:
            init_schema(conn)
        assert _run(configured, filings=_filings(), source="edgar", rebuild_index=True).ok
    enabled = incremental.model_copy(
        update={"edgar": edgar.model_copy(update={"incremental_index": True})}
    )
    nightly = NOW + timedelta(days=1)
    assert _run(enabled, filings=_filings(), source="edgar", now=nightly).ok
    assert _run(full, filings=_filings(), source="edgar", now=nightly).ok
    assert underived(enabled) == underived(full)


def test_rebuild_index_resumes_after_the_last_partial_chunk(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resumed seed skips the quarters a same-fingerprint partial row covers."""
    edgar = settings.edgar.model_copy(update={"index_first_year": 2018})
    configured = settings.model_copy(update={"edgar": edgar})
    with open_for_write(configured) as conn:
        init_schema(conn)
        insert_row(
            conn,
            "ingestion_runs",
            {
                "run_id": "stopped-seed",
                "started_at": NOW,
                "finished_at": NOW,
                "source": "edgar_index",
                "status": "partial",
                "mode": "rebuild_index",
                "rows_added": 0,
                "chunk_cursor": "2018Q4",
                "message": f"rule_fingerprint: {build_fingerprint(configured).hash}; files_read: 0",
            },
        )
    quarters: list[tuple[int, int]] = []
    original = ingest_module._prepare_index

    def recording(*args: Any, **kwargs: Any) -> Any:
        quarters.append(kwargs["quarter_filter"])
        return original(*args, **kwargs)

    monkeypatch.setattr(ingest_module, "_prepare_index", recording)
    assert _run(configured, source="edgar", rebuild_index=True).ok
    assert quarters[0] == (2019, 1)
    assert all(quarter > (2018, 4) for quarter in quarters)


def test_rebuild_index_stops_at_a_chunk_boundary_when_the_disk_floor_is_crossed(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2841: the floor is read before every quarter chunk; once crossed, the next
    chunk is not fetched or written, no ok row lands and a rerun resumes."""
    from tradepartner import diskfloor

    edgar = settings.edgar.model_copy(update={"index_first_year": 2018})
    ingest_cfg = settings.ingest.model_copy(update={"min_free_disk_gb": 5.0})
    configured = settings.model_copy(update={"edgar": edgar, "ingest": ingest_cfg})
    with open_for_write(configured) as conn:
        init_schema(conn)
    quarters: list[tuple[int, int]] = []
    original = ingest_module._prepare_index

    def recording(*args: Any, **kwargs: Any) -> Any:
        quarters.append(kwargs["quarter_filter"])
        return original(*args, **kwargs)

    monkeypatch.setattr(ingest_module, "_prepare_index", recording)
    allowed = 2  # chunks that see enough free disk
    reads: list[int] = []

    def free(_path: Path) -> int:
        reads.append(1)
        return 10**15 if len(reads) <= allowed else 10**9

    monkeypatch.setattr(diskfloor, "free_bytes", free)
    stopped = _run(configured, source="edgar", rebuild_index=True)
    assert [run.status for run in stopped.runs] == [FAILED]
    assert "min_free_disk_gb" in stopped.runs[0].message
    assert "seed stopped" in stopped.runs[0].message
    assert "ingest not started" not in stopped.runs[0].message
    assert quarters == [(2018, 1), (2018, 2)]
    with duckdb.connect(configured.store.path, read_only=True) as conn:
        rows = conn.execute(
            "SELECT status, chunk_cursor FROM ingestion_runs WHERE source = 'edgar_index' "
            "ORDER BY rowid"
        ).fetchall()
    assert rows == [("partial", "2018Q1"), ("partial", "2018Q2")]

    quarters.clear()
    monkeypatch.setattr(diskfloor, "free_bytes", lambda _path: 10**15)
    assert _run(configured, source="edgar", rebuild_index=True).ok
    assert quarters[0] == (2018, 3)


def test_rebuild_index_disk_read_error_is_a_failed_row_and_final_publish_has_a_floor(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2857: an OSError reading the disk is a FAILED result, and the step after the
    last chunk checks the floor too."""
    from tradepartner import diskfloor

    edgar = settings.edgar.model_copy(update={"index_first_year": 2018})
    ingest_cfg = settings.ingest.model_copy(update={"min_free_disk_gb": 5.0})
    configured = settings.model_copy(update={"edgar": edgar, "ingest": ingest_cfg})
    with open_for_write(configured) as conn:
        init_schema(conn)

    def broken(_path: Path) -> int:
        raise OSError("gone")

    monkeypatch.setattr(diskfloor, "free_bytes", broken)
    result = _run(configured, source="edgar", rebuild_index=True)
    assert [run.status for run in result.runs] == [FAILED]
    assert "could not read free disk" in result.runs[0].message

    # Plenty of disk for every chunk; the read just before the final publish is low.
    real_stop = ingest_module._seed_floor_stop
    phase: list[str] = []

    monkeypatch.setattr(
        diskfloor,
        "free_bytes",
        lambda _path: 10**9 if phase and phase[-1].startswith("before the final") else 10**15,
    )

    def spy_final(cfg: Settings, cursor: str, where: str) -> Any:
        phase.append(where)
        return real_stop(cfg, cursor, where)

    monkeypatch.setattr(ingest_module, "_seed_floor_stop", spy_final)
    result = _run(configured, source="edgar", rebuild_index=True)
    assert [run.status for run in result.runs] == [FAILED]
    assert "before the final publish" in result.runs[0].message


def test_index_read_proxy_releases_store_before_next_fetch(
    settings: Settings,
) -> None:
    with open_for_write(settings) as conn:
        init_schema(conn)
    cursor = ingest_module._IndexReadProxy(settings).execute("SELECT count(*) FROM filing_index")
    # The buffered result remains valid while a different writer acquires the store.
    with open_for_write(settings) as conn:
        insert_row(
            conn,
            "ingestion_runs",
            {
                "run_id": "next-writer",
                "started_at": NOW,
                "finished_at": NOW,
                "source": "edgar_index",
                "status": "partial",
                "mode": "rebuild_index",
            },
        )
    assert cursor.fetchall() == [(0,)]


def test_index_bulk_insert_and_revision_use_first_known_row(settings: Settings) -> None:
    with open_for_write(settings) as conn:
        init_schema(conn)
        first = ingest_module.stored_index.Listing(
            ACME,
            f"{ACME}-19-000001",
            "10-K",
            "Acme Corp",
            date(2019, 3, 1),
            _at(2019, 3, 2),
            date(2019, 3, 2),
            False,
            7,
        )
        other = replace(first, cik=DUAL, accession=f"{DUAL}-19-000001")
        result = ingest_module._insert_index_listings(conn, (first, other), NOW)
        assert result.added == 2
        assert ingest_module._insert_index_listings(conn, (first, other), NOW).added == 0
        later = replace(
            first, filed_on=date(2019, 2, 28), listed_on=date(2019, 3, 3), is_daily=True
        )
        revised = ingest_module._insert_index_listings(conn, (later,), NOW + timedelta(days=2))
        assert revised.revised == 1
        rows = conn.execute(
            "SELECT filed_on, known_at, list_position FROM filing_index "
            "WHERE cik = ? ORDER BY known_at",
            [ACME],
        ).fetchall()
        assert len(rows) == 2
        assert rows[0] == (date(2019, 3, 1), _at(2019, 3, 2), 7)
        assert rows[1][0] == date(2019, 2, 28)


def test_driver_supplies_failure_fsn_and_clock_touches(settings: Settings) -> None:
    current = build_fingerprint(settings).per_name
    proposal = SimpleNamespace(rows=(), stamp_changed_ciks=frozenset())
    selected, _ = ingest_module._touched_for_index(
        settings,
        proposal,
        current,
        frozenset({ACME, DUAL}),
        NOW,
        source=_filings(),
        previous_snapshot={},
        current_snapshot={},
        previous_touch={"failures": {f"{ACME}-19-000001": [ACME, False, False]}},
        current_touch={
            "failures": {f"{ACME}-19-000001": [ACME, True, False]},
            "new_fsn_accessions": [f"{DUAL}-19-000001"],
            "accession_ciks": {f"{DUAL}-19-000001": [ACME, DUAL]},
            "settled_ciks": [DUAL],
            "lag_window_start_ciks": [ACME],
            "unread_run_reached_ciks": [DUAL],
            "newly_known_ciks": [ACME],
        },
    )
    assert {ACME, DUAL} <= selected


def test_rebuild_settled_quarter_preserves_stored_revision(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.adapters import edgar_raw

    run_at = datetime(2024, 6, 1, tzinfo=UTC)
    edgar = settings.edgar.model_copy(
        update={"index_first_year": 2024, "cache_dir": str(tmp_path / "edgar-cache")}
    )
    configured = settings.model_copy(update={"edgar": edgar})
    cik = "0001652044"
    accession = "0001652044-24-000022"
    accepted = datetime(2024, 1, 31, 20, tzinfo=UTC)
    first = ingest_module.stored_index.Listing(
        cik,
        accession,
        "10-K",
        "Alphabet Inc.",
        date(2024, 1, 30),
        accepted,
        date(2024, 1, 31),
        True,
        0,
    )
    corrected = replace(first, filed_on=date(2024, 1, 31), listed_on=date(2024, 2, 2))
    with open_for_write(configured) as conn:
        init_schema(conn)
        ingest_module.stored_index.insert_listings(conn, [first], accepted + timedelta(days=1))
        ingest_module.stored_index.insert_listings(conn, [corrected], accepted + timedelta(days=3))
    fixture = (Path(__file__).parent / "fixtures/edgar/filing_index_2024_qtr1.txt").read_text()
    lines = fixture.splitlines()
    text = "\n".join([*lines[:8], next(line for line in lines if accession in line)]) + "\n"
    path = tmp_path / "edgar-cache/index/2024-QTR1.idx.gz"
    path.parent.mkdir(parents=True)
    path.write_bytes(gzip.compress(text.encode()))
    stat = path.stat()
    path.with_name(f"{path.name}.validators.json").write_text(
        json.dumps(
            {
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "last_modified": "Wed, 01 May 2024 14:00:00 GMT",
            }
        )
    )
    monkeypatch.setattr(edgar_raw, "cached_quarterly_index", lambda *_a, **_k: (path, True))
    source = EdgarFilingSource(configured, clock=lambda: run_at)
    monkeypatch.setattr(source, "_incremental_stamps", lambda _rows: {(cik, accession): accepted})
    batch = ingest_module._prepare_index(configured, source, run_at, quarter_filter=(2024, 1))
    assert len(batch.files) == 1 and batch.files[0][0].endswith("form.idx")
    assert batch.proposal.rows == ()
    with open_for_write(configured) as conn:
        added, _ = ingest_module._write_index_state(conn, batch, run_at, "rebuild-revision")
        assert added == 0
        assert conn.execute("SELECT count(*) FROM filing_index").fetchone() == (2,)


_QUARTERLY_BODY = (
    b"10-K" + b" " * 12 + b"New Corp" + b" " * 46 + b"999"
    b"         2025-02-03  edgar/data/999/0000000999-25-000001.txt\n"
)
_STALE_QUARTERLY_BODY = b"stale body with no sidecar\n"
_QUARTERLY_LAST_MODIFIED = "Wed, 01 Apr 2026 12:00:00 GMT"


class _QuarterlyRequests:
    """Counts each quarterly conditional GET."""

    def __init__(self) -> None:
        self.count = 0

    def counted(self, _body: bytes) -> None:
        self.count += 1


def _quarterly_source(
    configured: Settings, monkeypatch: pytest.MonkeyPatch, run_at: datetime
) -> tuple[EdgarFilingSource, _QuarterlyRequests]:
    """An EDGAR source over a settled quarterly cache, its real conditional GET
    answered offline by a mock transport; `requests` counts each (no network)."""
    from tradepartner.adapters import edgar_raw

    (Path(configured.edgar.cache_dir) / "index").mkdir(parents=True, exist_ok=True)
    requests = _QuarterlyRequests()

    def handle(request: httpx.Request) -> httpx.Response:
        # The fetched body differs from the cached one for a pre-sidecar
        # quarter; the chunk quarter's own body is inert (no rows).
        requests.counted(len(request.content))
        body = _QUARTERLY_BODY if "2025" in request.url.path else _STALE_QUARTERLY_BODY
        return httpx.Response(
            200, content=body, headers={"Last-Modified": _QUARTERLY_LAST_MODIFIED}
        )

    client = httpx.Client(transport=httpx.MockTransport(handle))
    source = EdgarFilingSource(configured, client=client, clock=lambda: run_at)
    monkeypatch.setattr(
        edgar_raw, "daily_index_listing", lambda *_a, **_k: {"directory": {"item": []}}
    )
    monkeypatch.setattr(source, "_incremental_stamps", lambda _rows: {})
    return source, requests


def _quarterly_settings(settings: Settings, tmp_path: Path, first_year: int) -> Settings:
    edgar = settings.edgar.model_copy(
        update={"index_first_year": first_year, "cache_dir": str(tmp_path / "edgar-cache")}
    )
    return settings.model_copy(
        update={
            "edgar": edgar,
            "sec_edgar_user_agent": SecretStr("TradePartner test-agent test@example.com"),
        }
    )


def _write_quarterly(
    settings: Settings, year: int, quarter: int, body: bytes, *, sidecar: bool
) -> Path:
    """A cached quarterly file, with its sidecar or (pre-sidecar) without one."""
    path = Path(settings.edgar.cache_dir) / "index" / f"{year}-QTR{quarter}.idx.gz"
    path.write_bytes(gzip.compress(body, mtime=0))
    if sidecar:
        stat = path.stat()
        path.with_name(f"{path.name}.validators.json").write_text(
            json.dumps(
                {
                    "size": stat.st_size,
                    "mtime_ns": stat.st_mtime_ns,
                    "last_modified": _QUARTERLY_LAST_MODIFIED,
                }
            )
        )
    return path


def test_rebuild_refetches_a_settled_quarter_cached_without_a_sidecar(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3908: a rebuild chunk for (2026, 1) also walks every other settled cached
    quarter to fill its listing dates. One cached without `.validators.json` is
    an unknown validator: it is refetched and given a sidecar, never crashed on."""
    run_at = datetime(2026, 5, 20, tzinfo=UTC)
    configured = _quarterly_settings(settings, tmp_path, 2025)
    with open_for_write(configured) as conn:
        init_schema(conn)
    source, requests = _quarterly_source(configured, monkeypatch, run_at)
    # All but the chunk's own quarter carry sidecars (normal for the fetch
    # path); 2025-Q1 predates them, as the issue reports, and is only reached
    # through the settled-day walk, not as a chunk quarter.
    without = _write_quarterly(configured, 2025, 1, _STALE_QUARTERLY_BODY, sidecar=False)
    _write_quarterly(configured, 2025, 2, _STALE_QUARTERLY_BODY, sidecar=True)
    _write_quarterly(configured, 2025, 3, _STALE_QUARTERLY_BODY, sidecar=True)
    _write_quarterly(configured, 2025, 4, _STALE_QUARTERLY_BODY, sidecar=True)
    assert not without.with_name(f"{without.name}.validators.json").exists()
    # Stamp the laid-out body with known_at so its one listing reaches the
    # chunk (the fetch path always stamps its rows; the column parser alone
    # has no SEC submission stamp).
    monkeypatch.setattr(
        source,
        "_incremental_stamps",
        lambda rows: {
            (cik, accession): _at(2025, 2, 3)
            for cik, records in rows.items()
            for accession in records
        },
    )
    batch = ingest_module._prepare_index(configured, source, run_at, quarter_filter=(2026, 1))
    # The chunk's own quarter reaches its listing date through the fetch path it
    # always used; the pre-sidecar quarter is fetched once more, by the walk,
    # unconditionally (no validator to send), and given a sidecar.
    assert requests.count == 2
    assert without.with_name(f"{without.name}.validators.json").is_file()
    assert gzip.decompress(without.read_bytes()) == _QUARTERLY_BODY
    # The refetched (changed) quarter is reconciled, not only dated: the row of
    # its new body is in the chunk that read it.
    with open_for_write(configured) as conn:
        ingest_module._write_index_state(conn, batch, run_at, "rebuild-no-sidecar")
        assert conn.execute("SELECT cik, form FROM filing_index").fetchall() == [
            ("0000000999", "10-K")
        ]


def test_a_quarter_open_at_start_is_not_refetched_by_a_later_chunk(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3908: a chunk runs with a clock later than the night's `now`, so the
    quarters it walks are `now`'s settled ones. A sidecar-less cache at 2026-Q1,
    still open when the source started (and after `now`), is neither read nor
    fetched: its listing date is left to the nightly that runs with that `now`."""
    run_at = datetime(2026, 3, 20, tzinfo=UTC)
    later = run_at + timedelta(days=30)
    configured = _quarterly_settings(settings, tmp_path, 2025)
    with open_for_write(configured) as conn:
        init_schema(conn)
    source, requests = _quarterly_source(configured, monkeypatch, run_at)
    _write_quarterly(configured, 2025, 4, _STALE_QUARTERLY_BODY, sidecar=True)
    open_quarter = _write_quarterly(configured, 2026, 1, _STALE_QUARTERLY_BODY, sidecar=False)
    assert source._settled((2026, 1), later) and not source._settled_before_restart((2026, 1))
    ingest_module._prepare_index(configured, source, later, quarter_filter=(2025, 4))
    assert not open_quarter.with_name(f"{open_quarter.name}.validators.json").exists()
    # 2025-Q4, its chunk quarter, is fetched once (it carries a sidecar, so the
    # request is conditional); the walk over 2025-Q1..Q3 finds no file there.
    assert requests.count == 1


def test_quarter_last_modified_is_none_without_a_usable_sidecar(tmp_path: Path) -> None:
    """`_quarter_last_modified` never raises: an absent, unreadable, unbound or
    unparseable sidecar all mean "unknown validator"."""
    path = tmp_path / "2026-QTR1.idx.gz"
    path.write_bytes(gzip.compress(b"body", mtime=0))
    sidecar = path.with_name(f"{path.name}.validators.json")
    assert ingest_module._quarter_last_modified(path) is None
    sidecar.write_text("{not json")
    assert ingest_module._quarter_last_modified(path) is None
    stat = path.stat()
    for last_modified in ("not a date", "Wed, 01 Apr 2026 12:00:00"):
        sidecar.write_text(
            json.dumps(
                {
                    "size": stat.st_size,
                    "mtime_ns": stat.st_mtime_ns,
                    "last_modified": last_modified,
                }
            )
        )
        assert ingest_module._quarter_last_modified(path) is None
    # A sidecar that does not bind to the file (by size or mtime) is stale: a
    # replaced body must not be dated by the old sidecar's Last-Modified.
    for size, mtime_ns in (
        (stat.st_size + 1, stat.st_mtime_ns),
        (stat.st_size, stat.st_mtime_ns + 1),
    ):
        sidecar.write_text(
            json.dumps(
                {
                    "size": size,
                    "mtime_ns": mtime_ns,
                    "last_modified": _QUARTERLY_LAST_MODIFIED,
                }
            )
        )
        assert ingest_module._quarter_last_modified(path) is None
    sidecar.write_text(
        json.dumps(
            {
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "last_modified": _QUARTERLY_LAST_MODIFIED,
            }
        )
    )
    assert ingest_module._quarter_last_modified(path) == datetime(2026, 4, 1, 12, tzinfo=UTC)


def test_incremental_snapshot_rename_confirms_on_second_night(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    edgar = settings.edgar.model_copy(update={"index_first_year": 2018})
    seeded = settings.model_copy(update={"edgar": edgar})
    with open_for_write(seeded) as conn:
        init_schema(conn)
    first = _with_renamed_stat("STAT", FETCHED_AT)
    assert _run(seeded, filings=first, source="edgar", rebuild_index=True).ok
    enabled = seeded.model_copy(
        update={"edgar": edgar.model_copy(update={"incremental_index": True})}
    )
    for days in (3, 4):
        now = NOW + timedelta(days=days)
        source = _with_renamed_stat("STAX", FETCHED_AT + timedelta(days=days))
        result = _run(enabled, filings=source, source="edgar", now=now)
        assert result.ok, result.runs[0].message
    assert read(
        "SELECT ticker, provenance, valid_from FROM listings "
        f"WHERE security_id = '{STAT}' ORDER BY valid_from"
    ) == [
        ("STAT", "snapshot_static", date(2018, 3, 5)),
        ("STAX", "snapshot", date(2019, 7, 1)),
    ]
    assert read(f"SELECT count(*) FROM snapshot_sightings WHERE cik = '{STAT}'") == [(1,)]


def test_incremental_rebuild_flags_take_full_path(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    edgar = settings.edgar.model_copy(
        update={"incremental_index": True, "statement_facts_enabled": True}
    )
    configured = settings.model_copy(update={"edgar": edgar})
    with open_for_write(configured) as conn:
        init_schema(conn)

    def limited(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("rebuild must use the full source")

    monkeypatch.setattr(ingest_module, "_prepare_indexed_filings", limited)
    result = _run(configured, filings=_filings(), source="edgar", rebuild_statement_facts=True)
    assert result.ok, result.runs[0].message


def test_index_key_off_run_never_touches_the_index_path(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[str], list[tuple[Any, ...]]],
) -> None:
    """Unchanged paths: with `edgar.incremental_index` off, the nightly is today's."""
    assert settings.edgar.incremental_index is False

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the key-off run must not reach the index driver")

    for name in (
        "_index_gate",
        "_prepare_index",
        "_prepare_indexed_filings",
        "_write_indexed_filings",
        "_write_index_state",
    ):
        monkeypatch.setattr(ingest_module, name, forbidden)
    source = _filings()
    monkeypatch.setattr(source, "incremental_index", forbidden)
    result = _run(settings, filings=source)
    assert [(run.source, run.status) for run in result.runs] == [("edgar", OK), ("alpaca", OK)]
    assert "index_" not in result.runs[0].message
    assert read("SELECT count(*) FROM ingestion_runs WHERE source = 'edgar_index'") == [(0,)]
    assert read("SELECT count(*) FROM filing_index") == [(0,)]
    assert read("SELECT count(*) FROM edgar_index_files") == [(0,)]


def test_store_guard_refuses_the_default_store_path() -> None:
    """A test whose settings fell back to the default path fails, never opens it."""
    default = Settings(_env_file=None)
    with pytest.raises(AssertionError, match="outside tmp_path"):
        duckdb.connect(default.store.path, read_only=True)


def test_edgar_backfill_since_keeps_full_master_history_with_index_key_on(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    from tradepartner.backfill import backfill

    enabled = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"incremental_index": True})}
    )
    result = backfill(
        enabled,
        prices=_Prices(),
        filings=_with_renamed_stat("STAT", FETCHED_AT),
        since=date(2019, 6, 28),
        source="edgar",
        clock=lambda: NOW,
    )
    assert result.ok, result.runs[0].message
    assert read(f"SELECT count(*) FROM securities WHERE cik = '{STAT}'") == [(1,)]


@pytest.mark.parametrize(
    ("listing_day", "edgar_fails", "backfill"),
    [
        (date(2019, 7, 1), True, True),
        (date(2019, 7, 2), True, False),
        (date(2019, 7, 1), False, False),
    ],
)
def test_edgar_gap_backfills_only_names_listed_on_the_missed_session(
    settings: Settings,
    read: Callable[[str], list[tuple[Any, ...]]],
    listing_day: date,
    edgar_fails: bool,
    backfill: bool,
) -> None:
    """A recovered master fills only the failed evening's eligible new names."""

    class Broken(FixtureFilingSource):
        def companies_snapshot(self) -> Any:
            raise RuntimeError("SEC 403")

    x = "0000000003"
    accession = f"{x}-19-000001"
    accepted = _at(listing_day.year, listing_day.month, listing_day.day)
    new_filing = _new_gap_filing(x, accession, accepted)
    first_day = date(2019, 7, 1)
    second_day = date(2019, 7, 2)
    first_at = datetime(2019, 7, 2, 2, tzinfo=UTC)
    second_at = datetime(2019, 7, 3, 2, tzinfo=UTC)
    assert _run(settings).ok
    first_prices = _Prices()
    first = _run(
        settings,
        first_prices,
        now=first_at,
        filings=_filings(cls=Broken) if edgar_fails else _filings(**new_filing),
    )
    assert first.runs[-1].status == OK
    assert (("bars", tuple(sorted((*IDS, x))), first_day, first_day) in first_prices.calls) == (
        not edgar_fails
    )

    second_prices = _Prices()
    assert _run(settings, second_prices, now=second_at, filings=_filings(**new_filing)).ok
    assert (("bars", (x,), first_day, first_day) in second_prices.calls) == backfill
    assert ("bars", tuple(sorted((*IDS, x))), second_day, second_day) in second_prices.calls
    rows = read(
        f"SELECT session, known_at FROM prices_daily WHERE security_id='{x}' ORDER BY session"
    )
    expected = [first_day, second_day] if backfill or not edgar_fails else [second_day]
    assert [day for day, _ in rows] == expected
    if backfill:
        assert rows[0][1] == second_at


def _new_gap_filing(x: str, accession: str, accepted: datetime) -> dict[str, Any]:
    """A new listed common name first discoverable on `accepted`'s session."""
    return {
        "extra_index": [FilingIndexEntry(x, "New Corp", "10-K", accession, accepted)],
        "extra_covers": [
            CoverPage(x, accession, accepted, (CoverListing("Common Stock", "NEW", "NYSE"),))
        ],
        "extra_headers": [FilingHeader(x, accession, "10-K", 3571, accepted)],
    }


def test_edgar_gap_fetch_failure_does_not_fail_todays_prices(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """The extra gap request may fail without rolling back today's bars."""

    class Broken(FixtureFilingSource):
        def companies_snapshot(self) -> Any:
            raise RuntimeError("SEC 403")

    class GapError(_Prices):
        def bars(self, security_ids: Sequence[str], start: date, end: date) -> list[Bar]:
            if start == date(2019, 7, 1) and end == start:
                raise RuntimeError("gap endpoint down")
            return super().bars(security_ids, start, end)

    x = "0000000003"
    first = date(2019, 7, 1)
    second = date(2019, 7, 2)
    assert _run(settings).ok
    assert (
        _run(settings, now=datetime(2019, 7, 2, 2, tzinfo=UTC), filings=_filings(cls=Broken))
        .runs[-1]
        .status
        == OK
    )
    filings = _filings(**_new_gap_filing(x, f"{x}-19-000001", _at(2019, 7, 1)))
    recovered = _run(settings, GapError(), now=datetime(2019, 7, 3, 2, tzinfo=UTC), filings=filings)
    assert recovered.ok
    assert "edgar-gap backfill skipped 2019-07-01: RuntimeError" in recovered.runs[-1].message
    assert read(f"SELECT session FROM prices_daily WHERE security_id='{x}'") == [(second,)]
    retry = _Prices()
    assert _run(settings, retry, now=datetime(2019, 7, 4, 2, tzinfo=UTC), filings=filings).ok
    assert ("bars", (x,), first, first) in retry.calls


def test_edgar_gap_missing_bar_is_attempted_once_and_expires(
    settings: Settings,
) -> None:
    """A name Alpaca never traded cannot pin subsequent daily requests."""

    class Broken(FixtureFilingSource):
        def companies_snapshot(self) -> Any:
            raise RuntimeError("SEC 403")

    x = "0000000003"
    first = date(2019, 7, 1)
    settings = settings.model_copy(
        update={"ingest": settings.ingest.model_copy(update={"max_missing_share": 1.0})}
    )
    assert _run(settings).ok
    assert (
        _run(settings, now=datetime(2019, 7, 2, 2, tzinfo=UTC), filings=_filings(cls=Broken))
        .runs[-1]
        .status
        == OK
    )
    filings = _filings(**_new_gap_filing(x, f"{x}-19-000001", _at(2019, 7, 1)))
    for day in (2, 3, 5, 8, 9, 10):
        prices = _Prices(missing={x})
        result = _run(
            settings, prices, now=datetime(2019, 7, day + 1, 2, tzinfo=UTC), filings=filings
        )
        assert result.ok
        assert (("bars", (x,), first, first) in prices.calls) == (day == 2)
        assert (
            "actions",
            tuple(sorted((*IDS, x))),
            date(2019, 7, 1),
            date(2019, 7, day),
        ) in prices.calls
        if day == 10:
            assert "edgar-gap expired 2019-07-01" in result.runs[-1].message


def test_edgar_gap_fetches_actions_for_name_delisted_before_recovery(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """A gap day's split is retained for a name no longer in today's fetch set."""

    class Broken(FixtureFilingSource):
        def companies_snapshot(self) -> Any:
            raise RuntimeError("SEC 403")

    x = "0000000003"
    gap = date(2019, 7, 1)
    assert _run(settings).ok
    assert (
        _run(settings, now=datetime(2019, 7, 2, 2, tzinfo=UTC), filings=_filings(cls=Broken))
        .runs[-1]
        .status
        == OK
    )
    records = _new_gap_filing(x, f"{x}-19-000001", _at(2019, 7, 1))
    records["delistings"] = [
        DelistingFiling(x, "25", "Common Stock", "NYSE", f"{x}-19-000025", _at(2019, 7, 2), gap)
    ]
    action = CorporateAction(
        x, ActionType.SPLIT, gap, 2.0, action_first_seen_known_at(gap), "alpaca"
    )
    prices = _Prices(actions=[action])
    result = _run(
        settings, prices, now=datetime(2019, 7, 3, 2, tzinfo=UTC), filings=_filings(**records)
    )
    assert result.ok
    assert ("bars", (x,), gap, gap) in prices.calls
    assert (
        "actions",
        tuple(sorted((*IDS, x))),
        gap,
        date(2019, 7, 2),
    ) in prices.calls
    assert ("bars", tuple(sorted(IDS)), date(2019, 7, 2), date(2019, 7, 2)) in prices.calls
    assert read(f"SELECT session FROM prices_daily WHERE security_id='{x}'") == [(gap,)]
    assert read(f"SELECT action_type FROM corporate_actions WHERE security_id='{x}'") == [
        ("split",)
    ]


def test_edgar_gap_process_date_action_is_written_once_with_todays_bars(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """An action processed on the gap day may have a later ex-date."""

    class Broken(FixtureFilingSource):
        def companies_snapshot(self) -> Any:
            raise RuntimeError("SEC 403")

    class ProcessDatePrices(_Prices):
        def corporate_actions(
            self, security_ids: Sequence[str], start: date, end: date
        ) -> list[CorporateAction]:
            self.calls.append(("actions", tuple(security_ids), start, end))
            lag = timedelta(days=settings.alpaca.actions_process_lag_days)
            return [action] if x in security_ids and start - lag <= gap <= end + lag else []

    x = "0000000003"
    gap = date(2019, 7, 1)
    today = date(2019, 7, 2)
    action = CorporateAction(
        x,
        ActionType.DIVIDEND,
        today,
        0.10,
        action_first_seen_known_at(today),
        "alpaca",
        source_action_id="gap-dividend",
    )
    assert _run(settings).ok
    assert (
        _run(settings, now=datetime(2019, 7, 2, 2, tzinfo=UTC), filings=_filings(cls=Broken))
        .runs[-1]
        .status
        == OK
    )
    filings = _filings(**_new_gap_filing(x, f"{x}-19-000001", _at(2019, 7, 1)))
    prices = ProcessDatePrices()
    assert _run(settings, prices, now=datetime(2019, 7, 3, 2, tzinfo=UTC), filings=filings).ok
    assert (
        "actions",
        tuple(sorted((*IDS, x))),
        gap,
        today,
    ) in prices.calls
    assert ("bars", (x,), gap, gap) in prices.calls
    assert read("SELECT count(*) FROM prices_daily WHERE session='2019-07-02'") == [(5,)]
    assert read(f"SELECT count(*) FROM corporate_actions WHERE security_id='{x}'") == [(1,)]
    assert _run(
        settings, ProcessDatePrices(), now=datetime(2019, 7, 4, 2, tzinfo=UTC), filings=filings
    ).ok
    assert read(f"SELECT count(*) FROM corporate_actions WHERE security_id='{x}'") == [(1,)]


def test_edgar_gap_write_error_falls_back_to_daily_prices(
    settings: Settings,
    read: Callable[[str], list[tuple[Any, ...]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recovered action write error rolls back and retries today's chunk."""

    class Broken(FixtureFilingSource):
        def companies_snapshot(self) -> Any:
            raise RuntimeError("SEC 403")

    x = "0000000003"
    gap = date(2019, 7, 1)
    assert _run(settings).ok
    assert (
        _run(settings, now=datetime(2019, 7, 2, 2, tzinfo=UTC), filings=_filings(cls=Broken))
        .runs[-1]
        .status
        == OK
    )
    filings = _filings(**_new_gap_filing(x, f"{x}-19-000001", _at(2019, 7, 1)))
    original = ingest_module._add_actions
    calls = [0]

    def fail_once(*args: Any, **kwargs: Any) -> int:
        calls[0] += 1
        if calls[0] == 1:
            raise ValueError("gap action write")
        return original(*args, **kwargs)

    monkeypatch.setattr(ingest_module, "_add_actions", fail_once)
    result = _run(settings, now=datetime(2019, 7, 3, 2, tzinfo=UTC), filings=filings)
    assert result.ok
    assert "edgar-gap backfill skipped 2019-07-01: ValueError" in result.runs[-1].message
    assert read("SELECT count(*) FROM prices_daily WHERE session='2019-07-02'") == [(5,)]
    assert read(f"SELECT session FROM prices_daily WHERE security_id='{x}'") == [
        (date(2019, 7, 2),)
    ]
    assert _run(settings, now=datetime(2019, 7, 4, 2, tzinfo=UTC), filings=filings).ok
    assert (gap,) in read(f"SELECT session FROM prices_daily WHERE security_id='{x}'")


def test_one_source_only(settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]) -> None:
    result = _run(settings, source="edgar")
    assert [r.source for r in result.runs] == ["edgar"]
    assert _counts(read)["prices_daily"] == 0


class _Counted(FixtureFilingSource):
    """Sets the attributes the real EDGAR adapter exposes (T11b, T11c) only
    inside its calls, as the adapter does: `filing_index` resets its two,
    `facts` adds one unstamped fact per CIK asked (#172)."""

    skipped: Any = 3

    def filing_index(self, since: datetime | None = None) -> list[FilingIndexEntry]:
        self.unstamped_filings = ["a", "b"]
        self.skipped_filers = type(self).skipped
        return super().filing_index(since)

    def facts(self, cik: str, names: Sequence[str]) -> list[FactRecord]:
        self.unstamped_facts = [*getattr(self, "unstamped_facts", []), cik]
        return super().facts(cik, names)


@pytest.mark.parametrize("skipped", [("d", "e", "f"), 3])
def test_edgar_run_message_carries_the_adapter_counts(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]], skipped: Any
) -> None:
    class Counted(_Counted):
        pass

    Counted.skipped = skipped
    result = _run(settings, filings=_filings(cls=Counted), source="edgar")
    counts = (
        "; unstamped: 2 filings, 2 facts; skipped filers: 3; chain_candidates: none; "
        "missing benchmarks:"
    )
    assert result.runs[0].status == OK
    assert counts in result.runs[0].message
    assert counts in read("SELECT message FROM ingestion_runs")[0][0]


def test_edgar_run_message_names_only_the_counts_the_source_exposes(settings: Settings) -> None:
    class OnlyFacts(FixtureFilingSource):
        unstamped_facts = ("c",)

    off = _switched(settings, False)  # the statement counts are their own tests' job
    message = _run(off, filings=_filings(cls=OnlyFacts), source="edgar").runs[0].message
    assert " facts; unstamped: 1 facts; chain_candidates: none; missing benchmarks:" in message


def test_edgar_run_message_carries_the_fsn_counts(settings: Settings) -> None:
    """T11c: FSN re-issues, duplicates and periods whose re-issue could not be
    checked, before the benchmarks list so the length cap never cuts them.
    T11d adds `.fsn_missing`: older cover-form accessions absent from FSN."""

    class Fsn(FixtureFilingSource):
        fsn_reissued = 2
        fsn_duplicates = 1
        fsn_reissue_undetected = 3
        fsn_incomplete_listings = 4
        cover_incomplete_listings = 6  # #612: per-document cover parses
        fsn_missing = 5

    message = _run(settings, filings=_filings(cls=Fsn), source="edgar").runs[0].message
    counts = (
        "; FSN re-issued: 2; FSN duplicates: 1; FSN re-issues unchecked: 3; "
        "FSN incomplete listings: 4; cover incomplete listings: 6; FSN missing: 5; "
        "chain_candidates: none; missing"
    )
    assert counts in message


def test_edgar_run_message_carries_the_exchange_axis_mismatch_counts(settings: Settings) -> None:
    """#1541 (T178): listings whose exchange-axis member names another venue
    than their value are kept and counted on the run row, FSN and per
    document, beside the incomplete listings."""

    class Mismatched(FixtureFilingSource):
        cover_incomplete_listings = 6
        fsn_exchange_axis_mismatch = 7
        cover_exchange_axis_mismatch = 8

    message = _run(settings, filings=_filings(cls=Mismatched), source="edgar").runs[0].message
    counts = (
        "; cover incomplete listings: 6; FSN exchange-axis mismatches: 7; "
        "cover exchange-axis mismatches: 8; chain_candidates: none; missing"
    )
    assert counts in message


def test_edgar_run_message_carries_the_pre_xml_delistings_count(settings: Settings) -> None:
    """T11f: a Form 25/25-NSE skipped pre-fetch (not XML); #3084: an issuer's
    HTML Form 25 read with no class or exchange."""

    class Delistings(FixtureFilingSource):
        pre_xml_delistings = 7
        pre_floor_delistings = 9
        unread_html_delistings = 3
        unstamped_delistings = 2

    message = _run(settings, filings=_filings(cls=Delistings), source="edgar").runs[0].message
    assert (
        "; pre-XML delistings: 7; pre-floor delistings: 9; unread HTML delistings: 3; "
        "unstamped delistings: 2; "
        "chain_candidates: none; missing" in message
    )


def test_edgar_run_message_carries_the_failure_policy_counts(settings: Settings) -> None:
    """T11h: failed filings, quarantined accessions and facts missing; #566:
    empty bulk zip members; #576: empty per-CIK API answers; #599: payloads
    with `facts` but no `cik`; #610: company values dropped after capping."""

    class Failing(FixtureFilingSource):
        failed_filings = 2
        quarantined = 1
        facts_missing = 4
        facts_bulk_empty = 3  # #566
        submissions_bulk_empty = 5
        facts_api_empty = 6  # #576
        submissions_api_empty = 7
        facts_bulk_keyless = 8  # #599
        facts_api_keyless = 9
        facts_capped_dropped = frozenset({("acc", "name", "day")})  # #610 X2: dropped keys
        bulk_not_modified = 2  # #2594: kept bulk zips

    message = _run(settings, filings=_filings(cls=Failing), source="edgar").runs[0].message
    counts = (
        "; failed filings: 2; quarantined: 1; facts missing: 4"
        "; empty bulk facts: 3; empty bulk submissions: 5; bulk zips kept (304): 2"
        "; empty API facts: 6; empty API submissions: 7"
        "; keyless bulk facts: 8; keyless API facts: 9; capped facts dropped: 1; "
        "chain_candidates: none; missing"
    )
    assert counts in message


class _RecordFailures(FixtureFilingSource):
    """Records every `record_failures()` call on a list shared with the test."""

    def __init__(self, calls: list[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._calls = calls

    def record_failures(self) -> None:
        self._calls.append("called")


def test_after_commit_is_called_only_after_a_committed_ok_edgar_chunk(
    settings: Settings,
) -> None:
    calls: list[str] = []
    filings = _filings(cls=lambda **kw: _RecordFailures(calls, **kw))
    result = _run(settings, filings=filings, source="all")
    assert result.ok
    assert calls == ["called"]  # once for edgar; alpaca has no `record_failures`


def test_after_commit_is_not_called_for_a_dry_run(settings: Settings) -> None:
    calls: list[str] = []
    filings = _filings(cls=lambda **kw: _RecordFailures(calls, **kw))
    result = _run(settings, filings=filings, source="edgar", dry_run=True)
    assert result.runs[0].status == OK
    assert calls == []


def test_after_commit_is_not_called_for_a_failed_chunk(settings: Settings) -> None:
    calls: list[str] = []

    class Broken(_RecordFailures):
        def facts(self, cik: str, names: Sequence[str]) -> list[FactRecord]:
            raise RuntimeError("companyfacts 503")

    filings = _filings(cls=lambda **kw: Broken(calls, **kw))
    result = _run(settings, filings=filings, source="edgar")
    assert result.runs[0].status == FAILED
    assert calls == []


def test_after_commit_exception_leaves_status_ok_and_the_committed_row_untouched(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    class Boom(FixtureFilingSource):
        def record_failures(self) -> None:
            raise RuntimeError("disk full")

    result = _run(settings, filings=_filings(cls=Boom), source="edgar")
    run = result.runs[0]
    assert run.status == OK
    assert "after_commit: RuntimeError: disk full" in run.message
    stored_message = read("SELECT message FROM ingestion_runs WHERE source = 'edgar'")[0][0]
    assert "after_commit" not in stored_message  # the committed row was never rewritten


def test_check_failures_raising_fails_the_chunk_with_one_failed_run_row(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    class Unhealthy(FixtureFilingSource):
        def check_failures(self) -> None:
            raise RuntimeError("too many failures")

    result = _run(settings, filings=_filings(cls=Unhealthy), source="edgar")
    assert result.runs[0].status == FAILED
    assert "too many failures" in result.runs[0].message
    assert read("SELECT source, status FROM ingestion_runs") == [("edgar", FAILED)]


class _RecordsFailedCheck(FixtureFilingSource):
    """A source whose `check_failures` raises and that counts the
    `record_failed_check` calls (#610 policy 2)."""

    recorded = 0
    fails = True

    def check_failures(self) -> None:
        if self.fails:
            raise RuntimeError("too many failures")

    def record_failed_check(self) -> None:
        type(self).recorded += 1


def test_a_failed_check_records_the_failures_before_the_chunk_fails(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """#610 policy 2: the failures reach disk although nothing commits, so the
    owner can accept them; the check's own message is the run's message."""
    _RecordsFailedCheck.recorded = 0
    result = _run(settings, filings=_filings(cls=_RecordsFailedCheck), source="edgar")
    assert result.runs[0].status == FAILED
    assert "too many failures" in result.runs[0].message
    assert _RecordsFailedCheck.recorded == 1
    assert read("SELECT source, status FROM ingestion_runs") == [("edgar", FAILED)]


def test_a_dry_run_or_a_passing_check_records_no_failed_check(settings: Settings) -> None:
    _RecordsFailedCheck.recorded = 0
    _run(settings, source="edgar")  # a real run first, so the store exists
    result = _run(settings, filings=_filings(cls=_RecordsFailedCheck), source="edgar", dry_run=True)
    assert result.runs[0].status == FAILED
    assert _RecordsFailedCheck.recorded == 0

    class Passing(_RecordsFailedCheck):
        fails = False

    assert _run(settings, filings=_filings(cls=Passing), source="edgar").runs[0].status == OK
    assert _RecordsFailedCheck.recorded == 0


def test_a_failing_record_keeps_the_check_message(settings: Settings) -> None:
    class RecordBoom(_RecordsFailedCheck):
        def record_failed_check(self) -> None:
            raise OSError("disk full")

    run = _run(settings, filings=_filings(cls=RecordBoom), source="edgar").runs[0]
    assert run.status == FAILED
    assert "too many failures" in run.message and "disk full" in run.message


class _Validating(_RecordsFailedCheck):
    """A source that records `bad` parse failures on its validation
    collector during the fetch pass (#578), as the EDGAR adapter does. Its
    `check_failures` raises, so a test sees whether the gate ran first."""

    bad: tuple[tuple[str, str, Exception], ...] = ()
    facts_bulk_empty = 62  # #566: counted, never failed
    validation_failures: ValidationFailures

    def facts(self, cik: str, names: Sequence[str]) -> list[FactRecord]:
        for input, key, error in self.bad:
            self.validation_failures.record(input, key, error)
        self.bad = ()  # once per pass, like a cached payload
        return super().facts(cik, names)


#: Parse failures that crashed past backfills (#599, #609 C3 and F3).
_CRASHES = (
    ("companyfacts.zip member", "0001786835", KeyError("cik")),
    ("cover page", "0002124122-26-000017", ValueError("cover page names 0 entities")),
    ("FSN period", "2026q1", TypeError("conversion from NoneType to Decimal")),
)


def _validating(
    tmp_path: Path, bad: Sequence[tuple[str, str, Exception]], *, fails: bool = True
) -> FixtureFilingSource:
    def make(**kwargs: Any) -> _Validating:
        source = _Validating(**kwargs)
        source.validation_failures = ValidationFailures(tmp_path / "validation", lambda: NOW)
        source.bad, source.fails = tuple(bad), fails
        return source

    return _filings(cls=make)


def test_input_validation_fails_the_run_before_any_store_write(
    settings: Settings, tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """#578: three different bad inputs fail the run once, listing all three,
    with no data row written and the failure policy's check never reached."""
    _RecordsFailedCheck.recorded = 0
    run = _run(settings, filings=_validating(tmp_path, _CRASHES), source="edgar").runs[0]
    assert run.status == FAILED
    assert "InputValidationError: EDGAR input validation: 3 input(s)" in run.message
    assert "counted, not failed: empty bulk facts 62" in run.message
    (listed,) = (tmp_path / "validation").glob("failures-*.json")
    assert f"full list: {listed.resolve()}" in run.message
    assert len(json.loads(listed.read_text())["failures"]) == 3
    assert _RecordsFailedCheck.recorded == 0  # check_failures/record_failed_check not called
    assert set(_counts(read).values()) == {0}
    assert read("SELECT source, status FROM ingestion_runs") == [("edgar", FAILED)]


def test_input_validation_runs_on_a_dry_run_and_writes_the_list(
    settings: Settings, tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    _run(settings, source="edgar")  # a real run first, so the store exists
    before = (_counts(read), read("SELECT count(*) FROM ingestion_runs"))
    filings = _validating(tmp_path, _CRASHES[:1])
    run = _run(settings, filings=filings, source="edgar", dry_run=True).runs[0]
    assert run.status == FAILED and "1 input(s) failed to parse" in run.message
    assert len(list((tmp_path / "validation").glob("failures-*.json"))) == 1
    assert (_counts(read), read("SELECT count(*) FROM ingestion_runs")) == before


def test_a_pass_that_stops_after_a_recorded_failure_still_lists_it(
    settings: Settings, tmp_path: Path
) -> None:
    """#578: an input treated as absent can make a later step of the pass
    raise; the gate still fails the run with the full list, naming that
    error, so the error never hides the list."""

    class Stops(_Validating):
        def facts(self, cik: str, names: Sequence[str]) -> list[FactRecord]:
            super().facts(cik, names)
            raise RuntimeError("no cached FSN period at or after edgar.fsn_first_year")

    def make(**kwargs: Any) -> Stops:
        source = Stops(**kwargs)
        source.validation_failures = ValidationFailures(tmp_path / "validation", lambda: NOW)
        source.bad = _CRASHES[2:]
        return source

    run = _run(settings, filings=_filings(cls=make), source="edgar").runs[0]
    assert run.status == FAILED
    assert "InputValidationError: EDGAR input validation: 1 input(s)" in run.message
    assert "the pass then stopped: RuntimeError: no cached FSN period" in run.message
    assert "FSN period 2026q1" in run.message


def test_an_unfrozen_source_handed_to_the_write_meets_the_gate(
    settings: Settings, tmp_path: Path
) -> None:
    """#578 (safety-reviewer on #864): `_ingest_filings` given a source no
    `_prefetch` froze runs the fetch pass itself, then the same gate, so a
    recorded input never becomes silently absent rows."""
    conn = duckdb.connect(":memory:")
    conn.execute("SET TimeZone='UTC'")
    init_schema(conn)
    with pytest.raises(InputValidationError, match="3 input"):
        _ingest_filings(conn, settings, _validating(tmp_path, _CRASHES), lambda: NOW, "run-1")
    assert conn.execute("SELECT count(*) FROM securities").fetchone() == (0,)
    conn.close()


def test_a_pass_that_stops_with_nothing_recorded_raises_its_own_error(
    settings: Settings, tmp_path: Path
) -> None:
    class Stops(_Validating):
        def facts(self, cik: str, names: Sequence[str]) -> list[FactRecord]:
            raise RuntimeError("unrelated")

    def make(**kwargs: Any) -> Stops:
        source = Stops(**kwargs)
        source.validation_failures = ValidationFailures(tmp_path / "validation", lambda: NOW)
        return source

    run = _run(settings, filings=_filings(cls=make), source="edgar").runs[0]
    assert run.status == FAILED
    assert "RuntimeError: unrelated" in run.message and "InputValidationError" not in run.message
    assert not (tmp_path / "validation").exists()


def test_a_clean_validation_passes_straight_through(settings: Settings, tmp_path: Path) -> None:
    run = _run(settings, filings=_validating(tmp_path, (), fails=False), source="edgar").runs[0]
    assert run.status == OK  # 62 empty bulk facts are counted, never failed
    assert not (tmp_path / "validation").exists()


def test_input_validation_fails_before_a_write_time_collision(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#687 failed at the write (a listings PRIMARY KEY collision); with
    parse failures recorded, the gate fails the run before that write runs."""

    def collide(*args: Any) -> tuple[int, str]:
        raise duckdb.ConstraintException('duplicate key "0000864270:0-750pct-medium-term-notes"')

    monkeypatch.setattr("tradepartner.ingest._ingest_filings", collide)
    run = _run(settings, filings=_validating(tmp_path, _CRASHES), source="edgar").runs[0]
    assert run.status == FAILED
    assert "InputValidationError" in run.message and "ConstraintException" not in run.message


def test_a_fixture_source_leaves_the_edgar_message_unchanged(settings: Settings) -> None:
    message = _run(settings, source="edgar").runs[0].message
    assert "unstamped" not in message and "skipped" not in message


def test_prices_before_any_master_fails_rather_than_fetching_nothing(settings: Settings) -> None:
    result = _run(settings, source="alpaca")
    assert result.runs[-1].status == FAILED
    assert "SPY" in result.runs[-1].message


def test_dry_run_counts_rows_and_writes_nothing(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    _run(settings)
    before = (_counts(read), read("SELECT count(*) FROM ingestion_runs"))
    result = _run(settings, _Prices(close=25.0), now=NOW + timedelta(days=1), dry_run=True)
    assert result.ok
    assert result.runs[-1].rows_added == 4
    assert all(r.message.startswith("dry run") for r in result.runs)
    assert (_counts(read), read("SELECT count(*) FROM ingestion_runs")) == before


# --- the single-writer lock (spec reqs 1, 9) --------------------------------


def _hold(path: str, *, read_only: bool, seconds: float) -> subprocess.Popen[str]:
    code = textwrap.dedent(f"""
        import duckdb, time
        conn = duckdb.connect(database={path!r}, read_only={read_only})
        print("HELD", flush=True)
        time.sleep({seconds})
        conn.close()
        """)
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "HELD"
    return proc


def test_a_short_lived_reader_is_waited_for(settings: Settings) -> None:
    _run(settings)
    patient = settings.model_copy(
        update={"store": settings.store.model_copy(update={"lock_retry_seconds": 10})}
    )
    proc = _hold(settings.store.path, read_only=True, seconds=0.5)
    try:
        assert _run(patient, now=NOW + timedelta(days=1)).ok
    finally:
        proc.wait(timeout=10)


def _open_from_another_process(path: str, *, read_only: bool) -> int:
    code = f"import duckdb; duckdb.connect(database={path!r}, read_only={read_only}).close()"
    return subprocess.run([sys.executable, "-c", code], check=False).returncode


@dataclass
class _Slow(_Prices):
    """`_Prices` that runs `during` while it fetches bars."""

    during: Callable[[], None] | None = None

    def bars(self, security_ids: Sequence[str], start: date, end: date) -> list[Bar]:
        if self.during is not None:
            self.during()
        return super().bars(security_ids, start, end)


def test_the_store_is_free_while_the_price_side_fetches(settings: Settings) -> None:
    # #173: the daily Alpaca chunk reads its names on a short read and fetches
    # with no connection open; only the write is a transaction.
    _run(settings, source="edgar")
    opened: list[int] = []

    def others() -> None:
        path = settings.store.path
        opened.append(_open_from_another_process(path, read_only=True))
        opened.append(_open_from_another_process(path, read_only=False))

    result = _run(settings, _Slow(during=others), source="alpaca")
    assert result.ok
    assert opened == [0, 0]


def test_a_writer_holding_the_store_during_the_name_read_is_locked(settings: Settings) -> None:
    _run(settings, source="edgar")
    proc = _hold(settings.store.path, read_only=False, seconds=30)
    try:
        result = _run(settings, source="alpaca")
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    assert [(r.source, r.status) for r in result.runs] == [("alpaca", LOCKED)]
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        assert conn.execute("SELECT count(*) FROM prices_daily").fetchone() == (0,)


def test_a_newer_revision_written_during_the_fetch_fails_the_chunk(settings: Settings) -> None:
    # Another writer commits a later revision of the reference bar while the
    # price side fetches: the write would be back-dated behind it, so it fails.
    _run(settings, source="edgar")
    later = NOW + timedelta(hours=1)

    def other_writer() -> None:
        with open_for_write(settings) as conn:
            insert_row(
                conn,
                "prices_daily",
                {
                    "security_id": SPY,
                    "session": SESSION,
                    "open": 99.0,
                    "high": 99.0,
                    "low": 99.0,
                    "close": 99.0,
                    "volume": 1,
                    "known_at": later,
                    "ingested_at": later,
                    "source": "alpaca",
                    "provenance": "bar",
                },
            )

    result = _run(settings, _Slow(during=other_writer), source="alpaca")
    assert [(r.source, r.status) for r in result.runs] == [("alpaca", FAILED)]
    assert "back-dated" in result.runs[0].message
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        assert conn.execute("SELECT close FROM prices_daily").fetchall() == [(99.0,)]


def test_a_store_without_a_schema_fails_the_price_side_plainly(settings: Settings) -> None:
    duckdb.connect(settings.store.path).close()  # a file with no tables
    result = _run(settings, source="alpaca")
    assert [(r.source, r.status) for r in result.runs] == [("alpaca", FAILED)]
    assert "schema is not ready" in result.runs[0].message


def test_a_writer_that_never_closes_fails_after_the_retry_window(settings: Settings) -> None:
    _run(settings)
    proc = _hold(settings.store.path, read_only=False, seconds=30)
    try:
        result = _run(settings, now=NOW + timedelta(days=1))
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    assert result.exit_code != 0
    # Each source acquires the store itself (#4058): the price chunk tries too.
    assert [(r.source, r.status) for r in result.runs] == [("edgar", LOCKED), ("alpaca", LOCKED)]


# --- facts: XBRL concept to store fact, class member to security ------------


def _fact_rows(
    settings: Settings, source: FixtureFilingSource
) -> tuple[tuple[dict[str, Any], ...], tuple[FactRecord, ...]]:
    master = build_master(source, settings, ingested_at=NOW)
    classes = build_classifications(source, master, settings, ingested_at=NOW)
    records = [f for cik in (ACME, DUAL) for f in source.facts(cik, list(FACT_NAMES))]
    return fact_rows(records, master, classes, ingested_at=NOW)


def test_fact_rows_map_the_concept_and_each_class_member(settings: Settings) -> None:
    rows, unmatched = _fact_rows(settings, _filings())
    got = {(r["security_id"], r["class_member"], r["value"]) for r in rows}
    assert got == {
        (ACME, "", 5_000_000),
        (DUAL, "us-gaap:CommonClassAMember", 9_000_000),
        (DUAL_B, "us-gaap:CommonClassBMember", 1_000_000),
    }
    assert {r["fact_name"] for r in rows} == {"shares_outstanding"}
    assert all(r["provenance"] == "filing" and r["source"] == "edgar" for r in rows)
    assert unmatched == ()


def test_an_undimensioned_fact_of_a_multi_class_company_is_unmatched(settings: Settings) -> None:
    total = _fact(DUAL, "", 10_000_000, f"{DUAL}-19-1", _at(2019, 3, 4))
    rows, unmatched = _fact_rows(settings, _filings(extra_facts=[total]))
    assert DUAL not in {r["security_id"] for r in rows if r["class_member"] == ""}
    assert unmatched == (total,)


def test_a_listed_preferred_never_takes_the_common_shares(settings: Settings) -> None:
    # quant-auditor on #164: a bank-style CIK, common plus a listed preferred.
    pref = CoverListing("6.00% Series A Preferred Stock", "ACMEP", "NYSE")
    rows, unmatched = _fact_rows(settings, _filings(acme_extra=(pref,)))
    assert [(r["security_id"], r["value"]) for r in rows if r["class_member"] == ""] == [
        (ACME, 5_000_000)
    ]
    assert unmatched == ()


def test_a_fact_for_an_unlisted_class_is_unmatched(settings: Settings) -> None:
    # quant-auditor on #164: only Class B is listed (Nike-style); Class A's
    # shares must not land on it.
    only_b = (CoverListing("Class B Common Stock", "DUB", "NASDAQ"),)
    rows, unmatched = _fact_rows(settings, _filings(dual_listings=only_b))
    dual = [(r["security_id"], r["class_member"]) for r in rows if r["security_id"] != ACME]
    assert dual == [(DUAL, "us-gaap:CommonClassBMember")]
    assert [u.class_member for u in unmatched] == ["us-gaap:CommonClassAMember"]


def test_a_class_member_needs_a_matching_title_even_for_one_class(settings: Settings) -> None:
    member = _fact(ACME, "us-gaap:CommonClassAMember", 7, f"{ACME}-19-2", _at(2019, 3, 1))
    _, unmatched = _fact_rows(settings, _filings(extra_facts=[member]))
    assert member in unmatched
    matched = _fact_rows(
        settings, _filings(acme_title="Class A Common Stock", extra_facts=[member])
    )
    assert (ACME, 7) in {(r["security_id"], r["value"]) for r in matched[0]}


def test_a_series_letter_in_the_title_names_the_class(settings: Settings) -> None:
    # #1166: Liberty Broadband (LBRDA/LBRDK) and Liberty TripAdvisor title
    # their classes "Series A/C common stock" and tag CommonClassA/CMember.
    series = (
        CoverListing("Series A common stock", "DUA", "NASDAQ"),
        CoverListing("Series C common stock", "DUC", "NASDAQ"),
    )
    class_c = _fact(DUAL, "us-gaap:CommonClassCMember", 3_000_000, f"{DUAL}-19-1", _at(2019, 3, 4))
    rows, unmatched = _fact_rows(settings, _filings(dual_listings=series, extra_facts=[class_c]))
    dual = {(r["security_id"], r["value"]) for r in rows if r["security_id"] != ACME}
    assert dual == {(DUAL, 9_000_000), (f"{DUAL}:series-c-common-stock", 3_000_000)}
    assert [u.class_member for u in unmatched] == ["us-gaap:CommonClassBMember"]  # unlisted


def test_a_series_in_a_rights_clause_names_no_class(settings: Settings) -> None:
    # code-review on #1168: a plain common title mentioning a preferred
    # series' purchase rights must not let an unlisted Class A take its place.
    title = "Common Stock, and Series A Junior Participating Preferred Stock Purchase Rights"
    member = _fact(ACME, "us-gaap:CommonClassAMember", 7, f"{ACME}-19-2", _at(2019, 3, 1))
    _, unmatched = _fact_rows(settings, _filings(acme_title=title, extra_facts=[member]))
    assert member in unmatched


#: A later cover page retitles ACME's one listed class "Class A" (#1166: SAM,
#: PBF, OPY, GOCO, WEBR): same pair, so no new listing row.
_RETITLED_AT = _at(2019, 5, 1)
_RETITLE = CoverPage(
    ACME, f"{ACME}-19-000005", _RETITLED_AT, (CoverListing("Class A Common Stock", "ACME", "NYSE"),)
)


def test_a_class_letter_from_a_later_cover_title_names_the_class(settings: Settings) -> None:
    after = _RETITLED_AT + timedelta(days=1)
    member = _fact(ACME, "us-gaap:CommonClassAMember", 7, f"{ACME}-19-000006", after)
    other = _fact(ACME, "us-gaap:CommonClassBMember", 2, f"{ACME}-19-000006", after)
    rows, unmatched = _fact_rows(settings, _filings(extra_covers=[_RETITLE], extra_facts=[member]))
    assert (ACME, "us-gaap:CommonClassAMember", 7) in {
        (r["security_id"], r["class_member"], r["value"]) for r in rows
    }
    assert member not in unmatched
    _, unmatched = _fact_rows(settings, _filings(extra_covers=[_RETITLE], extra_facts=[other]))
    assert other in unmatched  # Class B is not the listed class


def test_a_later_cover_title_never_names_an_earlier_facts_class(settings: Settings) -> None:
    # No look-ahead (#1166): a fact accepted before the cover page that first
    # titles the class "Class A" is matched as if that page did not exist.
    before = _RETITLED_AT - timedelta(days=1)
    early = _fact(ACME, "us-gaap:CommonClassAMember", 7, f"{ACME}-19-000004", before)
    with_later = _fact_rows(settings, _filings(extra_covers=[_RETITLE], extra_facts=[early]))
    without = _fact_rows(settings, _filings(extra_facts=[early]))
    assert early in with_later[1] and early in without[1]
    assert with_later == without


def test_a_later_listing_title_never_names_an_earlier_facts_class(settings: Settings) -> None:
    source = _filings()
    master = build_master(source, settings, ingested_at=NOW)
    classes = build_classifications(source, master, settings, ingested_at=NOW)
    later = _at(2019, 5, 1)
    listing = next(row for row in master.listings if row["security_id"] == ACME)
    retitled = listing | {"class_title": "Class A Common Stock", "known_at": later}
    with_later = replace(master, listings=(*master.listings, retitled))
    early = _fact(ACME, "us-gaap:CommonClassAMember", 7, f"{ACME}-19-2", later - timedelta(days=1))
    after = _fact(ACME, "us-gaap:CommonClassAMember", 8, f"{ACME}-19-3", later + timedelta(days=1))

    early_rows, early_unmatched = fact_rows([early], with_later, classes, ingested_at=NOW)
    baseline = fact_rows([early], master, classes, ingested_at=NOW)
    after_rows, after_unmatched = fact_rows([after], with_later, classes, ingested_at=NOW)

    assert (early_rows, early_unmatched) == baseline == ((), (early,))
    assert [(row["security_id"], row["value"]) for row in after_rows] == [(ACME, 8)]
    assert after_unmatched == ()


def test_a_retracted_listing_title_never_names_a_facts_class(settings: Settings) -> None:
    source = _filings()
    master = build_master(source, settings, ingested_at=NOW)
    classes = build_classifications(source, master, settings, ingested_at=NOW)
    listing = next(row for row in master.listings if row["security_id"] == ACME)
    retracted = listing | {"class_title": "Class A Common Stock", "retracted": True}
    master = replace(master, listings=(*master.listings, retracted))
    fact = _fact(ACME, "us-gaap:CommonClassAMember", 7, f"{ACME}-19-2", _at(2019, 5, 1))

    assert fact_rows([fact], master, classes, ingested_at=NOW) == ((), (fact,))


def test_an_owner_override_sends_the_named_member_to_the_sole_common_class(
    settings: Settings,
) -> None:
    # #1169: DKS/TR/VMEO title their one listed class "Common Stock" but tag
    # its shares CommonClassA (Class B unlisted). Only an owner-reviewed
    # per-CIK override matches them; Class B stays unmatched.
    class_a = _fact(ACME, "CommonClassA", 7, f"{ACME}-19-2", _at(2019, 3, 1))
    class_b = _fact(ACME, "CommonClassB", 2, f"{ACME}-19-2", _at(2019, 3, 1))
    source = _filings(extra_facts=[class_a, class_b])
    master = build_master(source, settings, ingested_at=NOW)
    classes = build_classifications(source, master, settings, ingested_at=NOW)
    records = list(source.facts(ACME, list(FACT_NAMES)))
    _, unmatched = fact_rows(records, master, classes, ingested_at=NOW)
    assert class_a in unmatched and class_b in unmatched
    rows, unmatched = fact_rows(
        records,
        master,
        classes,
        ingested_at=NOW,
        class_member_overrides={ACME: "CommonClassA"},
    )
    assert (ACME, "CommonClassA", 7) in {
        (r["security_id"], r["class_member"], r["value"]) for r in rows
    }
    assert unmatched == (class_b,)


def test_an_override_never_picks_between_several_common_classes(settings: Settings) -> None:
    # The override acts like an undimensioned fact: a CIK with two common
    # classes and no title naming the letter leaves the fact unmatched.
    both = (
        CoverListing("Common Stock", "DUA", "NASDAQ"),
        CoverListing("Common Stock, Series 2", "DUB", "NASDAQ"),
    )
    member = _fact(DUAL, "CommonClassC", 3, f"{DUAL}-19-2", _at(2019, 3, 5))
    source = _filings(dual_listings=both, extra_facts=[member])
    master = build_master(source, settings, ingested_at=NOW)
    classes = build_classifications(source, master, settings, ingested_at=NOW)
    _, unmatched = fact_rows(
        [member], master, classes, ingested_at=NOW, class_member_overrides={DUAL: "CommonClassC"}
    )
    assert unmatched == (member,)


def test_the_edgar_run_applies_the_configured_overrides(settings: Settings) -> None:
    # The ingest path passes `edgar.class_member_overrides` to fact_rows.
    class_a = _fact(ACME, "CommonClassA", 7, f"{ACME}-19-2", _at(2019, 3, 1))
    configured = settings.model_copy(
        update={
            "edgar": settings.edgar.model_copy(
                update={"class_member_overrides": {ACME: "CommonClassA"}}
            )
        }
    )
    *_, facts, unmatched = _build_filings(_filings(extra_facts=[class_a]), configured, NOW)
    assert (ACME, 7) in {(r["security_id"], r["value"]) for r in facts}
    assert class_a not in unmatched


# --- the per-class shares link at ingest (#1682 T190d, `edgar.class_member_link`)

LINK = "0000000003"  # one fixture CIK per case, built alone


def _share(member: str, value: float, accession: str, at: datetime) -> FactRecord:
    return FactRecord(
        LINK, "EntityCommonStockSharesOutstanding", at.date(), member, value, accession, at
    )


def _page(n: int, at: datetime, *listings: tuple[str, str]) -> CoverPage:
    """Cover page `n` of LINK, accepted at `at`, listing (title, ticker) on NYSE."""
    items = tuple(CoverListing(title, ticker, "NYSE") for title, ticker in listings)
    return CoverPage(LINK, f"{LINK}-18-{n:06d}", at, items)


def _link_source(pages: Sequence[CoverPage], facts: Sequence[FactRecord]) -> FixtureFilingSource:
    first = FilingIndexEntry(LINK, "Link Corp", "10-K", f"{LINK}-17-000001", _at(2017, 3, 1))
    return FixtureFilingSource(
        index=[first],
        cover_pages=pages,
        headers=[FilingHeader(LINK, p.accession, "10-K", 2080, p.accepted_at) for p in pages],
        facts=facts,
    )


def _linked(
    settings: Settings, source: FixtureFilingSource, *, on: bool = True, **edgar: Any
) -> tuple[set[tuple[str, str, float]], tuple[FactRecord, ...]]:
    """(security id, member, value) of each fact row, and the unmatched,
    through `_build_filings` with `edgar.class_member_link` set to `on`."""
    configured = settings.model_copy(
        update={
            "edgar": settings.edgar.model_copy(
                update={"class_member_link": on, "class_member_overrides": {}, **edgar}
            )
        }
    )
    *_, facts, unmatched = _build_filings(source, configured, NOW)
    return {(r["security_id"], r["class_member"], r["value"]) for r in facts}, unmatched


#: BF-shaped (Brown-Forman): voting Class A, nonvoting Class B, its shares
#: tagged `NonvotingCommonStock` (no letter).
_BF_PAGE = _page(
    1,
    _at(2019, 3, 1),
    ("Class A Common Stock (voting), $0.15 par value", "BFA"),
    ("Class B Common Stock (nonvoting), $0.15 par value", "BFB"),
)


def test_rule_1_a_member_naming_no_letter_lands_on_the_class_it_links(
    settings: Settings,
) -> None:
    acc = _BF_PAGE.accession
    nonvoting = _share("NonvotingCommonStock", 300.0, acc, _at(2019, 3, 1))
    class_a = _share("CommonClassA", 169.0, acc, _at(2019, 3, 1))
    source = _link_source([_BF_PAGE], [nonvoting, class_a])
    off, off_unmatched = _linked(settings, source, on=False)
    assert off == {(LINK, "CommonClassA", 169.0)}
    assert off_unmatched == (nonvoting,)
    rows, unmatched = _linked(settings, source)
    sids = {sid for sid, _, _ in rows}
    assert len(sids - {LINK}) == 1
    (b_id,) = sids - {LINK}
    assert b_id.startswith(f"{LINK}:class-b-common-stock")
    assert rows == {(LINK, "CommonClassA", 169.0), (b_id, "NonvotingCommonStock", 300.0)}
    assert unmatched == ()


def test_rule_1_a_member_linking_two_classes_or_none_stays_unmatched(
    settings: Settings,
) -> None:
    # MKC-shaped: "Common Stock" (voting) and "Common Stock Non-Voting". The
    # nonvoting member links one class; a plain `CommonStock` links both
    # titles, and a total links none: both stay unmatched.
    page = _page(1, _at(2019, 3, 1), ("Common Stock", "MKCV"), ("Common Stock Non-Voting", "MKC"))
    acc = page.accession
    nonvoting = _share("NonvotingCommonStock", 240.0, acc, _at(2019, 3, 1))
    plain = _share("CommonStock", 9.0, acc, _at(2019, 3, 1))
    total = _share("", 249.0, acc, _at(2019, 3, 1))
    rows, unmatched = _linked(settings, _link_source([page], [nonvoting, plain, total]))
    assert rows == {(f"{LINK}:common-stock-non-voting", "NonvotingCommonStock", 240.0)}
    assert set(unmatched) == {plain, total}


#: IBKR-shaped: one listed common titled with no letter; the cover tags the
#: listed Class A and the unlisted Class B (100 shares held by the parent).
_IBKR_PAGE = _page(1, _at(2019, 3, 1), ("Common Stock, par value $.01 per share", "IBKR"))


def test_rule_2_the_largest_lettered_member_lands_on_the_sole_listed_common(
    settings: Settings,
) -> None:
    acc = _IBKR_PAGE.accession
    class_a = _share("CommonClassA", 445_246_976.0, acc, _at(2019, 3, 1))
    class_b = _share("CommonClassB", 100.0, acc, _at(2019, 3, 1))
    source = _link_source([_IBKR_PAGE], [class_a, class_b])
    off, off_unmatched = _linked(settings, source, on=False)
    assert off == set() and set(off_unmatched) == {class_a, class_b}
    rows, unmatched = _linked(settings, source)
    assert rows == {(LINK, "CommonClassA", 445_246_976.0)}
    assert unmatched == (class_b,)


def test_rule_2_needs_the_largest_member_and_no_lettered_title(settings: Settings) -> None:
    acc = _IBKR_PAGE.accession
    tie_a = _share("CommonClassA", 5.0, acc, _at(2019, 3, 1))
    tie_b = _share("CommonClassB", 5.0, acc, _at(2019, 3, 1))
    rows, unmatched = _linked(settings, _link_source([_IBKR_PAGE], [tie_a, tie_b]))
    assert rows == set() and set(unmatched) == {tie_a, tie_b}  # a tie links neither
    # A lettered title anywhere on the CIK: the letter rule decides, rule 2 never.
    lettered = _page(1, _at(2019, 3, 1), ("Class B Common Stock", "LNKB"))
    class_a = _share("CommonClassA", 9.0, lettered.accession, _at(2019, 3, 1))
    rows, unmatched = _linked(settings, _link_source([lettered], [class_a]))
    assert rows == set() and unmatched == (class_a,)
    # Not a common member: an exchangeable class never takes the common's place.
    other = _share("ClassAExchangeableShares", 9.0, acc, _at(2019, 3, 1))
    rows, unmatched = _linked(settings, _link_source([_IBKR_PAGE], [other]))
    assert rows == set() and unmatched == (other,)


def test_rule_2_needs_the_nominal_class_on_the_same_date(settings: Settings) -> None:
    # code-review on #1727: a lone lettered member is no evidence the other
    # class is nominal, and members on another date of the filing do not count.
    acc = _IBKR_PAGE.accession
    lone_b = _share("CommonClassB", 24_000_000.0, acc, _at(2019, 3, 1))
    rows, unmatched = _linked(settings, _link_source([_IBKR_PAGE], [lone_b]))
    assert rows == set() and unmatched == (lone_b,)
    class_a = _share("CommonClassA", 450.0, acc, _at(2019, 3, 1))
    prior_b = replace(
        _share("CommonClassB", 0.1, acc, _at(2019, 3, 1)), as_of_date=date(2018, 12, 31)
    )
    rows, unmatched = _linked(settings, _link_source([_IBKR_PAGE], [class_a, prior_b]))
    assert rows == set() and set(unmatched) == {class_a, prior_b}


def test_rule_2_never_fires_beside_an_undimensioned_total(settings: Settings) -> None:
    # BioAtla-shaped (quant-auditor on #1727): the filing's undimensioned
    # total and one lettered member, the unlisted Class B. The total lands on
    # the sole common; Class B must not land beside it.
    acc = _IBKR_PAGE.accession
    total = _share("", 32_000_000.0, acc, _at(2019, 3, 1))
    class_b = _share("CommonClassB", 1_490_000.0, acc, _at(2019, 3, 1))
    rows, unmatched = _linked(settings, _link_source([_IBKR_PAGE], [total, class_b]))
    assert rows == {(LINK, "", 32_000_000.0)}
    assert unmatched == (class_b,)


def test_rule_2_leaves_a_class_that_is_not_nominal_to_the_owner_override(
    settings: Settings,
) -> None:
    # DKS/TR/VMEO (#1169): one listed "Common Stock", shares tagged
    # `CommonClassA` and an unlisted `CommonClassB` of 24M: not nominal, so
    # rule 2 places neither and `edgar.class_member_overrides` stays.
    page = _page(1, _at(2019, 3, 1), ("Common Stock, $0.01 par value", "DKS"))
    class_a = _share("CommonClassA", 64_000_000.0, page.accession, _at(2019, 3, 1))
    class_b = _share("CommonClassB", 24_000_000.0, page.accession, _at(2019, 3, 1))
    source = _link_source([page], [class_a, class_b])
    rows, unmatched = _linked(settings, source)
    assert rows == set() and set(unmatched) == {class_a, class_b}
    rows, unmatched = _linked(settings, source, class_member_overrides={LINK: "CommonClassA"})
    assert rows == {(LINK, "CommonClassA", 64_000_000.0)}
    assert unmatched == (class_b,)


def test_rule_2_never_puts_an_unlisted_class_on_the_listed_common(settings: Settings) -> None:
    # Census on #1723. Ford-shaped: the listed class tagged `CommonStock`
    # (placed by the plain rule), the unlisted Class B lettered; Weber-shaped:
    # the unlisted Class B the larger. Neither Class B lands on the listing.
    page = _page(1, _at(2019, 3, 1), ("Common Stock, par value $.01 per share", "LNK"))
    acc = page.accession
    common = _share("CommonStock", 3_916_743_591.0, acc, _at(2019, 3, 1))
    ford_b = _share("CommonClassB", 70_852_076.0, acc, _at(2019, 3, 1))
    rows, unmatched = _linked(settings, _link_source([page], [common, ford_b]))
    assert (LINK, "CommonClassB", 70_852_076.0) not in rows
    assert ford_b in unmatched
    weber_a = _share("CommonClassA", 53_738_392.0, acc, _at(2019, 3, 1))
    weber_b = _share("CommonClassB", 234_476_377.0, acc, _at(2019, 3, 1))
    rows, unmatched = _linked(settings, _link_source([page], [weber_a, weber_b]))
    assert rows == set() and set(unmatched) == {weber_a, weber_b}
    # The share is configurable: at 0.5, Weber's A (23% of B) is nominal.
    rows, _ = _linked(
        settings,
        _link_source([page], [weber_a, weber_b]),
        lettered_member_max_minor_share=0.5,
    )
    assert rows == {(LINK, "CommonClassB", 234_476_377.0)}


#: WBD-shaped: three series shown together, then the merged company's
#: pages show Series A only (the old B and C never get a Form 25 here).
_SERIES = (
    ("Series A Common Stock", "LNKA"),
    ("Series B Common Stock", "LNKB"),
    ("Series C Common Stock", "LNKK"),
)
_WBD_PAGES = [
    _page(1, _at(2018, 3, 1), *_SERIES),
    _page(2, _at(2018, 5, 1), _SERIES[0]),
    _page(3, _at(2018, 8, 1), _SERIES[0]),
    _page(4, _at(2018, 11, 1), _SERIES[0]),
    _page(5, _at(2019, 3, 1), _SERIES[0]),
]


def test_rule_3_a_class_missing_from_four_pages_stops_being_a_candidate(
    settings: Settings,
) -> None:
    third = _share("", 2_400.0, _WBD_PAGES[3].accession, _WBD_PAGES[3].accepted_at)
    fourth = _share("", 2_430.0, _WBD_PAGES[4].accession, _WBD_PAGES[4].accepted_at)
    source = _link_source(_WBD_PAGES, [third, fourth])
    off, off_unmatched = _linked(settings, source, on=False)
    assert off == set() and set(off_unmatched) == {third, fourth}
    rows, unmatched = _linked(settings, source)
    # Three missed pages: the old series still count, so the total is no one
    # class's; the fourth missed page ends them and the total is the primary's.
    assert rows == {(LINK, "", 2_430.0)}
    assert unmatched == (third,)
    rows, unmatched = _linked(settings, source, dead_class_filings=3)
    assert rows == {(LINK, "", 2_400.0), (LINK, "", 2_430.0)}


def test_rule_3_never_takes_a_fact_from_the_class_it_already_lands_on(
    settings: Settings,
) -> None:
    # Lithia-shaped: Class B delisted (no longer on the pages) but still
    # outstanding; its `CommonClassB` facts keep landing on it.
    lettered = (("Class A Common Stock", "LNKA"), ("Class B Common Stock", "LNKB"))
    pages = [
        _page(1, _at(2018, 3, 1), *lettered),
        *(_page(2 + i, _at(2018, 5 + i, 1), lettered[0]) for i in range(4)),
    ]
    class_b = _share("CommonClassB", 400_000.0, pages[-1].accession, pages[-1].accepted_at)
    total = _share("", 25_400_000.0, pages[-1].accession, pages[-1].accepted_at)
    rows, unmatched = _linked(settings, _link_source(pages, [class_b, total]))
    assert rows == {
        (f"{LINK}:class-b-common-stock", "CommonClassB", 400_000.0),
        (LINK, "", 25_400_000.0),  # the total: B is dead for it (rule 3)
    }
    assert unmatched == ()


def test_rule_3_places_a_total_only(settings: Settings) -> None:
    # Constellation-shaped: once the old series is dead, a dimensioned member
    # naming no letter (`ConvertibleCommonStock`, Class 1) still lands nowhere.
    member = _share("ConvertibleCommonStock", 23_241.0, _WBD_PAGES[4].accession, _at(2019, 3, 1))
    rows, unmatched = _linked(settings, _link_source(_WBD_PAGES, [member]))
    assert rows == set() and unmatched == (member,)


def test_rule_3_a_page_listing_nothing_is_no_missed_page(settings: Settings) -> None:
    blanks = [_page(10 + i, _at(2018, 3, 2 + i)) for i in range(4)]
    pages = [_WBD_PAGES[0], *blanks, _WBD_PAGES[1]]
    total = _share("", 1.0, _WBD_PAGES[1].accession, _WBD_PAGES[1].accepted_at)
    rows, unmatched = _linked(settings, _link_source(pages, [total]))
    assert rows == set() and unmatched == (total,)


def test_rule_3_never_kills_the_class_the_pages_still_show(settings: Settings) -> None:
    # A one-class CIK whose later pages list only a note: its common is not
    # shown, but no other common is either, so it stays the candidate.
    pages = [
        _page(1, _at(2018, 3, 1), ("Common Stock", "LNK")),
        *(_page(2 + i, _at(2018, 5 + i, 1), ("4.5% Notes due 2030", "LNK30")) for i in range(4)),
    ]
    total = _share("", 7.0, pages[-1].accession, pages[-1].accepted_at)
    rows, unmatched = _linked(settings, _link_source(pages, [total]))
    assert rows == {(LINK, "", 7.0)} and unmatched == ()


def test_a_total_on_a_live_two_class_cik_stays_unmatched(settings: Settings) -> None:
    total = _share("", 10.0, _BF_PAGE.accession, _at(2019, 3, 1))
    rows, unmatched = _linked(settings, _link_source([_BF_PAGE], [total]))
    assert rows == set() and unmatched == (total,)


def test_the_switch_off_changes_no_row(settings: Settings) -> None:
    # Off, each fixture's rows are pinned: the pre-T190d result (checked on
    # the merge base), not this code compared with itself. The default is on
    # since T198, so the switch is turned off here.
    assert settings.edgar.class_member_link is True
    settings = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"class_member_link": False})}
    )
    acc = _BF_PAGE.accession
    bf = [_share("NonvotingCommonStock", 3.0, acc, NOW), _share("CommonClassA", 2.0, acc, NOW)]
    ibkr = [
        _share("CommonClassA", 3.0, _IBKR_PAGE.accession, NOW),
        _share("CommonClassB", 0.001, _IBKR_PAGE.accession, NOW),
    ]
    wbd = [_share("", 3.0, _WBD_PAGES[4].accession, NOW)]
    cases = [
        (_link_source([_BF_PAGE], bf), {(LINK, "CommonClassA", 2.0)}, [bf[0]]),
        (_link_source([_IBKR_PAGE], ibkr), set(), ibkr),
        (_link_source(_WBD_PAGES, wbd), set(), wbd),
    ]
    for source, rows, unmatched in cases:
        *_, facts, left = _build_filings(source, settings, NOW)
        assert {(r["security_id"], r["class_member"], r["value"]) for r in facts} == rows
        assert sorted(left, key=repr) == sorted(unmatched, key=repr)
    *_, facts, left = _build_filings(_filings(), settings, NOW)
    assert {(r["security_id"], r["class_member"], r["value"]) for r in facts} == {
        (ACME, "", 5_000_000),
        (DUAL, "us-gaap:CommonClassAMember", 9_000_000),
        (DUAL_B, "us-gaap:CommonClassBMember", 1_000_000),
    }
    assert left == ()


def test_dead_class_filings_below_one_is_refused(settings: Settings) -> None:
    source = _filings()
    master = build_master(source, settings, ingested_at=NOW)
    classes = build_classifications(source, master, settings, ingested_at=NOW)
    with pytest.raises(ValueError, match="dead_class_filings"):
        fact_rows([], master, classes, ingested_at=NOW, dead_class_filings=0)


def test_prefetch_releases_the_source_index_after_the_fetch_pass(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2822: a full repair's store handle never outlives the fetch pass, so the
    master-retract dry run and the price read can open the store."""
    source = _filings()
    released: list[bool] = []
    monkeypatch.setattr(source, "release_index", lambda: released.append(True), raising=False)
    recorded = _Recorded(source)
    _prefetch(recorded, settings, dry_run=True)
    assert released == [True] and recorded.frozen


def test_repair_index_handle_ends_with_the_edgar_chunk_so_prices_run(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2822 end to end: `ingest --source all --rebuild-classifications` with
    the real EdgarFilingSource on a seeded index. The edgar chunk reads the
    table (fetch pass and write step), then releases its read-write handle,
    so the alpaca chunk's read-only price read runs in the same process."""
    assert _run(settings).exit_code == 0  # a stored universe for the prices
    with duckdb.connect(settings.store.path) as conn:
        conn.execute(
            "INSERT INTO ingestion_runs (run_id, source, started_at, status, mode) "
            "VALUES ('seed', 'edgar_index', ?, 'ok', 'rebuild')",
            [NOW + timedelta(minutes=1)],
        )
    real = settings.model_copy(
        update={
            "sec_edgar_user_agent": "TradePartner test-agent test@example.com",
            "edgar": settings.edgar.model_copy(update={"cache_dir": str(tmp_path / "edgar")}),
        }
    )
    later = NOW + timedelta(minutes=2)
    source = EdgarFilingSource(real, clock=lambda: later, prefer_stored_index=True)
    monkeypatch.setattr(source, "_rows", lambda *_args: pytest.fail("quarter walk"))
    monkeypatch.setattr(source, "companies_snapshot", lambda: [])
    prices = _Prices()
    result = ingest_session(
        real,
        prices=prices,
        filings=source,
        clock=lambda: later,
        rebuild_classifications=True,
    )
    assert [(run.source, run.status) for run in result.runs] == [
        ("edgar", OK),
        ("alpaca", OK),
    ], [run.message for run in result.runs]
    assert any(call[0] == "bars" for call in prices.calls)
    assert source._owned_index_conn is None  # nothing outlives the chunk


def test_filename_evidence_is_fetched_before_freeze_only_when_enabled(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _filings()
    asked: list[str] = []

    def filename(cik: str) -> list[FilenameListing]:
        asked.append(cik)
        return []

    monkeypatch.setattr(source, "filename_listings", filename)
    off = _Recorded(source)
    _prefetch(off, settings, dry_run=True)
    assert asked == []
    on_settings = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"filename_listings": True})}
    )
    on = _Recorded(source)
    _prefetch(on, on_settings, dry_run=True)
    assert asked == sorted({ACME, DUAL})
    _build_filings(on, on_settings, NOW)
    assert asked == sorted({ACME, DUAL})  # write phase uses recorded answers
    from tradepartner.backtest import frozen, hypothesis

    h1 = Path(__file__).resolve().parents[1] / "docs/hypotheses/h1-momentum-12-1.md"
    parsed = hypothesis.parse_file(h1)
    # H1's stored record: the old universe, before #1540's live default and before
    # #3076's key (which it reads at its table default `[]`).
    pinned = Settings(
        _env_file=None,
        universe={
            "exclude_sic_ranges": [[4900, 4999]],
            "exclude_issuer_classes": [],
            "exchanges": ["NYSE", "NASDAQ", "NYSE_AMERICAN"],
        },
    )
    params = hypothesis.frozen_params(parsed, pinned)
    assert frozen.fingerprint("momentum", params, parsed.in_sample_start) == (
        "534917a58a4f8c5dfe17330b3e2d06faf38111de553fd467886a06c147f609a4"
    )


def test_filename_run_records_verdict_counts_and_rows(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    base = _filings()
    source = FixtureFilingSource(
        index=base._index,
        snapshot=base._snapshot,
        facts=base._facts,
        headers=base._headers,
        cover_pages=base._cover_pages,
        delistings=base._delistings,
        filename_listings=[
            FilenameListing(
                ACME,
                f"{ACME}-18-000001",
                "10-K",
                _at(2018, 3, 1),
                date(2018, 3, 1),
                "ACME",
                "NYSE",
                "Common Stock",
                "ACME",
            )
        ],
    )
    on = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"filename_listings": True})}
    )
    run = _edgar(on, source)
    assert "filename_confirmed: 1" in run.message
    assert "filename_no_instance: 1" in run.message  # DUAL's 10-K has no instance
    assert "filename_form25_unmatched: 0" in run.message
    assert read("SELECT ticker FROM listings WHERE provenance = 'filing_name'") == [("ACME",)]


def test_shares_after_new_equity_go_to_the_successor(settings: Settings) -> None:
    # #820: post-bankruptcy equity is a new security; the old common no
    # longer takes the company's share count once the successor is known.
    cik = "0000000099"
    ingested_at = datetime(2021, 6, 1, tzinfo=UTC)

    def shares(value: float, accession: str, at: datetime) -> FactRecord:
        return FactRecord(
            cik, "EntityCommonStockSharesOutstanding", at.date(), "", value, accession, at
        )

    before = shares(49_000_000, "a1", datetime(2020, 8, 6, 21, tzinfo=UTC))
    after = shares(83_000_000, "a2", datetime(2020, 11, 5, 22, tzinfo=UTC))
    source = FixtureFilingSource(
        index=[
            FilingIndexEntry(cik, "Crc Co", "10-K", "k1", datetime(2018, 3, 1, tzinfo=UTC)),
            FilingIndexEntry(cik, "Crc Co", "8-A12B", "r1", datetime(2020, 10, 27, tzinfo=UTC)),
        ],
        cover_pages=[
            CoverPage(cik, "c1", datetime(2019, 8, 1, 21, tzinfo=UTC), (_common("CRC"),)),
            CoverPage(cik, "a1", before.accepted_at, ()),
            CoverPage(cik, "a2", after.accepted_at, (_common("CRC"),)),
        ],
        delistings=[
            DelistingFiling(
                cik, "25-NSE", "Common Stock", "NYSE", "d1", datetime(2020, 7, 31, 18, tzinfo=UTC)
            )
        ],
        facts=[before, after],
    )
    master = build_master(source, settings, ingested_at=ingested_at)
    classes = build_classifications(source, master, settings, ingested_at=ingested_at)
    rows, unmatched = fact_rows([before, after], master, classes, ingested_at=ingested_at)
    assert [(r["security_id"], r["value"]) for r in rows] == [
        (cik, 49_000_000),
        (f"{cik}@2020-10-27", 83_000_000),
    ]
    assert unmatched == ()


#: A SPAC (#1165: VRT, HIMS, SOFI, IONQ): its common class is listed until the
#: merger's cover page lists the merged company's class under a new title and
#: ticker, a new security; no Form 25, so the old class stays classified common.
_SPAC = "0000000098"
_MERGED = f"{_SPAC}:common-stock"
_MERGER_AT = datetime(2020, 5, 7, 10, tzinfo=UTC)
_SPAC_INGESTED_AT = datetime(2021, 6, 1, tzinfo=UTC)


def _spac_source(
    facts: Sequence[FactRecord], *, merger: bool = True, both_after: bool = False
) -> FixtureFilingSource:
    spac = CoverListing("Class A ordinary shares", "SPAC", "NYSE")
    merged = CoverListing("Common Stock, $0.0001 par value", "NEWC", "NYSE")
    pages = [CoverPage(_SPAC, "s1", datetime(2019, 8, 6, 20, tzinfo=UTC), (spac,))]
    if merger:
        pages.append(CoverPage(_SPAC, "s2", _MERGER_AT, (merged,)))
        pages.append(CoverPage(_SPAC, "s3", datetime(2020, 8, 6, 20, tzinfo=UTC), (merged,)))
    if both_after:
        pages.append(CoverPage(_SPAC, "s4", datetime(2020, 11, 5, 21, tzinfo=UTC), (spac, merged)))
    return FixtureFilingSource(
        index=[FilingIndexEntry(_SPAC, "Spac Co", "10-K", "k1", datetime(2019, 3, 1, tzinfo=UTC))],
        cover_pages=pages,
        headers=[FilingHeader(_SPAC, p.accession, "10-Q", 3679, p.accepted_at) for p in pages],
        facts=list(facts),
    )


def _spac_shares(value: float, accession: str, at: datetime) -> FactRecord:
    return FactRecord(
        _SPAC, "EntityCommonStockSharesOutstanding", at.date(), "", value, accession, at
    )


def _spac_rows(
    settings: Settings, facts: Sequence[FactRecord], **kwargs: bool
) -> tuple[tuple[dict[str, Any], ...], tuple[FactRecord, ...]]:
    source = _spac_source(facts, **kwargs)
    at = _SPAC_INGESTED_AT
    master = build_master(source, settings, ingested_at=at)
    classes = build_classifications(source, master, settings, ingested_at=at)
    return fact_rows(facts, master, classes, ingested_at=at)


def test_shares_after_a_de_spac_go_to_the_merged_class(settings: Settings) -> None:
    # #1165: the old SPAC class is shown on no cover page since the merged
    # class first appeared, so it is no candidate for the merged company's count.
    before = _spac_shares(34_500_000, "q1", datetime(2019, 11, 6, 20, tzinfo=UTC))
    after = _spac_shares(326_000_000, "q2", datetime(2020, 8, 6, 20, 5, tzinfo=UTC))
    rows, unmatched = _spac_rows(settings, [before, after])
    assert [(r["security_id"], r["value"]) for r in rows] == [
        (_SPAC, 34_500_000),
        (_MERGED, 326_000_000),
    ]
    assert unmatched == ()


def test_a_class_shown_again_beside_the_new_one_is_a_candidate_again(
    settings: Settings,
) -> None:
    # Once a cover page shows both classes, a total is no one class's shares.
    later = _spac_shares(330_000_000, "q3", datetime(2020, 11, 6, 20, tzinfo=UTC))
    rows, unmatched = _spac_rows(settings, [later], both_after=True)
    assert rows == () and unmatched == (later,)


def test_a_later_page_showing_the_old_class_again_never_revives_it_earlier(
    settings: Settings,
) -> None:
    # No look-ahead (quant-auditor on #1178): a page showing the old class
    # again, accepted after the fact, does not make it a candidate for it.
    between = _spac_shares(326_000_000, "q2", datetime(2020, 8, 6, 20, 5, tzinfo=UTC))
    rows, unmatched = _spac_rows(settings, [between], both_after=True)
    assert [(r["security_id"], r["value"]) for r in rows] == [(_MERGED, 326_000_000)]
    assert unmatched == ()
    assert (rows, unmatched) == _spac_rows(settings, [between])


def test_classes_shown_together_stay_candidates_when_a_later_page_drops_one(
    settings: Settings,
) -> None:
    # A page leaving out a class it showed beside the other is no de-SPAC.
    dual_a_only = CoverPage(
        DUAL,
        f"{DUAL}-19-000009",
        _at(2019, 6, 1),
        (CoverListing("Class A Common Stock", "DUA", "NASDAQ"),),
    )
    total = _fact(DUAL, "", 10_000_000, f"{DUAL}-19-000010", _at(2019, 6, 2))
    _, unmatched = _fact_rows(settings, _filings(extra_covers=[dual_a_only], extra_facts=[total]))
    assert total in unmatched


def test_a_de_spac_page_never_reaches_an_earlier_fact(settings: Settings) -> None:
    # No look-ahead: a fact accepted before the merger's cover page is matched
    # as if that page (and every later one) did not exist.
    early = _spac_shares(34_500_000, "q0", _MERGER_AT - timedelta(seconds=1))
    assert _spac_rows(settings, [early]) == _spac_rows(settings, [early], merger=False)
    assert [r["security_id"] for r in _spac_rows(settings, [early])[0]] == [_SPAC]


def _common(ticker: str) -> CoverListing:
    return CoverListing("Common Stock", ticker, "NYSE")


def test_shares_reach_the_as_of_read(settings: Settings) -> None:
    _run(settings)
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        conn.execute("SET TimeZone='UTC'")
        facts = facts_as_of(conn, NOW, [DUAL_B])
    assert facts["value"].to_list() == [1_000_000]


def test_a_filing_accepted_after_the_run_clock_fails_the_chunk(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    # No look-ahead: a record not yet knowable at the run's instant is never stored.
    early = NOW - timedelta(days=200)
    result = _run(settings, now=early)
    assert [(r.source, r.status) for r in result.runs] == [("edgar", FAILED), ("alpaca", FAILED)]
    assert "after" in result.runs[0].message
    assert _counts(read)["securities"] == 0


def test_a_filing_accepted_while_the_run_fetches_is_stored(settings: Settings) -> None:
    # quant-auditor on #164: ingested_at is read after the sources return.
    start = datetime(2019, 3, 4, 20, 0, tzinfo=UTC)  # before DUAL's cover page (20:30)
    ticks = iter([start, NOW, NOW, NOW])
    result = ingest_session(
        settings, prices=_Prices(), filings=_filings(), source="edgar", clock=lambda: next(ticks)
    )
    assert result.ok


def _filing_tables(conn: duckdb.DuckDBPyConnection) -> dict[str, list[tuple[Any, ...]]]:
    tables = ("securities", "listings", "delistings", "classifications", "facts")
    return {t: sorted(conn.execute(f"SELECT * FROM {t}").fetchall(), key=repr) for t in tables}


def test_prefetch_requires_dry_run_by_keyword(settings: Settings) -> None:
    """#629: `dry_run` has no default, so a future dry caller cannot record
    failures by leaving it out."""
    with pytest.raises(TypeError, match="dry_run"):
        _prefetch(_Recorded(_filings()), settings)  # type: ignore[call-arg]


def test_a_prefetched_source_is_built_once_more_with_the_same_rows(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#564: after `_prefetch`, `_ingest_filings` skips its own fetch pass (a
    frozen source has nothing left to fetch) and writes exactly the rows the
    unprefetched path writes, stamped at the same clock."""
    import tradepartner.ingest as ingest

    builds: list[datetime] = []

    def counting(*args: Any, **kwargs: Any) -> Any:
        builds.append(kwargs["ingested_at"])
        return build_classifications(*args, **kwargs)

    monkeypatch.setattr(ingest, "build_classifications", counting)
    written = []
    for prefetch in (False, True):
        builds.clear()
        source: FixtureFilingSource | _Recorded = _filings()
        if prefetch:
            source = _Recorded(source)
            _prefetch(source, settings, dry_run=False)
        conn = duckdb.connect(":memory:")
        conn.execute("SET TimeZone='UTC'")
        init_schema(conn)
        added, _ = _ingest_filings(conn, settings, source, lambda: NOW, "run-1")
        assert added > 0
        written.append(_filing_tables(conn))
        conn.close()
        assert builds[-1] == NOW
        assert len(builds) == 2  # one fetch pass, then the build at the clock
    assert written[0] == written[1]


def test_a_filed_value_that_reverts_is_a_third_row(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    # quant-auditor on #164: A -> B -> A at one known_at stays visible as A.
    def name() -> list[tuple[Any, ...]]:
        return read(
            f"SELECT name, known_at FROM securities WHERE security_id = '{ACME}' ORDER BY known_at"
        )

    def renamed(to: str) -> FixtureFilingSource:
        source = _filings()
        source._index = [
            FilingIndexEntry(
                e.cik, to if e.cik == ACME else e.company_name, e.form, e.accession, e.accepted_at
            )
            for e in source._index
        ]
        return source

    _run(settings, source="edgar")
    one, two = NOW + timedelta(days=1), NOW + timedelta(days=2)
    _run(settings, filings=renamed("Acme Renamed"), now=one, source="edgar")
    _run(settings, filings=renamed("Acme Corp"), now=two, source="edgar")
    _run(settings, filings=renamed("Acme Corp"), now=two + timedelta(hours=1), source="edgar")
    assert [n for n, _ in name()] == ["Acme Corp", "Acme Renamed", "Acme Corp"]
    assert [k for _, k in name()][1:] == [one, two]


def test_a_revised_action_keeps_the_stored_announcement(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    ex = date(2019, 6, 14)
    announced = datetime(2019, 5, 1, 20, 0, tzinfo=UTC)
    first = CorporateAction(
        ACME, ActionType.DIVIDEND, ex, 0.10, announced, "alpaca", announced_at=announced
    )
    revised = CorporateAction(
        ACME, ActionType.DIVIDEND, ex, 0.12, action_first_seen_known_at(ex), "alpaca"
    )
    _run(settings, _Prices(actions=[first]))
    _run(settings, _Prices(actions=[revised]), now=NOW + timedelta(days=1))
    assert read("SELECT announced_at FROM corporate_actions ORDER BY known_at") == [
        (announced,),
        (announced,),
    ]


def _delisting(effective_on: date) -> DelistingFiling:
    return DelistingFiling(
        ACME, "25", "Common Stock", "NYSE", f"{ACME}-19-000025", _at(2019, 6, 20), effective_on
    )


@pytest.mark.parametrize(
    ("effective_on", "fetched"), [(date(2019, 6, 30), True), (date(2019, 6, 27), False)]
)
def test_a_delisted_name_is_fetched_until_effective_but_never_counted(
    settings: Settings, effective_on: date, fetched: bool
) -> None:
    prices = _Prices(missing={ACME})
    result = _run(settings, prices, filings=_filings(delistings=[_delisting(effective_on)]))
    assert result.ok  # ACME's missing bar does not count toward staleness
    bars_call = next(c for c in prices.calls if c[0] == "bars")
    assert (ACME in bars_call[1]) is fetched
    assert "0 of 3 listed names missing" in result.runs[-1].message


class _CountedDelistings(FixtureFilingSource):
    """A fixture source logging every `delistings()` call's `since`."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.delisting_calls: list[datetime | None] = []

    def delistings(self, since: datetime | None = None) -> list[DelistingFiling]:
        self.delisting_calls.append(since)
        return super().delistings(since)


def test_the_edgar_chunk_asks_the_source_for_delistings_exactly_once(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """#828 (#826 NIT): `build_master` and `build_delistings` both read the
    Form 25s, in the fetch pass and again in the write build; the recorded
    proxy answers every read from one source call, for the full history."""
    source = _filings(cls=_CountedDelistings, delistings=[_delisting(date(2019, 6, 30))])
    assert isinstance(source, _CountedDelistings)
    result = _run(settings, filings=source)
    assert result.ok, result.runs[-1].message
    assert source.delisting_calls == [None]
    assert read("SELECT count(*) FROM delistings") == [(1,)]


def test_a_listed_preferred_is_not_in_the_staleness_denominator(settings: Settings) -> None:
    pref = CoverListing("6.00% Series A Preferred Stock", "ACMEP", "NYSE")
    prices = _Prices(missing={f"{ACME}:6-00pct-series-a-preferred-stock"})
    result = _run(settings, prices, filings=_filings(acme_extra=(pref,)))
    assert result.ok, result.runs[-1].message


OTC_B = (
    CoverListing("Class A Common Stock", "DUA", "NASDAQ"),
    CoverListing("Class B Common Stock", "DUB", "OTC"),
)
STAT = "0000000003"  # no cover page: its only listing is snapshot_static


def _with_stat(*, cover: bool = False, **kwargs: Any) -> FixtureFilingSource:
    """`_filings` plus STAT, a common name listed only by a `snapshot_static`
    span, or also by a cover page (a filing-based span) if `cover`."""
    accession = f"{STAT}-18-000001"
    page = CoverPage(
        STAT, f"{STAT}-19-000001", _at(2019, 3, 6), (CoverListing("Common Stock", "STAT", "NYSE"),)
    )
    return _filings(
        extra_index=[FilingIndexEntry(STAT, "Stat Corp", "10-K", accession, _at(2018, 3, 5))],
        extra_headers=[FilingHeader(STAT, accession, "10-K", 3571, _at(2018, 3, 5))],
        extra_facts=[_fact(STAT, "", 3_000_000, accession, _at(2018, 3, 5))],
        extra_snapshot=[CompanySnapshotEntry(STAT, "Stat Corp", "STAT", "NYSE", FETCHED_AT)],
        extra_covers=[page] if cover else [],
        **kwargs,
    )


@pytest.mark.parametrize(("missing", "ok"), [(DUAL_B, True), (ACME, False)])
def test_an_otc_common_name_is_not_in_the_staleness_denominator(
    settings: Settings, missing: str, ok: bool
) -> None:
    # #784: OTC is not one of `universe.exchanges` and the SIP feed has no
    # OTC bars; a NYSE name with no bar still counts (1 of 3 is stale).
    result = _run(settings, _Prices(missing={missing}), filings=_filings(dual_listings=OTC_B))
    assert result.ok is ok, result.runs[-1].message
    if ok:
        assert "0 of 3 listed names missing" in result.runs[-1].message


def _with_renamed_stat(ticker: str, fetched_at: datetime) -> FixtureFilingSource:
    """`_with_stat` whose STAT shows `ticker` in the SEC file fetched at `fetched_at`."""
    accession = f"{STAT}-18-000001"
    return _filings(
        fetched_at,
        extra_index=[FilingIndexEntry(STAT, "Stat Corp", "10-K", accession, _at(2018, 3, 5))],
        extra_headers=[FilingHeader(STAT, accession, "10-K", 3571, _at(2018, 3, 5))],
        extra_facts=[_fact(STAT, "", 3_000_000, accession, _at(2018, 3, 5))],
        extra_snapshot=[CompanySnapshotEntry(STAT, "Stat Corp", ticker, "OTC", fetched_at)],
    )


def test_a_no_cover_page_rename_is_one_dated_row_across_nightly_runs(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    # #2291: each run sees only the current SEC file. The rename is one
    # `snapshot` row from its fetch session, never a second same-start
    # `snapshot_static` row, and the next runs add nothing.
    nights = [
        (NOW, FETCHED_AT, "STAT"),
        (NOW + timedelta(days=3), FETCHED_AT + timedelta(days=3), "STAX"),  # Mon 07-01
        (NOW + timedelta(days=4), FETCHED_AT + timedelta(days=4), "STAX"),
        (NOW + timedelta(days=5), FETCHED_AT + timedelta(days=5), "STAX"),
    ]
    stored = []
    for now, fetched_at, ticker in nights:
        filings = _with_renamed_stat(ticker, fetched_at)
        result = _run(settings, now=now, source="edgar", filings=filings)
        assert result.ok, result.runs[-1].message
        stored.append(_counts(read)["listings"])
    rows = read(
        "SELECT ticker, provenance, valid_from, known_at FROM listings "
        f"WHERE security_id = '{STAT}' ORDER BY valid_from"
    )
    assert rows == [
        ("STAT", "snapshot_static", date(2018, 3, 5), FETCHED_AT),
        ("STAX", "snapshot", date(2019, 7, 1), FETCHED_AT + timedelta(days=4)),
    ]
    assert stored[1] == stored[0]
    assert stored[2] == stored[1] + 1
    assert stored[3] == stored[2]
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        checks = integrity_checks(conn, nights[-1][0], settings)
    (overlap,) = [c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS]
    assert overlap.passed, overlap.violations


def test_snapshot_sightings_store_only_pending_changes(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    nights = [
        (NOW, FETCHED_AT, "STAT"),
        (NOW + timedelta(days=3), FETCHED_AT + timedelta(days=3), "STAX"),
        (NOW + timedelta(days=4), FETCHED_AT + timedelta(days=4), "STAX"),
        (NOW + timedelta(days=5), FETCHED_AT + timedelta(days=5), "STAX"),
    ]
    counts = []
    for now, fetched_at, ticker in nights:
        result = _run(
            settings, now=now, source="edgar", filings=_with_renamed_stat(ticker, fetched_at)
        )
        assert result.ok, result.runs[-1].message
        counts.append(read(f"SELECT count(*) FROM snapshot_sightings WHERE cik = '{STAT}'")[0][0])
    assert counts == [0, 1, 1, 1]


def test_four_nights_of_flapping_snapshot_tickers_write_no_rename(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    for days, ticker in ((0, "STAT"), (3, "STAX"), (4, "STAT"), (5, "STAX")):
        result = _run(
            settings,
            now=NOW + timedelta(days=days),
            source="edgar",
            filings=_with_renamed_stat(ticker, FETCHED_AT + timedelta(days=days)),
        )
        assert result.ok, result.runs[-1].message

    assert read(
        "SELECT ticker, provenance, valid_from FROM listings "
        f"WHERE security_id = '{STAT}' ORDER BY valid_from"
    ) == [("STAT", "snapshot_static", date(2018, 3, 5))]
    assert read(
        f"SELECT ticker FROM snapshot_sightings WHERE cik = '{STAT}' ORDER BY known_at"
    ) == [("STAX",), ("STAT",), ("STAX",)]


def test_a_stored_pre_fix_same_start_pair_gets_one_rename_row(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    # #2291: the real store already holds the bug's shape: a second
    # `snapshot_static` row with the old start, known at a later fetch. The
    # first run after the fix adds one rename row known at that fetch, the
    # next adds nothing, and the old rows stay untouched.
    _run(settings, source="edgar", filings=_with_renamed_stat("STAT", FETCHED_AT))
    bad_fetch = FETCHED_AT + timedelta(days=3)  # Mon 07-01, session 07-01
    with open_for_write(settings) as conn:
        insert_row(
            conn,
            "listings",
            {
                "security_id": STAT,
                "ticker": "STAX",
                "exchange": "OTC",
                "class_title": None,
                "valid_from": date(2018, 3, 5),
                "known_at": bad_fetch,
                "ingested_at": bad_fetch,
                "source": "edgar",
                "provenance": "snapshot_static",
            },
        )
    rows_sql = (
        "SELECT ticker, provenance, valid_from, known_at FROM listings "
        f"WHERE security_id = '{STAT}' ORDER BY valid_from, known_at"
    )
    seeded = read(rows_sql)
    stored = []
    for days in (4, 5):
        fetched_at = FETCHED_AT + timedelta(days=days)
        filings = _with_renamed_stat("STAX", fetched_at)
        result = _run(settings, now=NOW + timedelta(days=days), source="edgar", filings=filings)
        assert result.ok, result.runs[-1].message
        stored.append(read(rows_sql))
    assert stored[0] == [
        *seeded,
        ("STAX", "snapshot", date(2019, 7, 1), FETCHED_AT + timedelta(days=4)),
    ]
    assert stored[1] == stored[0]
    accepted = settings.model_copy(
        update={
            "universe": settings.universe.model_copy(
                update={"accepted_same_day_pairs": [f"{STAT}@2018-03-05"]}
            )
        }
    )
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        checks = integrity_checks(conn, NOW + timedelta(days=5), accepted)
    (overlap,) = [c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS]
    assert overlap.passed, overlap.violations


NOT_COMMON = (
    CoverListing("6.00% Series A Preferred Stock", "ACMEP", "NYSE"),
    CoverListing("5.25% Notes due 2030", "ACME30", "NYSE"),
)


def test_notes_preferreds_and_otc_listings_are_not_fetched(
    settings: Settings,
) -> None:
    # #794: a note, a preferred and an OTC listing are not fetched; a
    # common NYSE name and a benchmark are, and every counted name is.
    prices = _Prices()
    result = _run(settings, prices, filings=_filings(acme_extra=NOT_COMMON, dual_listings=OTC_B))
    assert result.ok, result.runs[-1].message
    fetched = set(next(c for c in prices.calls if c[0] == "bars")[1])
    assert {ACME, SPY} <= fetched
    assert DUAL_B not in fetched
    assert not any(sid.startswith(f"{ACME}:") for sid in fetched)  # preferred, note
    assert "0 of 3 listed names missing" in result.runs[-1].message


BZX_B = (
    CoverListing("Class A Common Stock", "DUA", "NASDAQ"),
    CoverListing("Class B Common Stock", "DUB", "CBOE_BZX"),
)


def test_a_cboe_bzx_common_listing_is_not_fetched_by_default(settings: Settings) -> None:
    # #4105: today's behaviour: CBOE_BZX is off `universe.exchanges`, so a common
    # listing there is not fetched and not in the staleness denominator.
    assert settings.ingest.fetch_exchanges == []
    prices = _Prices()
    result = _run(settings, prices, filings=_filings(dual_listings=BZX_B))
    assert result.ok, result.runs[-1].message
    assert DUAL_B not in set(next(c for c in prices.calls if c[0] == "bars")[1])


def test_a_cboe_bzx_common_listing_is_fetched_with_fetch_exchanges(settings: Settings) -> None:
    # #4105: `ingest.fetch_exchanges` fetches its listings' bars without adding
    # them to the universe's rule 2 or to the ingest's staleness denominator.
    tuned = settings.model_copy(
        update={"ingest": settings.ingest.model_copy(update={"fetch_exchanges": ["CBOE_BZX"]})}
    )
    prices = _Prices()
    result = _run(tuned, prices, filings=_filings(dual_listings=BZX_B))
    assert result.ok, result.runs[-1].message
    assert {ACME, SPY, DUAL_B} <= set(next(c for c in prices.calls if c[0] == "bars")[1])
    assert "0 of 3 listed names missing" in result.runs[-1].message


def test_the_fetched_security_types_come_from_config(settings: Settings) -> None:
    # #794: a type the universe admits is fetched; a note still is not.
    types = [*settings.universe.security_types, "preferred"]
    tuned = settings.model_copy(
        update={"universe": settings.universe.model_copy(update={"security_types": types})}
    )
    prices = _Prices()
    _run(tuned, prices, filings=_filings(acme_extra=NOT_COMMON))
    fetched = set(next(c for c in prices.calls if c[0] == "bars")[1])
    assert f"{ACME}:6-00pct-series-a-preferred-stock" in fetched
    assert f"{ACME}:5-25pct-notes-due-2030" not in fetched


@pytest.mark.parametrize(
    ("sid", "exchange", "types", "fetched"),
    [
        ("X", "NYSE", {}, True),  # no classification row yet
        ("X", "NYSE", {"X": {"unclassifiable"}}, True),  # e.g. before a spin-off's first 10-Q
        ("X", "NYSE", {"X": {"debt", "common"}}, True),  # common in one revision
        ("X", "NYSE", {"X": {"spac"}}, True),  # #802 owner: blocklist, not allowlist
        ("X", "NYSE", {"X": {"foreign"}}, True),
        ("X", "NYSE", {"X": {"fund"}}, True),
        ("X", "NYSE", {"X": {"depositary"}}, True),
        ("X", "NYSE", {"X": {"debt"}}, False),
        ("X", "NYSE", {"X": {"preferred"}}, False),
        ("X", "NYSE", {"X": {"warrant"}}, False),
        ("X", "NYSE", {"X": {"unit"}}, False),
        ("X", "NYSE", {"X": {"right"}}, False),
        ("X", "OTC", {"X": {"common"}}, False),
        (SPY, "OTC", {}, True),  # a benchmark whatever its listing
    ],
)
def test_the_fetch_predicate(
    settings: Settings, sid: str, exchange: str, types: dict[str, set[str]], fetched: bool
) -> None:
    assert _fetched(sid, {"exchange": exchange}, {SPY}, types, settings) is fetched


def test_types_known_has_every_revision_known_at_t_and_none_after(settings: Settings) -> None:
    _run(settings, source="edgar")
    later = NOW + timedelta(days=1)
    with open_for_write(settings) as conn:
        cursor = conn.execute("SELECT * FROM classifications WHERE security_id = ?", [ACME])
        names = [d[0] for d in cursor.description]
        row = dict(zip(names, cursor.fetchone() or (), strict=True))
        insert_row(
            conn,
            "classifications",
            {**row, "security_type": "foreign", "known_at": later, "ingested_at": later},
        )
        assert _types_known(conn, NOW)[ACME] == {"common"}  # no look-ahead
        assert _types_known(conn, later)[ACME] == {"common", "foreign"}


def test_the_staleness_exchange_filter_comes_from_config(settings: Settings) -> None:
    exchanges = [*settings.universe.exchanges, "OTC"]
    tuned = settings.model_copy(
        update={"universe": settings.universe.model_copy(update={"exchanges": exchanges})}
    )
    result = _run(tuned, _Prices(missing={DUAL_B}), filings=_filings(dual_listings=OTC_B))
    assert result.runs[-1].status == STALE


def test_a_snapshot_static_only_name_with_no_bar_is_reported_not_counted(
    settings: Settings,
) -> None:
    # #784 (owner option a): its back-dated ticker may not be the one it traded under.
    result = _run(settings, _Prices(missing={STAT}), filings=_with_stat())
    assert result.ok, result.runs[-1].message
    message = result.runs[-1].message
    assert "0 of 4 listed names missing" in message
    assert f"1 snapshot-only names with no rows (not counted): {STAT}" in message


def test_a_name_with_a_filing_based_span_and_no_bar_still_counts(settings: Settings) -> None:
    result = _run(settings, _Prices(missing={STAT}), filings=_with_stat(cover=True))
    assert result.runs[-1].status == STALE and STAT in result.runs[-1].message
    assert "snapshot-only" not in result.runs[-1].message


def test_a_missing_benchmark_still_counts_though_snapshot_static(settings: Settings) -> None:
    # SPY's listing is snapshot_static on NYSE_ARCA (not a universe exchange);
    # with ACME as the reference, only the benchmark rule keeps SPY counted.
    tuned = settings.model_copy(
        update={"ingest": settings.ingest.model_copy(update={"reference_symbol": "ACME"})}
    )
    result = _run(tuned, _Prices(missing={SPY}))
    assert result.runs[-1].status == STALE and SPY in result.runs[-1].message
    assert "snapshot-only" not in result.runs[-1].message


NEWCO = "0000000004"  # first listed by a cover page accepted on `accepted`


def _with_newco(accepted: datetime, **kwargs: Any) -> FixtureFilingSource:
    """`_filings` plus NEWCO, a NYSE common name first listed at `accepted`."""
    accession = f"{NEWCO}-19-000001"
    page = CoverPage(NEWCO, accession, accepted, (CoverListing("Common Stock", "NEWC", "NYSE"),))
    return _filings(
        extra_index=[FilingIndexEntry(NEWCO, "Newco Inc", "10-K", accession, accepted)],
        extra_headers=[FilingHeader(NEWCO, accession, "10-K", 3571, accepted)],
        extra_facts=[_fact(NEWCO, "", 2_000_000, accession, accepted)],
        extra_covers=[page],
        **kwargs,
    )


def _loose(settings: Settings) -> Settings:
    return settings.model_copy(
        update={"ingest": settings.ingest.model_copy(update={"max_missing_share": 0.3})}
    )


def _early() -> FixtureFilingSource:
    """`_filings` with SPY's snapshot known before the previous session."""
    return _filings(fetched_at=_at(2019, 6, 3))


PREVIOUS = NOW - timedelta(days=1)  # expected session 2019-06-27


def test_a_name_dark_since_before_the_previous_session_is_reported_not_counted(
    settings: Settings,
) -> None:
    # #784 (dark names): no bar at 06-27 either, so 06-28's miss is not counted.
    assert _run(_loose(settings), _Prices(missing={ACME}), now=PREVIOUS, filings=_early()).ok
    result = _run(settings, _Prices(missing={ACME}), filings=_early())
    assert result.ok, result.runs[-1].message
    message = result.runs[-1].message
    assert "0 of 3 listed names missing" in message
    assert f"1 names with no bar in the previous chunk (not counted): {ACME}" in message


def test_a_name_with_a_bar_at_the_previous_session_and_none_now_counts(
    settings: Settings,
) -> None:
    assert _run(settings, now=PREVIOUS, filings=_early()).ok
    result = _run(settings, _Prices(missing={ACME}), filings=_early())
    assert result.runs[-1].status == STALE and ACME in result.runs[-1].message


def test_a_name_first_listed_this_session_with_no_bar_counts(settings: Settings) -> None:
    assert _run(settings, now=PREVIOUS, filings=_early()).ok
    filings = _with_newco(_at(2019, 6, 28), fetched_at=_at(2019, 6, 3))
    result = _run(settings, _Prices(missing={NEWCO}), filings=filings)
    assert result.runs[-1].status == STALE and NEWCO in result.runs[-1].message


def _dark_limited(settings: Settings, share: float) -> Settings:
    return settings.model_copy(
        update={"ingest": settings.ingest.model_copy(update={"max_dark_share": share})}
    )


def test_too_many_dark_names_make_the_run_stale(settings: Settings) -> None:
    # #796 (i a): dark names leave the missing share, so a gradual dropout is
    # bounded by their own share of the listed set (here 1 of 4).
    assert _run(_loose(settings), _Prices(missing={ACME}), now=PREVIOUS, filings=_early()).ok
    result = _run(_dark_limited(settings, 0.2), _Prices(missing={ACME}), filings=_early())
    assert result.runs[-1].status == STALE, result.runs[-1].message
    assert "1 of 4 listed names (25.0%, over 20.0%) are dark or snapshot-only" in (
        result.runs[-1].message
    )
    assert ACME in result.runs[-1].message


def test_dark_names_within_the_limit_leave_the_run_ok(settings: Settings) -> None:
    assert _run(_loose(settings), _Prices(missing={ACME}), now=PREVIOUS, filings=_early()).ok
    result = _run(_dark_limited(settings, 0.25), _Prices(missing={ACME}), filings=_early())
    assert result.ok, result.runs[-1].message


def test_snapshot_only_names_count_toward_the_dark_share(settings: Settings) -> None:
    # 1 of 5 listed names is snapshot-only with no bar.
    tuned = _dark_limited(settings, 0.15)
    result = _run(tuned, _Prices(missing={STAT}), filings=_with_stat())
    assert result.runs[-1].status == STALE, result.runs[-1].message
    assert "1 of 5 listed names (20.0%, over 15.0%) are dark or snapshot-only" in (
        result.runs[-1].message
    )


def test_a_name_up_listed_from_otc_this_session_with_no_bar_counts(settings: Settings) -> None:
    # #796: DUB moves from OTC to NASDAQ on 06-28. Its first listing on a
    # universe exchange starts this session, so it is a new listing, not dark.
    otc = _filings(fetched_at=_at(2019, 6, 3), dual_listings=OTC_B)
    assert _run(settings, now=PREVIOUS, filings=otc).ok
    up = CoverPage(
        DUAL,
        f"{DUAL}-19-000002",
        _at(2019, 6, 28),
        (
            CoverListing("Class A Common Stock", "DUA", "NASDAQ"),
            CoverListing("Class B Common Stock", "DUB", "NASDAQ"),
        ),
    )
    filings = _filings(fetched_at=_at(2019, 6, 3), dual_listings=OTC_B, extra_covers=[up])
    result = _run(settings, _Prices(missing={DUAL_B}), filings=filings)
    assert result.runs[-1].status == STALE, result.runs[-1].message
    assert DUAL_B in result.runs[-1].message


def _bar(sid: str, session: date, ingested_at: datetime) -> dict[str, Any]:
    known = datetime.combine(session, datetime.min.time(), UTC) + timedelta(hours=21)
    return {
        "security_id": sid,
        "session": session,
        "open": 10.0,
        "high": 10.0,
        "low": 10.0,
        "close": 10.0,
        "volume": 100,
        "known_at": known,
        "ingested_at": ingested_at,
        "source": "alpaca",
        "provenance": "bar",
    }


def _sessions(first: date, last: date) -> list[date]:
    """The XNYS sessions in `[first, last]`: the calendar, never weekdays."""
    sessions = all_sessions()
    return list(sessions[bisect_left(sessions, first) : bisect_right(sessions, last)])


def _seed_prices(
    settings: Settings, sessions: Sequence[date], ids: Iterable[str], at: datetime
) -> None:
    """A hole-free store (#1572): one `_bar` per `ids` name per session of
    `sessions`, so a daily run for a later session has nothing to catch up."""
    with open_for_write(settings) as conn:
        for day in sessions:
            for sid in ids:
                insert_row(conn, "prices_daily", _bar(sid, day, at))


def test_may_count_reads_bars_ingested_by_t_and_always_the_benchmarks(
    settings: Settings,
) -> None:
    # #796: "already in the store" means ingested by t, not known by t: a
    # backfilled bar of the previous session stamped after t is not there yet.
    # A benchmark may always count, with or without a bar.
    t = NOW
    with open_for_write(settings) as conn:
        init_schema(conn)
        insert_row(conn, "prices_daily", _bar(ACME, date(2019, 6, 27), t - timedelta(hours=1)))
        insert_row(conn, "prices_daily", _bar(DUAL_B, date(2019, 6, 27), t + timedelta(hours=1)))
        window = (date(2019, 6, 27), date(2019, 6, 27))
        may = _may_count(conn, t, window, {}, {SPY})
    assert may == {ACME, SPY}


# --- stale listings (#1234, the ADR 0003 #1199 rule in the missing share) -----

MARCH = datetime(2019, 3, 6, 2, 0, tzinfo=UTC)  # 21:00 ET: expected session 2019-03-05
JUNE_20 = datetime(2019, 6, 21, 2, 0, tzinfo=UTC)  # expected session 2019-06-20
MARCH_FILINGS = _at(2019, 3, 5)  # every filing (and SPY's snapshot) known by MARCH


def _missing_share(settings: Settings, share: float) -> Settings:
    return settings.model_copy(
        update={"ingest": settings.ingest.model_copy(update={"max_missing_share": share})}
    )


def _march_then_june(
    settings: Settings,
    prices: _Prices,
    *,
    dark: frozenset[str] = frozenset({ACME}),
    bars: Sequence[dict[str, Any]] = (),
) -> SourceRun:
    """Every name gets a bar at 2019-03-05; the sessions to 06-19 are seeded
    for the names that keep trading (a name in `dark` goes dark at 03-05), so
    the store is hole-free where #1572's catch-up requires it, and a name in
    `dark` is 75 sessions dark at the reference symbol's last bar (06-20, the
    06-20 run's own). The store gets `bars`; then the 06-28 run (previous
    session never ingested, so every miss would count) fetches with `prices`,
    catching up the un-ingested 06-21..06-27. Returns the 06-28 price run."""
    filings = _filings(fetched_at=MARCH_FILINGS)
    assert _run(settings, now=MARCH, filings=filings).ok
    _seed_prices(
        settings,
        _sessions(date(2019, 3, 6), date(2019, 6, 19)),
        [sid for sid in IDS if sid not in dark],
        NOW,
    )
    loose = _missing_share(settings, 0.5)
    assert _run(loose, _Prices(missing=set(dark)), now=JUNE_20, filings=filings).ok
    if bars:
        with open_for_write(settings) as conn:
            for row in bars:
                insert_row(conn, "prices_daily", row)
    return _run(settings, prices, filings=filings).runs[-1]


def _stale_after(settings: Settings, sessions: int) -> Settings:
    return settings.model_copy(
        update={"gap": settings.gap.model_copy(update={"stale_listing_sessions": sessions})}
    )


def test_a_long_dark_listed_name_is_reported_not_counted(settings: Settings) -> None:
    # ACME's last bar is 2019-03-05, 75 sessions before SPY's (06-20; > 63): a
    # stale listing, out of both sides of the share (1 of 4 would be 25% > 5%).
    run = _march_then_june(settings, _Prices(missing={ACME}))
    assert run.status == OK, run.message
    assert "0 of 3 listed names missing" in run.message
    assert f"1 {STALE_LISTINGS} (not counted): {ACME}" in run.message


def test_the_stale_listing_key_comes_from_gap_config(settings: Settings) -> None:
    # The same 75 dark sessions at a key of 75 (not more than it): ACME counts.
    run = _march_then_june(_stale_after(settings, 75), _Prices(missing={ACME}))
    assert run.status == STALE and ACME in run.message
    assert STALE_LISTINGS not in run.message


def test_a_lapse_in_ingests_makes_no_name_stale(settings: Settings) -> None:
    # Every name, the reference included, last traded 03-05: dark is counted
    # up to the reference's last bar, so ACME's miss at 06-28 still counts.
    # #1572: the store is hole-free to 06-26 (the run catches up 06-27), so
    # the reference's last bar stays 03-05 and the anchor is old, exactly the
    # lapse this rule is blind to.
    filings = _filings(fetched_at=MARCH_FILINGS)
    assert _run(settings, now=MARCH, filings=filings).ok
    _seed_prices(settings, _sessions(date(2019, 3, 6), date(2019, 6, 26)), {DUAL, DUAL_B}, NOW)
    run = _run(settings, _Prices(missing={ACME}), filings=filings).runs[-1]
    assert run.status == STALE and ACME in run.message
    assert STALE_LISTINGS not in run.message


def test_a_stale_listing_that_trades_again_counts(settings: Settings) -> None:
    run = _march_then_june(settings, _Prices())
    assert run.status == OK
    assert "0 of 4 listed names missing" in run.message
    assert STALE_LISTINGS not in run.message


def test_a_long_dark_benchmark_still_counts(settings: Settings) -> None:
    # SPY dark since 03-05 like a stale listing, but benchmarks are never left out.
    tuned = settings.model_copy(
        update={"ingest": settings.ingest.model_copy(update={"reference_symbol": "ACME"})}
    )
    run = _march_then_june(tuned, _Prices(missing={SPY}), dark=frozenset({SPY}))
    assert run.status == STALE and SPY in run.message
    assert STALE_LISTINGS not in run.message


def test_stale_listings_stay_out_of_the_dark_share(settings: Settings) -> None:
    run = _march_then_june(_dark_limited(settings, 0.0), _Prices(missing={ACME}))
    assert run.status == OK, run.message


def test_a_stale_listing_beside_a_dark_name_leaves_the_dark_denominator(
    settings: Settings,
) -> None:
    # 06-27: DUB has no bar. 06-28: ACME (stale) and DUB (dark) have none.
    # The dark share is 1 of 3 (ACME on neither side), and ACME is not dark.
    # #1572: the store is seeded hole-free through 06-26 for the names that
    # keep trading, so each run has nothing to catch up and only the session
    # it runs for is fetched.
    filings = _filings(fetched_at=MARCH_FILINGS)
    loose = _missing_share(settings, 0.5)
    trading = [sid for sid in IDS if sid not in {ACME, DUAL_B}]
    assert _run(settings, now=MARCH, filings=filings).ok
    _seed_prices(settings, _sessions(date(2019, 3, 6), date(2019, 6, 19)), trading, NOW)
    assert _run(loose, _Prices(missing={ACME}), now=JUNE_20, filings=filings).ok
    _seed_prices(settings, _sessions(date(2019, 6, 21), date(2019, 6, 26)), trading, NOW)
    both = {ACME, DUAL_B}
    assert _run(loose, _Prices(missing=both), now=PREVIOUS, filings=filings).ok
    run = _run(_dark_limited(settings, 0.3), _Prices(missing=both), filings=filings).runs[-1]
    assert run.status == STALE, run.message
    assert "1 of 3 listed names (33.3%, over 30.0%) are dark or snapshot-only" in run.message
    assert f"1 {STALE_LISTINGS} (not counted): {ACME}" in run.message
    assert f"1 {DARK} (not counted): {DUAL_B}" in run.message


def test_bars_after_the_session_or_known_after_the_run_leave_a_name_stale(
    settings: Settings,
) -> None:
    # No look-ahead: a bar past the expected session, and one known after the
    # run's read time, cannot make ACME live again.
    later = _bar(ACME, date(2019, 7, 1), NOW + timedelta(days=3))
    later["known_at"] = later["ingested_at"]
    late = _bar(ACME, date(2019, 6, 20), NOW + timedelta(hours=1))
    late["known_at"] = late["ingested_at"]
    run = _march_then_june(settings, _Prices(missing={ACME}), bars=[later, late])
    assert run.status == OK, run.message
    assert f"1 {STALE_LISTINGS} (not counted): {ACME}" in run.message


def test_a_recent_bar_known_by_the_run_keeps_a_name_counted(settings: Settings) -> None:
    # The control for the test above: the same 06-20 bar known before the run.
    recent = _bar(ACME, date(2019, 6, 20), NOW - timedelta(days=1))
    run = _march_then_june(settings, _Prices(missing={ACME}), bars=[recent])
    assert run.status == STALE and ACME in run.message


def test_run_messages_are_redacted_cleaned_and_capped(
    tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    secret = "sk-sentinel-4f2a"
    settings = Settings(
        _env_file=None,
        store={"path": str(tmp_path / "store.duckdb"), "lock_retry_seconds": 1},
        ingest={"max_message_chars": 200},
        alpaca_api_secret=secret,
        sec_edgar_user_agent="Owner owner@example.com",
    )

    class Leaky(_Prices):
        def corporate_actions(
            self, security_ids: Sequence[str], start: date, end: date
        ) -> list[CorporateAction]:
            raise RuntimeError(f"auth {secret} ua Owner owner@example.com\x1b[31m" + "x" * 5000)

    result = ingest_session(settings, prices=Leaky(), filings=_filings(), clock=lambda: NOW)
    stored = read("SELECT message FROM ingestion_runs WHERE source = 'alpaca'")[0][0]
    for message in (stored, result.runs[-1].message):
        assert secret not in message and "owner@example.com" not in message
        assert "[redacted]" in message and "\x1b" not in message
        assert len(message) == 200


# --- #3631: the merger report is a typed attribute; a permanent error fails --


def test_fetch_prices_reads_the_merger_report_without_getattr(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `PriceSource` that never sets `last_actions_report` hands the driver
    the class default, `None`."""
    from tradepartner import ingest as ingest_module

    seen: list[object] = []
    count = ingest_module._count_merger_report

    def spy(stats: dict[str, int], report: Any) -> None:
        seen.append(report)
        count(stats, report)

    monkeypatch.setattr(ingest_module, "_count_merger_report", spy)
    prices = _Prices()
    assert "last_actions_report" not in vars(prices)
    result = _run(settings, prices)
    assert result.ok, result.runs
    assert seen == [None]


def test_a_permanent_error_on_the_merger_request_fails_the_alpaca_chunk(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """A 403 from the merger request is not tolerated: the alpaca chunk's
    run row is `failed` and names the `APIError`."""
    import requests
    from alpaca.common.exceptions import APIError

    class Refused(_Prices):
        def mergers(self, start: date, end: date) -> list[Any]:
            response = requests.Response()
            response.status_code = 403
            raise APIError('{"message": "forbidden"}', requests.HTTPError(response=response))

    result = _run(settings, Refused())
    assert result.runs[-1].status == FAILED
    assert "APIError" in result.runs[-1].message
    assert read("SELECT status FROM ingestion_runs WHERE source = 'alpaca'") == [(FAILED,)]


def test_a_chunked_encoding_error_on_the_merger_request_is_transient() -> None:
    """#3760: a connection dropped mid-response on the merger request is
    transient, so the fetch is counted unanswered, never raised, and the
    alpaca chunk keeps the day's price work (as it does for #3714's review
    finding)."""
    import requests

    from tradepartner.adapters.alpaca_prices import _transient

    dropped = requests.exceptions.ChunkedEncodingError("connection broken")
    assert not isinstance(dropped, requests.ConnectionError)
    assert _transient(dropped)
    for permanent in (
        requests.exceptions.HTTPError("refused"),
        PermissionError("denied"),
        FileNotFoundError("gone"),
    ):
        assert not _transient(permanent)


# --- #573: a failed run row names where the error was raised --------------


def test_failed_run_message_names_the_raising_file_line_and_function(
    settings: Settings,
) -> None:
    result = _run(settings, _Prices(fail="bars"))
    assert result.runs[-1].status == FAILED
    message = result.runs[-1].message
    assert "RuntimeError: bars endpoint down" in message
    assert " | at: " in message
    where = message.split(" | at: ", 1)[1]
    assert "test_ingest.py" in where
    assert " in bars" in where


def test_failed_run_message_has_no_local_or_argument_values(settings: Settings) -> None:
    # The traceback is read for file/line/function only; `_where` never reads
    # a frame's locals or arguments, so a secret-looking one of each must not
    # leak even though neither is a configured secret `_clean` would catch.
    def _inner(argument: str) -> None:
        local_secret = "sk-local-9f3c21"
        assert local_secret  # kept "in scope" for the frame, never read back
        raise ValueError("boom")

    class Boom(_Prices):
        def bars(self, security_ids: Sequence[str], start: date, end: date) -> list[Bar]:
            _inner("sk-argument-7e21aa")

    result = _run(settings, Boom())
    message = result.runs[-1].message
    assert result.runs[-1].status == FAILED
    assert "ValueError: boom" in message
    assert "sk-local-9f3c21" not in message
    assert "sk-argument-7e21aa" not in message
    assert "_inner" in message


def test_failed_run_message_includes_the_chained_causes_frame(settings: Settings) -> None:
    def _root_cause() -> None:
        raise KeyError("cik")

    class Boom(_Prices):
        def bars(self, security_ids: Sequence[str], start: date, end: date) -> list[Bar]:
            try:
                _root_cause()
            except KeyError as exc:
                raise RuntimeError("wrapped") from exc

    result = _run(settings, Boom())
    message = result.runs[-1].message
    assert result.runs[-1].status == FAILED
    assert "RuntimeError: wrapped" in message
    where = message.split(" | at: ", 1)[1]
    assert "_root_cause" in where
    assert "bars" in where


def test_failed_run_message_where_is_length_bounded(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        store={"path": str(tmp_path / "store.duckdb"), "lock_retry_seconds": 1},
        ingest={"max_where_chars": 60},
    )

    def _deep(n: int) -> None:
        if n == 0:
            raise RuntimeError("deep failure")
        _deep(n - 1)

    class Boom(_Prices):
        def bars(self, security_ids: Sequence[str], start: date, end: date) -> list[Bar]:
            _deep(20)

    result = _run(settings, Boom())
    message = result.runs[-1].message
    assert result.runs[-1].status == FAILED
    # The error text is never cut to make room for frames.
    assert "RuntimeError: deep failure" in message
    assert len(message) <= 60


# --- filed-row revisions, decided per key (quant-auditor re-audit on #164) --


def _store() -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(":memory:")
    init_schema(conn)
    return conn


def _classification(sic: int, known_at: datetime, ingested_at: datetime) -> dict[str, Any]:
    return {
        "security_id": ACME,
        "sic": sic,
        "security_type": "common",
        "rule": "common_default",
        "known_at": known_at,
        "ingested_at": ingested_at,
        "source": "edgar",
        "provenance": "filing",
    }


def _security(name: str, known_at: datetime, ingested_at: datetime) -> dict[str, Any]:
    return {
        "security_id": ACME,
        "cik": ACME,
        "name": name,
        "benchmark": False,
        "known_at": known_at,
        "ingested_at": ingested_at,
        "source": "edgar",
        "provenance": "filing",
    }


T1, T2, T3 = _at(2019, 1, 2), _at(2019, 2, 1), _at(2019, 3, 1)


@pytest.mark.parametrize(
    ("table", "make", "old", "restated", "kept"),
    [
        ("classifications", _classification, 3571, 3572, 7372),
        ("securities", _security, "Acme", "Acme Restated", "Acme Two"),
    ],
)
def test_a_restated_older_row_neither_ties_nor_fails(
    table: str, make: Callable[..., dict[str, Any]], old: Any, restated: Any, kept: Any
) -> None:
    conn = _store()
    first = [make(old, T1, NOW), make(kept, T2, NOW)]
    assert _add_rows(conn, table, first, ingested_at=NOW, current=False) == 2
    later = NOW + timedelta(days=1)
    again = [make(restated, T1, later), make(kept, T2, later)]
    for _ in range(2):  # the restated history adds nothing, now and on re-run
        assert _add_rows(conn, table, again, ingested_at=later, current=False) == 0
    column = "sic" if table == "classifications" else "name"
    read = conn.execute(f"SELECT {column} FROM {table} ORDER BY known_at").fetchall()
    assert read[-1] == (kept,)


def test_a_late_filing_behind_a_stored_revision_is_one_row_at_ingested_at() -> None:
    conn = _store()
    _add_rows(conn, "securities", [_security("A", T1, NOW)], ingested_at=NOW, current=False)
    one = NOW + timedelta(days=1)
    _add_rows(conn, "securities", [_security("B", T1, one)], ingested_at=one, current=False)
    two = NOW + timedelta(days=2)
    late = [_security("B", T1, two), _security("C", T3, two)]  # C@T3 < the stored B@one
    assert _add_rows(conn, "securities", late, ingested_at=two, current=False) == 1
    assert (
        _add_rows(conn, "securities", late, ingested_at=two + timedelta(hours=1), current=False)
        == 0
    )
    rows = conn.execute("SELECT name, known_at FROM securities ORDER BY known_at").fetchall()
    assert rows == [("A", T1), ("B", one), ("C", two)]


# --- a fact accession re-dated A -> B -> A (#258, option a) ------------------


def _redated(
    as_of_date: date, at: datetime, accession: str = f"{ACME}-18-000001"
) -> dict[str, Any]:
    return {
        "security_id": ACME,
        "fact_name": "shares_outstanding",
        "as_of_date": as_of_date,
        "class_member": "",
        "value": 5_000_000.0,
        "filing_accession": accession,
        "known_at": T1,
        "ingested_at": at,
        "source": "edgar",
        "provenance": "filing",
    }


def _served(conn: duckdb.DuckDBPyConnection, t: datetime, accession: str) -> list[date]:
    rows = facts_as_of(conn, t, [ACME])
    return sorted(rows.filter(rows["filing_accession"] == accession)["as_of_date"].to_list())


_A, _B = date(2018, 12, 31), date(2018, 12, 15)


def test_fact_redated_a_to_b_to_a_serves_a_again() -> None:
    """#258: the writer re-inserts a pair that is not the accession's latest
    ingest, so A -> B -> A serves A again; stored rows are never rewritten."""
    conn = _store()
    accession = f"{ACME}-18-000001"
    first, second, third = NOW, NOW + timedelta(days=1), NOW + timedelta(days=2)
    for at, day in ((first, _A), (second, _B), (third, _A)):
        assert _add_rows(conn, "facts", [_redated(day, at)], ingested_at=at, current=False) == 1
    again = third + timedelta(hours=1)
    assert _add_rows(conn, "facts", [_redated(_A, again)], ingested_at=again, current=False) == 0
    assert _served(conn, again, accession) == [_A]
    stored = conn.execute(
        "SELECT as_of_date, known_at, ingested_at FROM facts ORDER BY ingested_at"
    ).fetchall()
    # B keeps its filing's acceptance (the T11e re-date, unchanged); the
    # returned A is a revision row known only from the third ingest.
    assert stored == [(_A, T1, first), (_B, T1, second), (_A, third, third)]


def test_fact_redating_back_is_not_seen_before_its_ingest() -> None:
    """No look-ahead: what each ingest left the store serving stays served
    at every as-of time before the next one; the returned A only from it."""
    conn = _store()
    accession = f"{ACME}-18-000001"
    first, second, third = NOW, NOW + timedelta(days=1), NOW + timedelta(days=2)
    tick = timedelta(microseconds=1)
    _add_rows(conn, "facts", [_redated(_A, first)], ingested_at=first, current=False)
    assert _served(conn, second - tick, accession) == [_A]
    _add_rows(conn, "facts", [_redated(_B, second)], ingested_at=second, current=False)
    before_third = _served(conn, third - tick, accession)
    assert before_third == [_B]
    _add_rows(conn, "facts", [_redated(_A, third)], ingested_at=third, current=False)
    assert _served(conn, T1 - tick, accession) == []
    assert _served(conn, second, accession) == [_B]
    assert _served(conn, third - tick, accession) == before_third
    assert _served(conn, third, accession) == [_A]


def test_fact_accession_set_is_the_complete_current_snapshot() -> None:
    """An accession's incoming rows are its whole current date set: a date
    the source drops leaves later reads, and comes back when restored."""
    conn = _store()
    accession = f"{ACME}-18-000001"
    first, second, third = NOW, NOW + timedelta(days=1), NOW + timedelta(days=2)

    def ingest(days: tuple[date, ...], at: datetime) -> int:
        rows = [_redated(day, at) for day in days]
        return _add_rows(conn, "facts", rows, ingested_at=at, current=False)

    assert ingest((_A, _B), first) == 2
    assert ingest((_B,), second) == 1
    assert ingest((_A, _B), third) == 2
    assert ingest((_A, _B), third + timedelta(hours=1)) == 0
    tick = timedelta(microseconds=1)
    assert _served(conn, second - tick, accession) == [_B, _A]
    assert _served(conn, third - tick, accession) == [_B]
    assert _served(conn, third, accession) == [_B, _A]


def test_two_accessions_redated_back_onto_one_date_in_one_run_do_not_collide() -> None:
    """The store's key has no accession: two accessions re-dated back onto
    one date in one run stamp it once, with the newer filing's value (the
    per-key writer's latest), and later runs add nothing (no churn)."""
    conn = _store()
    one, two = f"{ACME}-18-000001", f"{ACME}-18-000002"
    first, second, third = NOW, NOW + timedelta(days=1), NOW + timedelta(days=2)

    def ingest(day: date, at: datetime) -> int:
        newer = {**_redated(day, at, two), "value": 6_000_000.0, "known_at": T2}
        rows = [_redated(day, at, one), newer]
        return _add_rows(conn, "facts", rows, ingested_at=at, current=False)

    assert ingest(_A, first) == 2
    assert ingest(_B, second) == 2
    assert ingest(_A, third) == 1
    served = facts_as_of(conn, third, [ACME])
    assert served.filter(served["as_of_date"] == _A)["value"].to_list() == [6_000_000.0]
    assert _served(conn, third, two) == [_A]
    for hours in (1, 2):
        assert ingest(_A, third + timedelta(hours=hours)) == 0


def test_same_value_accessions_redated_back_in_one_run_stamp_the_date_once() -> None:
    """Two accessions giving one date the same value, both re-dated back in
    one run: the date is stamped once (`UNIQUE`), the other accession is
    completed on the next run, and then nothing more is added."""
    conn = _store()
    one, two = f"{ACME}-18-000001", f"{ACME}-18-000002"
    first, second, third = NOW, NOW + timedelta(days=1), NOW + timedelta(days=2)

    def ingest(day: date, at: datetime, other: date) -> int:
        rows = [_redated(day, at, one), {**_redated(other, at, two), "known_at": T2}]
        return _add_rows(conn, "facts", rows, ingested_at=at, current=False)

    c = date(2018, 11, 30)
    assert ingest(_A, first, c) == 2
    assert ingest(_B, second, _B) == 2  # one's B first seen; two's B re-inserted
    assert ingest(_A, third, _A) == 1  # both back onto A: stamped once, two's
    assert (_served(conn, third, one), _served(conn, third, two)) == ([_B], [_A])
    fourth = third + timedelta(hours=1)
    assert ingest(_A, fourth, _A) == 1
    assert facts_as_of(conn, fourth, [ACME])["as_of_date"].to_list() == [_A]
    assert ingest(_A, fourth + timedelta(hours=1), _A) == 0


@pytest.mark.parametrize("stored_after", [timedelta(0), timedelta(hours=1)])
def test_a_fact_revision_behind_a_stored_ingest_is_refused_as_back_dated(
    stored_after: timedelta,
) -> None:
    """#2968: a revision of an accession is refused when the store holds an
    ingest of it at or after the run's instant (an earlier run at that
    instant, or a later one): stamped at the run it would not be the
    accession's latest ingest, so the dropped date would stay served."""
    conn = _store()
    at = NOW + timedelta(days=1)
    stored = at + stored_after
    rows = [_redated(_A, stored), _redated(_B, stored)]
    assert _add_rows(conn, "facts", rows, ingested_at=stored, current=False) == 2
    with pytest.raises(ValueError, match="back-dated"):
        _add_rows(conn, "facts", [_redated(_A, at)], ingested_at=at, current=False)


def test_cover_page_duplicate_pair_does_not_abort_the_listings_write() -> None:
    """#687: `build_master` must never hand `_add_rows` two `listings` rows
    with the same (security_id, ticker, exchange, valid_from, known_at)
    key, or the store's UNIQUE constraint aborts the whole EDGAR write
    (the failing path of the 2026-10-03 backfill rerun). Real shapes:
    Honda (CIK 0000864270) 10-Q accepted 2021-11-09, two 0.750%
    medium-term notes both tagged HMC/26A on one cover page; Moatable
    (CIK 0001509223) 10-Q accepted 2023-08-14, Class A ordinary shares and
    their ADS both retickered to MTBL on one cover page."""
    notes_cik = "0000900001"
    ads_cik = "0000900002"
    ads_title = "American depositary shares, each representing 45 Class A ordinary shares"
    class_a_title = "Class A ordinary shares, par value $0.001 per share*"
    source = FixtureFilingSource(
        index=[
            FilingIndexEntry(notes_cik, "Honda-like Co", "10-K", f"{notes_cik}-1", _at(2015, 3, 1)),
            FilingIndexEntry(ads_cik, "Moatable-like Inc", "10-K", f"{ads_cik}-1", _at(2015, 3, 1)),
        ],
        cover_pages=[
            CoverPage(
                notes_cik,
                f"{notes_cik}-2",
                _at(2021, 3, 1),
                (CoverListing("Common Stock, par value $0.50 per share", "HMC", "NYSE"),),
            ),
            CoverPage(
                notes_cik,
                f"{notes_cik}-3",
                datetime(2021, 11, 9, 17, 59, 52, tzinfo=UTC),
                (
                    CoverListing("Common Stock, par value $0.50 per share", "HMC", "NYSE"),
                    CoverListing(
                        "0.750% Medium-Term Notes, Series ADue November 25, 2026",
                        "HMC/26A",
                        "NYSE",
                    ),
                    CoverListing(
                        "0.750% Medium-Term Notes, Series ADue January 17, 2024",
                        "HMC/26A",
                        "NYSE",
                    ),
                    CoverListing(
                        "1.100% Medium-Term Notes, Series BDue October 1, 2025",
                        "HMC/25B",
                        "NYSE",
                    ),
                ),
            ),
            CoverPage(
                ads_cik, f"{ads_cik}-2", _at(2020, 3, 1), (CoverListing(ads_title, "RENN", "NYSE"),)
            ),
            CoverPage(
                ads_cik,
                f"{ads_cik}-3",
                _at(2023, 3, 31),
                (
                    CoverListing(class_a_title, "RENN", "NYSE"),
                    CoverListing(ads_title, "RENN", "NYSE"),
                ),
            ),
            CoverPage(
                ads_cik,
                f"{ads_cik}-4",
                datetime(2023, 8, 14, 20, 56, 14, tzinfo=UTC),
                (
                    CoverListing(class_a_title, "MTBL", "NYSE"),
                    CoverListing(ads_title, "MTBL", "NYSE"),
                ),
            ),
        ],
    )
    ingested_at = datetime(2023, 8, 15, tzinfo=UTC)
    master = build_master(source, Settings(_env_file=None), ingested_at=ingested_at)
    conn = _store()
    added = _add_rows(conn, "listings", master.listings, ingested_at=ingested_at, current=False)
    assert added == len(master.listings)
    rows = conn.execute(
        "SELECT security_id, ticker, exchange, valid_from, known_at, COUNT(*) AS n "
        "FROM listings GROUP BY 1, 2, 3, 4, 5 HAVING COUNT(*) > 1"
    ).fetchall()
    assert rows == []


def test_fact_class_uses_the_classification_known_at_acceptance(settings: Settings) -> None:
    # A class classified common only after the fact was accepted cannot take it.
    source = _filings()
    master = build_master(source, settings, ingested_at=NOW)
    classes = build_classifications(source, master, settings, ingested_at=NOW)
    early = _fact(ACME, "", 1, f"{ACME}-18-000009", _at(2018, 3, 1) - timedelta(days=1))
    rows, unmatched = fact_rows([early], master, classes, ingested_at=NOW)
    assert rows == () and unmatched == (early,)


def test_a_dry_run_whose_check_failures_raises_writes_no_run_row(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """A dry run never writes a run row, failed or not (#275 safety review)."""

    class Unhealthy(FixtureFilingSource):
        def check_failures(self) -> None:
            raise RuntimeError("too many failures")

    _run(settings, source="edgar")  # a real run first, so the store exists
    before = read("SELECT count(*) FROM ingestion_runs")
    result = _run(settings, filings=_filings(cls=Unhealthy), source="edgar", dry_run=True)
    assert result.runs[0].status == FAILED
    assert read("SELECT count(*) FROM ingestion_runs") == before


# --- #334: every SecretStr field is redacted from run messages ---------------


def _secret_fields() -> list[str]:
    from pydantic import SecretStr

    return sorted(
        name
        for name, info in Settings.model_fields.items()
        if "SecretStr" in str(info.annotation) or info.annotation is SecretStr
    )


def test_every_secret_field_is_redacted_from_run_messages() -> None:
    from tradepartner.ingest import _clean

    fields = _secret_fields()
    # The eight known today; a new SecretStr field joins this loop by itself.
    assert {
        "alpaca_api_key",
        "alpaca_api_secret",
        "alpaca_paper_api_key",
        "alpaca_paper_api_secret",
        "sec_edgar_user_agent",
        "alert_smtp_user",
        "alert_smtp_password",
        "alert_email_to",
    } <= set(fields)
    values = {name: f"value-of-{name}-7c1" for name in fields}
    settings = Settings(_env_file=None, **values)
    message = "; ".join(f"{name} leaked {value}" for name, value in values.items())
    cleaned = _clean(message, settings)
    for value in values.values():
        assert value not in cleaned
    assert cleaned.count("[redacted]") == len(values)


def _secret_offenders(model: type[Any]) -> list[str]:
    """Fields of `model` holding a secret that `config.secret_values` would
    miss: anything but a bare or Optional `SecretStr` at the top level, and any
    `SecretStr`/`SecretBytes` inside a nested model or container."""
    import types
    import typing

    from pydantic import BaseModel, SecretBytes, SecretStr

    def mentions_secret(annotation: object) -> bool:
        if annotation in (SecretStr, SecretBytes):
            return True
        return any(mentions_secret(arg) for arg in typing.get_args(annotation))

    def models_in(annotation: object) -> list[type[BaseModel]]:
        found = []
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            found.append(annotation)
        for arg in typing.get_args(annotation):
            found += models_in(arg)
        return found

    offenders = []
    for name, info in model.model_fields.items():
        annotation = info.annotation
        plain = annotation is SecretStr or (
            typing.get_origin(annotation) in (typing.Union, types.UnionType)
            and set(typing.get_args(annotation)) == {SecretStr, type(None)}
        )
        if mentions_secret(annotation) and not plain:
            offenders.append(name)
        seen: set[type[BaseModel]] = set()
        stack = models_in(annotation)
        while stack:
            sub_model = stack.pop()
            if sub_model in seen:
                continue
            seen.add(sub_model)
            for sub_name, sub in sub_model.model_fields.items():
                if mentions_secret(sub.annotation):
                    offenders.append(f"{name}.{sub_name}")
                stack += models_in(sub.annotation)
    return offenders


def test_secrets_live_only_in_top_level_secretstr_fields() -> None:
    """`config.secret_values` finds secrets among `Settings`' own fields by type;
    a secret nested in a sub-model, a container or `SecretBytes` would be missed,
    so this pins that none exists (#334 review), except the per-book paper pairs
    (ADR 0017 B.1, T153), which `secret_values` walks by name; that walk is pinned
    here too, so a second nested secret still fails this test."""
    assert sorted(_secret_offenders(Settings)) == [
        "alpaca_paper_books.api_key",
        "alpaca_paper_books.api_secret",
    ]
    settings = Settings(
        _env_file=None,
        alpaca_paper_books={"b": {"api_key": "pk-nested-1", "api_secret": "ps-nested-2"}},
    )
    assert {"pk-nested-1", "ps-nested-2"} <= set(secret_values(settings))


def test_the_secret_guard_flags_what_the_scrub_would_miss() -> None:
    from pydantic import BaseModel, SecretBytes, SecretStr

    class _Sub(BaseModel):
        token: SecretStr | None = None

    class _Probe(BaseModel):
        fine: SecretStr | None = None
        also_fine: SecretStr = SecretStr("x")
        listed: list[SecretStr] | None = None
        tupled: tuple[SecretStr, ...] = ()
        mapped: dict[str, SecretStr] = {}
        raw: SecretBytes | None = None
        nested: _Sub | None = None

    assert sorted(_secret_offenders(_Probe)) == [
        "listed",
        "mapped",
        "nested.token",
        "raw",
        "tupled",
    ]


# --- statement facts: first vintages (#660, T77b) ----------------------------

F1 = f"{ACME}-19-000101"  # FY2018 10-K
F2 = f"{ACME}-19-000102"  # a later filing carrying FY2018 as a comparative
F3 = f"{ACME}-19-000103"
UNSTAMPED = f"{ACME}-19-000199"  # no stamp record yet
AT1, AT2, AT3 = _at(2019, 3, 1), _at(2019, 5, 1), _at(2019, 6, 3)
FY18 = (date(2018, 1, 1), date(2018, 12, 31))
FY17 = (date(2017, 1, 1), date(2017, 12, 31))
_TAG = {
    "revenue": "us-gaap:Revenues",
    "revenue_financial": "us-gaap:RevenuesNetOfInterestExpense",
    "cost_of_revenue": "us-gaap:CostOfRevenue",
    "gross_profit": "us-gaap:GrossProfit",
    "total_assets": "us-gaap:Assets",
    "net_interest_income": "us-gaap:InterestIncomeExpenseNet",
    "noninterest_income": "us-gaap:NoninterestIncome",
}


def _sf(
    fact: str,
    value: float,
    accession: str,
    accepted_at: datetime | None,
    *,
    period: tuple[date | None, date] = FY18,
    filed: date | None = None,
    cik: str = ACME,
    unit: str = "USD",
    comparative: bool = False,
    tag: str | None = None,
) -> StatementFactRecord:
    """One statement record; `filed` defaults to the acceptance date."""
    if filed is None:
        assert accepted_at is not None, "an unstamped record needs its filed date"
        filed = accepted_at.date()
    return StatementFactRecord(
        cik=cik,
        fact_name=fact,
        xbrl_tag=_TAG[fact] if tag is None else tag,
        period_start=period[0],
        period_end=period[1],
        value=value,
        unit=unit,
        form="" if accepted_at is None else "10-K",
        accession=accession,
        accepted_at=accepted_at,
        filed=filed,
        comparative=comparative,
    )


def _rows(
    records: Sequence[StatementFactRecord],
    stored: dict[StatementKey, StatementVintage] | None = None,
    conflicts: set[ConflictKey] | None = None,
) -> tuple[dict[tuple[str, date], dict[str, Any]], StatementCounts]:
    rows, counts = statement_fact_rows(records, stored or {}, conflicts or set(), ingested_at=NOW)
    return {(r["fact_name"], r["period_end"]): r for r in rows}, counts


def _gp_key(period: tuple[date | None, date] = FY18) -> StatementKey:
    start, end = period
    return ("gross_profit", end, 0 if start is None else (end - start).days)


def test_first_vintage_is_kept_across_a_restating_filing() -> None:
    rows, counts = _rows(
        [
            _sf("revenue", 110, F2, AT2, comparative=True),  # restated a year later
            _sf("revenue", 100, F1, AT1),
            _sf("total_assets", 500, F1, AT1, period=(None, date(2018, 12, 31))),
            _sf("total_assets", 500, F2, AT2, period=(None, date(2018, 12, 31))),  # identical
        ]
    )
    revenue = rows[("revenue", FY18[1])]
    assert (revenue["value"], revenue["known_at"], revenue["filing_accession"]) == (100, AT1, F1)
    assert revenue["basis"] == "reported" and revenue["xbrl_tag"] == "us-gaap:Revenues"
    assessed = rows[("total_assets", FY18[1])]
    assert (assessed["period_start"], assessed["period_days"]) == (None, 0)
    assert (counts.added, counts.restated, counts.vintage_late) == (2, 1, 0)


def test_a_stored_key_skips_every_carrier_and_its_own_accession_silently() -> None:
    stored = {("revenue", FY18[1], 364): StatementVintage(AT1, 100.0, F1)}
    rows, counts = _rows([_sf("revenue", 100, F1, AT1), _sf("revenue", 120, F2, AT2)], stored)
    assert rows == {}
    assert (counts.restated, counts.vintage_late, counts.added) == (1, 0, 0)


@pytest.mark.parametrize(
    ("filed", "held"),
    [(date(2019, 2, 27), True), (AT1.date(), True), (date(2019, 3, 2), False)],
    ids=["earlier", "same-day tie", "later"],
)
def test_an_unstamped_carrier_filed_on_or_before_holds_the_key(filed: date, held: bool) -> None:
    records = [
        _sf("revenue", 100, F1, AT1),
        _sf("revenue", 90, UNSTAMPED, None, filed=filed),
        _sf("revenue", 100, F2, AT2, comparative=True),  # a later carrier stays held too
    ]
    rows, counts = _rows(records)
    assert (("revenue", FY18[1]) in rows) is not held
    assert counts.held == int(held)


def test_held_counts_an_entry_that_holds_only_a_later_carrier() -> None:
    records = [
        _sf("revenue", 100, F1, AT1),
        _sf("revenue", 90, UNSTAMPED, None, filed=AT1.date()),
        _sf("revenue", 95, f"{ACME}-19-000198", None, filed=date(2019, 4, 1)),
        _sf("revenue", 100, F2, AT2, comparative=True),
    ]
    _, counts = _rows(records)
    assert counts.held == 2


def test_once_stamped_the_earlier_carrier_is_the_vintage() -> None:
    stamped = _at(2019, 2, 27)
    rows, counts = _rows([_sf("revenue", 100, F1, AT1), _sf("revenue", 90, UNSTAMPED, stamped)])
    assert rows[("revenue", FY18[1])]["filing_accession"] == UNSTAMPED
    assert (counts.held, counts.restated) == (0, 1)


def test_a_record_accepted_before_its_stored_vintage_is_late_not_written() -> None:
    stored = {("revenue", FY18[1], 364): StatementVintage(AT2, 110.0, F2)}
    rows, counts = _rows([_sf("revenue", 100, F1, AT1)], stored)
    assert rows == {}
    assert (counts.vintage_late, counts.restated) == (1, 0)


def test_a_record_accepted_after_the_run_raises() -> None:
    with pytest.raises(ValueError, match="after ingested_at"):
        _rows([_sf("revenue", 100, F1, NOW + timedelta(seconds=1))])


def _components(
    accession: str, accepted_at: datetime, *, period: tuple[date | None, date] = FY18
) -> list[StatementFactRecord]:
    return [
        _sf("revenue", 100, accession, accepted_at, period=period),
        _sf("cost_of_revenue", 60, accession, accepted_at, period=period),
    ]


def test_one_accessions_components_derive_gross_profit_at_its_acceptance() -> None:
    """Also the case of a `GrossProfit` the parser skipped as non-USD or
    malformed: it reaches the ingest as no record, so the candidate stands."""
    rows, counts = _rows(
        [*_components(F1, AT1), *_components(F1, AT1, period=FY17)]  # FY17: a comparative
    )
    derived = rows[("gross_profit", FY18[1])]
    assert derived["value"] == 40
    assert (derived["known_at"], derived["filing_accession"], derived["basis"]) == (
        AT1,
        F1,
        "derived",
    )
    assert derived["xbrl_tag"] == "us-gaap:Revenues-us-gaap:CostOfRevenue"
    assert derived["comparative"] is False
    assert rows[("gross_profit", FY17[1])]["comparative"] is True
    assert counts.derived == 2


def test_derived_comparative_groups_leap_year_and_prior_year() -> None:
    current = (date(2016, 1, 1), date(2016, 12, 31))
    prior = (date(2015, 1, 1), date(2015, 12, 31))
    rows, _ = _rows([*_components(F1, AT1, period=current), *_components(F1, AT1, period=prior)])
    assert rows[("gross_profit", current[1])]["comparative"] is False
    assert rows[("gross_profit", prior[1])]["comparative"] is True


def test_components_from_two_accessions_derive_nothing() -> None:
    rows, counts = _rows(
        [_sf("revenue", 100, F1, AT1), _sf("cost_of_revenue", 60, F2, AT2, comparative=True)]
    )
    assert ("gross_profit", FY18[1]) not in rows and counts.derived == 0


def test_a_withheld_component_derives_nothing_from_either_filing() -> None:
    """F1's cost of revenue was withheld (a conflict: no record), so its
    vintage is F2's and neither filing holds both vintages."""
    rows, counts = _rows([_sf("revenue", 100, F1, AT1), *_components(F2, AT2)])
    assert rows[("cost_of_revenue", FY18[1])]["filing_accession"] == F2
    assert ("gross_profit", FY18[1]) not in rows and counts.derived == 0


def test_a_filed_gross_profit_in_the_first_carrier_is_reported_nothing_derived() -> None:
    rows, counts = _rows([*_components(F1, AT1), _sf("gross_profit", 41, F1, AT1)])
    assert rows[("gross_profit", FY18[1])]["basis"] == "reported"
    assert rows[("gross_profit", FY18[1])]["value"] == 41
    assert counts.derived == 0


def test_a_later_filed_gross_profit_is_restated_also_in_one_run() -> None:
    rows, counts = _rows(
        [*_components(F1, AT1), _sf("gross_profit", 45, F2, AT2, comparative=True)]
    )
    derived = rows[("gross_profit", FY18[1])]
    assert (derived["basis"], derived["known_at"], derived["value"]) == ("derived", AT1, 40)
    assert (counts.derived, counts.restated) == (1, 1)


def test_a_held_gross_profit_key_derives_nothing_and_counts_held_once() -> None:
    rows, counts = _rows(
        [
            *_components(F1, AT1),
            _sf("gross_profit", 41, UNSTAMPED, None, filed=AT1.date()),
            _sf("gross_profit", 41, F2, AT2, comparative=True),
        ]
    )
    assert ("gross_profit", FY18[1]) not in rows
    assert ("revenue", FY18[1]) in rows and ("cost_of_revenue", FY18[1]) in rows
    assert (counts.held, counts.derived) == (1, 0)


def test_a_conflict_withheld_gross_profit_derives_nothing_until_a_clean_filing() -> None:
    conflict = {(F1, "gross_profit", FY18[1], 364)}
    rows, counts = _rows(_components(F1, AT1), conflicts=conflict)
    assert ("gross_profit", FY18[1]) not in rows and counts.derived == 0

    later = _sf("gross_profit", 42, F2, AT2, comparative=True)
    rows, counts = _rows([*_components(F1, AT1), later], conflicts=conflict)
    vintage = rows[("gross_profit", FY18[1])]
    assert (vintage["basis"], vintage["filing_accession"], vintage["comparative"]) == (
        "reported",
        F2,
        True,
    )


def test_components_in_two_units_derive_nothing() -> None:
    rows, _ = _rows([_sf("revenue", 100, F1, AT1), _sf("cost_of_revenue", 60, F1, AT1, unit="EUR")])
    assert ("gross_profit", FY18[1]) not in rows


# --- financial-issuer revenue (#1556) ----------------------------------------


def _bank_components(
    accession: str, accepted_at: datetime, *, period: tuple[date | None, date] = FY18
) -> list[StatementFactRecord]:
    """A regional-bank-like filing's constituents: net interest income plus
    noninterest income, and no revenue tag."""
    return [
        _sf("net_interest_income", 40, accession, accepted_at, period=period),
        _sf("noninterest_income", 60, accession, accepted_at, period=period),
    ]


def test_financial_revenue_is_derived_from_one_filings_constituents() -> None:
    """#1556: a filing with no financial revenue tag but both constituents
    yields `revenue_financial = net interest income + noninterest income`, from
    that one filing and period, tagged with both source tags and known at its
    acceptance."""
    rows, counts = _rows(
        [
            *_bank_components(F1, AT1),
            _sf("total_assets", 900, F1, AT1, period=(None, FY18[1])),
        ]
    )
    revenue = rows[("revenue_financial", FY18[1])]
    assert revenue["value"] == 100
    assert (revenue["basis"], revenue["known_at"], revenue["filing_accession"]) == (
        "derived",
        AT1,
        F1,
    )
    assert revenue["xbrl_tag"] == "us-gaap:InterestIncomeExpenseNet+us-gaap:NoninterestIncome"
    assert (
        revenue["value"]
        == rows[("net_interest_income", FY18[1])]["value"]
        + rows[("noninterest_income", FY18[1])]["value"]
    )
    assert counts.derived == 1


def test_a_reported_financial_revenue_beats_the_sum() -> None:
    """A bank whose filing reports `RevenuesNetOfInterestExpense` keeps it,
    even when the constituents are also present (Goldman tags all three): the
    reported row is stored first and the derived candidate is skipped."""
    rows, counts = _rows([_sf("revenue_financial", 105, F1, AT1), *_bank_components(F1, AT1)])
    revenue = rows[("revenue_financial", FY18[1])]
    assert (revenue["value"], revenue["basis"], revenue["xbrl_tag"]) == (
        105,
        "reported",
        "us-gaap:RevenuesNetOfInterestExpense",
    )
    assert counts.derived == 0


def test_financial_constituents_split_across_filings_derive_no_revenue() -> None:
    """The sum is same-filing only: net interest income from one filing and
    noninterest income from another never mix."""
    rows, counts = _rows(
        [
            _sf("net_interest_income", 40, F1, AT1),
            _sf("noninterest_income", 60, F2, AT2, comparative=True),
        ]
    )
    assert ("revenue_financial", FY18[1]) not in rows
    assert counts.derived == 0


def test_financial_constituents_in_two_units_derive_no_revenue() -> None:
    rows, _ = _rows(
        [
            _sf("net_interest_income", 40, F1, AT1),
            _sf("noninterest_income", 60, F1, AT1, unit="EUR"),
        ]
    )
    assert ("revenue_financial", FY18[1]) not in rows


def test_a_financial_revenue_tag_never_feeds_gross_profit() -> None:
    """#1556: `RevenuesNetOfInterestExpense` is its own fact, never `revenue`,
    so a filing that reports it with a `cost_of_revenue` but no classic
    revenue derives no `gross_profit` (main stores none, spec "gross profit
    stays N/A for financials")."""
    rows = _payload_rows(
        {
            "RevenuesNetOfInterestExpense": [_cf_entry(ACC_10K, FY20, 100)],
            "CostOfRevenue": [_cf_entry(ACC_10K, FY20, 70)],
            "Assets": [_cf_entry(ACC_10K, "2020-12-31", 900)],
        }
    )
    assert rows["revenue_financial"]["value"] == 100
    assert "gross_profit" not in rows
    assert "revenue" not in rows


def test_financial_revenue_is_point_in_time() -> None:
    """#1556 regression (quant-auditor): the financial fact for FY20 comes from
    the AT1 filing and is unchanged when a later filing reports a classic
    `Revenues` for the same period (which it must not displace)."""
    only_at1 = _payload_rows(
        {
            "RevenuesNetOfInterestExpense": [_cf_entry(ACC_10K, FY20, 100)],
            "InterestIncomeExpenseNet": [_cf_entry(ACC_10K, FY20, 40)],
            "NoninterestIncome": [_cf_entry(ACC_10K, FY20, 60)],
        }
    )
    with_later = _payload_rows(
        {
            "RevenuesNetOfInterestExpense": [_cf_entry(ACC_10K, FY20, 100)],
            "InterestIncomeExpenseNet": [_cf_entry(ACC_10K, FY20, 40)],
            "NoninterestIncome": [_cf_entry(ACC_10K, FY20, 60)],
            "Revenues": [_cf_entry(ACC_LATER, FY20, 999)],
        },
        STAMPS_LATER,
    )
    assert only_at1["revenue_financial"]["value"] == 100
    assert with_later["revenue_financial"]["value"] == 100
    assert with_later["revenue_financial"]["filing_accession"] == ACC_10K
    assert with_later["revenue"]["value"] == 999


def test_a_later_revenue_tag_for_another_period_never_erases_the_sum() -> None:
    """#1556 regression (quant-auditor case (b)): the derived sum for F1's
    period is the same with or without a later filing that reports a classic
    `revenue` for a different period (truncation at AT1 changes nothing). A
    whole-history "this CIK reports revenue" gate on the sum fails this."""
    only_at1, _ = _rows([*_bank_components(F1, AT1)])
    with_later, _ = _rows(
        [*_bank_components(F1, AT1), _sf("revenue", 120, F2, AT2, period=FY17, comparative=True)]
    )
    assert only_at1[("revenue_financial", FY18[1])]["value"] == 100
    assert with_later[("revenue_financial", FY18[1])] == only_at1[("revenue_financial", FY18[1])]
    assert with_later[("revenue", FY17[1])]["value"] == 120


def test_a_two_run_store_keeps_gross_profit() -> None:
    """#1556 regression (quant-auditor): a store built run by run must match a
    one-pass build. Run 1 stores the derived `revenue_financial`; run 2 sees a
    later classic `revenue` and `cost_of_revenue` and must still derive the
    same `gross_profit` (50), not lose it to the financial fact."""
    run1, _ = _rows([*_bank_components(F1, AT1)])
    stored = {
        (row["fact_name"], row["period_end"], row["period_days"]): StatementVintage(
            row["known_at"], row["value"], row["filing_accession"]
        )
        for row in run1.values()
    }
    run2, _ = _rows(
        [
            *_bank_components(F1, AT1),
            _sf("revenue", 120, F2, AT2, comparative=True),
            _sf("cost_of_revenue", 70, F2, AT2, comparative=True),
        ],
        stored,
    )
    assert run2[("revenue", FY18[1])]["value"] == 120
    assert run2[("gross_profit", FY18[1])]["value"] == 50
    # The FY18 financial fact is unchanged: still run 1's, not re-emitted.
    fin = run1[("revenue_financial", FY18[1])]
    assert stored[("revenue_financial", fin["period_end"], fin["period_days"])].value == 100
    assert ("revenue_financial", FY18[1]) not in run2


#: The financial-revenue payload fixtures: companyfacts payloads parsed with
#: the real `edgar.statement_tags` config and run through the ingest's
#: first-vintage pass, as the adapter and `_ingest_filings` do.
_PAYLOAD_TAGS = Settings(_env_file=None).edgar.statement_tags
_PAYLOAD_FORMS = Settings(_env_file=None).edgar.statement_forms
_PAYLOAD_UNITS = Settings(_env_file=None).edgar.statement_units
ACC_10K = f"{ACME}-21-000001"
ACC_LATER = f"{ACME}-21-000002"
ACCEPTED = datetime(2021, 2, 26, 21, 30, tzinfo=UTC)
ACCEPTED_LATER = datetime(2021, 5, 1, 21, 30, tzinfo=UTC)
INGESTED = datetime(2021, 6, 1, 20, 0, tzinfo=UTC)
FY20 = ("2020-01-01", "2020-12-31")


@dataclass(frozen=True)
class _Stamp:
    form: str
    accepted_at: datetime


STAMPS = {ACC_10K: _Stamp("10-K", ACCEPTED)}
STAMPS_LATER = {
    ACC_10K: _Stamp("10-K", ACCEPTED),
    ACC_LATER: _Stamp("10-Q", ACCEPTED_LATER),
}


def _cf_entry(
    accn: str,
    period: tuple[str, str] | str,
    value: float,
    *,
    form: str = "10-K",
    filed: str = "2021-02-26",
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "val": value,
        "accn": accn,
        "fy": 2020,
        "fp": "FY",
        "form": form,
        "filed": filed,
    }
    if isinstance(period, tuple):
        row["start"], row["end"] = period
    else:
        row["end"] = period
    return row


def _payload_rows(
    facts: dict[str, list[dict[str, Any]]], stamps: dict[str, _Stamp] | None = None
) -> dict[str, Any]:
    payload = {
        "cik": int(ACME),
        "facts": {"us-gaap": {tag: {"units": {"USD": entries}} for tag, entries in facts.items()}},
    }
    parsed = parse_statement_facts(
        payload, _PAYLOAD_TAGS, _PAYLOAD_FORMS, _PAYLOAD_UNITS, STAMPS if stamps is None else stamps
    )
    rows, _ = statement_fact_rows(parsed.records, {}, set(), ingested_at=INGESTED)
    return {r["fact_name"]: r for r in rows}


def test_a_goldman_like_payload_reports_revenues_net_of_interest_expense() -> None:
    """Goldman tags `RevenuesNetOfInterestExpense`; the reported concept wins
    over the constituents it also tags."""
    rows = _payload_rows(
        {
            "RevenuesNetOfInterestExpense": [_cf_entry(ACC_10K, FY20, 105)],
            "InterestIncomeExpenseNet": [_cf_entry(ACC_10K, FY20, 40)],
            "NoninterestIncome": [_cf_entry(ACC_10K, FY20, 60)],
            "Assets": [_cf_entry(ACC_10K, "2020-12-31", 900)],
        }
    )
    assert rows["revenue_financial"]["value"] == 105
    assert (rows["revenue_financial"]["basis"], rows["revenue_financial"]["xbrl_tag"]) == (
        "reported",
        "us-gaap:RevenuesNetOfInterestExpense",
    )
    assert "revenue" not in rows


def test_a_regional_bank_like_payload_derives_revenue_from_its_constituents() -> None:
    """Regions, Valley National and BOK tag no revenue concept at all; the
    sum of net interest income and noninterest income is the revenue."""
    rows = _payload_rows(
        {
            "InterestIncomeExpenseNet": [_cf_entry(ACC_10K, FY20, 40)],
            "NoninterestIncome": [_cf_entry(ACC_10K, FY20, 60)],
            "Assets": [_cf_entry(ACC_10K, "2020-12-31", 900)],
        }
    )
    assert rows["revenue_financial"]["value"] == 100
    assert (rows["revenue_financial"]["basis"], rows["revenue_financial"]["xbrl_tag"]) == (
        "derived",
        "us-gaap:InterestIncomeExpenseNet+us-gaap:NoninterestIncome",
    )


def test_an_industrial_payload_keeps_its_reported_revenue() -> None:
    """The guard: an issuer tagging `us-gaap:Revenues` (and cost of revenue)
    is untouched — its `revenue` and `gross_profit` are main's, and it gains
    no financial fact."""
    rows = _payload_rows(
        {
            "Revenues": [_cf_entry(ACC_10K, FY20, 100)],
            "CostOfRevenue": [_cf_entry(ACC_10K, FY20, 60)],
            "Assets": [_cf_entry(ACC_10K, "2020-12-31", 900)],
        }
    )
    assert (rows["revenue"]["value"], rows["revenue"]["xbrl_tag"]) == (100, "us-gaap:Revenues")
    assert rows["gross_profit"]["value"] == 40
    assert "revenue_financial" not in rows
    assert "net_interest_income" not in rows and "noninterest_income" not in rows


# --- statement facts through the EDGAR chunk ---------------------------------


class _StatementSource(FixtureFilingSource):
    """A fixture source answering `statement_facts` as the adapter does:
    each read restores its CIK's conflicts onto `statement_conflict_keys`
    (#1566: the read replaces what that CIK listed, never the union of the
    run's reads), the adapter's counts as plain attributes, and every call
    logged."""

    def __init__(
        self,
        records: Sequence[StatementFactRecord],
        *,
        conflicts: Sequence[StatementConflict] = (),
        unstampable: int = 0,
        refreshed: Mapping[str, Sequence[StatementConflict]] | None = None,
    ) -> None:
        base = _filings()
        super().__init__(
            index=base._index,
            snapshot=base._snapshot,
            facts=base._facts,
            headers=base._headers,
            cover_pages=base._cover_pages,
            delistings=base._delistings,
            statement_facts=records,
        )
        self._conflicts = list(conflicts)
        # #1566: the same-run refresh -- the write phase's read answers a CIK from
        # the conflicts its refreshed cache carries (a moved stamp, a re-parse),
        # which may differ from what the fetch pass's read listed for it.
        self._refreshed = {cik: list(items) for cik, items in (refreshed or {}).items()}
        self._reads: dict[str, int] = {}
        self._listed: dict[str, tuple[StatementConflict, ...]] = {}
        self.statement_conflict_keys: list[StatementConflict] = []
        self.statement_conflicts = 0
        self.statement_unstampable = unstampable
        self.calls: list[str] = []

    def statement_facts(self, cik: str) -> list[StatementFactRecord]:
        self.calls.append(cik)
        self._reads[cik] = self._reads.get(cik, 0) + 1
        # every read lists only the read CIK's own conflicts, as the adapter's
        # parse of that CIK's payload does
        own = [c for c in self._conflicts if c.accession.startswith(f"{cik}-")]
        conflicts = self._refreshed[cik] if self._reads[cik] > 1 and cik in self._refreshed else own
        previous = self._listed.get(cik, ())
        self._listed[cik] = tuple(conflicts)
        if set(previous) != set(conflicts):
            # mirror the adapter's #1566 rebuild: the run's list comes from the
            # per-CIK map, so a key two CIKs list stays while either CIK carries it
            self.statement_conflict_keys = list(
                dict.fromkeys(key for keys in self._listed.values() for key in keys)
            )
        # the count follows each CIK's latest read, as the adapter's delta does
        self.statement_conflicts = sum(len(items) for items in self._listed.values())
        return super().statement_facts(cik)


def _switched(settings: Settings, on: bool = True) -> Settings:
    edgar = settings.edgar.model_copy(update={"statement_facts_enabled": on})
    return settings.model_copy(update={"edgar": edgar})


def _edgar(settings: Settings, source: FilingSource, **kwargs: Any) -> SourceRun:
    result = _run(settings, filings=source, source="edgar", **kwargs)  # type: ignore[arg-type]
    (run,) = result.runs
    assert run.status == OK, run.message
    return run


def _statement_rows(read: Callable[[str], list[tuple[Any, ...]]]) -> list[tuple[Any, ...]]:
    return read(
        "SELECT fact_name, period_end, value, filing_accession, basis, known_at "
        "FROM statement_facts ORDER BY fact_name, period_end"
    )


def test_ingest_keeps_the_first_vintage_and_a_rerun_adds_nothing(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    on = _switched(settings)
    source = _StatementSource(
        [_sf("revenue", 100, F1, AT1), _sf("revenue", 110, F2, AT2, comparative=True)]
    )
    first = _edgar(on, source)
    assert statement_counts(first.message) == {
        "added": 1,
        "held": 0,
        "vintage_late": 0,
        "restated": 1,
        "derived": 0,
        "unstampable": 0,
        "conflicts": 0,
    }
    assert _statement_rows(read) == [("revenue", FY18[1], 100, F1, "reported", AT1)]
    with duckdb.connect(on.store.path, read_only=True) as conn:
        for t in (AT1, AT2, NOW):
            frame = statement_facts_as_of(conn, t)
            assert frame["value"].to_list() == [100.0], t
        assert statement_facts_as_of(conn, AT1 - timedelta(microseconds=1)).is_empty()
    rows_before = _counts(read)
    again = _edgar(on, source)
    assert statement_counts(again.message)["added"] == 0
    assert _counts(read) == rows_before
    assert len(_statement_rows(read)) == 1


def test_known_at_is_the_acceptance_never_the_filed_date(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """No look-ahead: an after-hours filing (accepted 18:30 New York, `filed`
    the next day) is visible from the acceptance instant, not before."""
    accepted = datetime(2019, 3, 1, 23, 30, tzinfo=UTC)
    _edgar(
        _switched(settings),
        _StatementSource([_sf("revenue", 100, F1, accepted, filed=date(2019, 3, 4))]),
    )
    assert _statement_rows(read)[0][-1] == accepted
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        assert statement_facts_as_of(conn, accepted - timedelta(microseconds=1)).is_empty()
        assert len(statement_facts_as_of(conn, accepted)) == 1


def test_a_late_record_is_counted_and_the_rebuild_makes_it_the_vintage(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    on = _switched(settings)
    _edgar(on, _StatementSource([_sf("revenue", 110, F2, AT2)]))
    both = _StatementSource([_sf("revenue", 100, F1, AT1), _sf("revenue", 110, F2, AT2)])
    late = _edgar(on, both)
    assert statement_counts(late.message)["vintage_late"] == 1
    assert [r[3] for r in _statement_rows(read)] == [F2]

    rebuilt = _edgar(on, both, rebuild_statement_facts=True)
    counts = statement_counts(rebuilt.message)
    assert (counts["deleted"], counts["added"], counts["vintage_late"]) == (1, 1, 0)
    assert counts["restated"] == 1
    assert [r[3] for r in _statement_rows(read)] == [F1]


def test_an_unstampable_accession_holds_nothing_and_its_count_is_reported(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """The adapter drops a settled-unstampable accession's entries and counts
    them; nothing reaches the hold rule, so the stamped carrier is stored."""
    run = _edgar(
        _switched(settings), _StatementSource([_sf("revenue", 100, F1, AT1)], unstampable=3)
    )
    counts = statement_counts(run.message)
    assert (counts["unstampable"], counts["held"], counts["added"]) == (3, 0, 1)


def test_a_conflict_withheld_gross_profit_stays_empty_across_runs_until_clean(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """The second run's source restores the conflict list from its cache on
    every read, so the candidate stays withheld and no row is added."""
    on = _switched(settings)
    conflict = StatementConflict(F1, "gross_profit", *FY18, (40.0, 41.0))
    for _ in range(2):
        run = _edgar(on, _StatementSource(_components(F1, AT1), conflicts=[conflict]))
        assert statement_counts(run.message)["derived"] == 0
        assert [r[0] for r in _statement_rows(read)] == ["cost_of_revenue", "revenue"]
    clean = [*_components(F1, AT1), _sf("gross_profit", 41, F2, AT2, comparative=True)]
    _edgar(on, _StatementSource(clean, conflicts=[conflict]))
    gross = [r for r in _statement_rows(read) if r[0] == "gross_profit"]
    assert gross == [("gross_profit", FY18[1], 41, F2, "reported", AT2)]


def test_the_conflict_index_re_reads_a_restored_list() -> None:
    """#1566: a per-CIK read restores its CIK's entries by assigning a fresh list,
    so the index re-reads it. A shrink alone missed an equal-length restore, and
    the stale key went on withholding the derived gross profit of its accession."""
    source = _StatementSource([])
    first = StatementConflict(F1, "gross_profit", *FY18, (40.0, 41.0))
    second = StatementConflict(F2, "gross_profit", *FY18, (41.0, 42.0))
    third = StatementConflict(F3, "gross_profit", *FY18, (42.0, 43.0))

    def key(conflict: StatementConflict) -> ConflictKey:
        return (
            conflict.accession,
            conflict.fact_name,
            conflict.period_end,
            conflict.period_days,
        )

    source.statement_conflict_keys = [first, second]
    index = ingest_module._ConflictIndex(source)
    assert index.keys() == {key(first), key(second)}
    source.statement_conflict_keys = [first]  # the second CIK's read restored its entries
    assert index.keys() == {key(first)}
    # a fresh entry of the same length is the case a shrink alone missed
    source.statement_conflict_keys = [second, third]
    assert index.keys() == {key(second), key(third)}


def test_a_resolved_conflict_stops_suppressing_the_derived_gross_profit(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """#1566: after the same-run refresh (the write phase's read of each CIK) the
    keys the ingest uses are the final payload's conflicts. ACME's gross-profit
    conflict is resolved, so its derived row stands; DUAL's conflict moves to
    another period, so DUAL's derived row stands too -- a fetch-pass key the
    refresh resolved would withhold both."""
    on = _switched(settings)
    dual = f"{DUAL}-19-000201"
    source = _StatementSource(
        [
            *_components(F1, AT1),
            _sf("revenue", 100, dual, AT1, cik=DUAL),
            _sf("cost_of_revenue", 60, dual, AT1, cik=DUAL),
        ],
        conflicts=[
            StatementConflict(F1, "gross_profit", *FY18, (40.0, 41.0)),
            StatementConflict(dual, "gross_profit", *FY18, (40.0, 41.0)),
        ],
        refreshed={
            ACME: (),  # resolved by the write phase's read
            DUAL: [StatementConflict(dual, "gross_profit", *FY17, (40.0, 41.0))],
        },
    )
    run = _edgar(on, source)
    assert source.calls == [ACME, DUAL, ACME, DUAL]  # the fetch pass, then the write phase
    assert statement_counts(run.message)["derived"] == 2
    assert read(
        "SELECT fact_name, period_end, value, filing_accession, basis FROM statement_facts "
        "ORDER BY fact_name, filing_accession"
    ) == [
        ("cost_of_revenue", FY18[1], 60.0, F1, "reported"),
        ("cost_of_revenue", FY18[1], 60.0, dual, "reported"),
        ("gross_profit", FY18[1], 40.0, F1, "derived"),
        ("gross_profit", FY18[1], 40.0, dual, "derived"),
        ("revenue", FY18[1], 100.0, F1, "reported"),
        ("revenue", FY18[1], 100.0, dual, "reported"),
    ]


def test_switch_off_asks_nothing_and_adds_no_row(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    settings = _switched(settings, False)  # on by default since T78 (#1127)
    source = _StatementSource(_components(F1, AT1))
    run = _edgar(settings, source)
    assert source.calls == []
    assert "statement_" not in run.message
    assert read("SELECT count(*) FROM statement_facts") == [(0,)]
    with pytest.raises(ValueError, match="statement_facts_enabled"):
        _run(settings, filings=source, source="edgar", rebuild_statement_facts=True)
    assert read("SELECT count(*) FROM statement_facts") == [(0,)]


def test_each_cik_is_one_bulk_insert(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[str], list[tuple[Any, ...]]],
) -> None:
    inserts: list[set[str]] = []
    real = ingest_module.insert_statement_frame

    def counted(conn: duckdb.DuckDBPyConnection, frame: Any) -> None:
        inserts.append(set(frame.column("cik").to_pylist()))
        real(conn, frame)

    monkeypatch.setattr(ingest_module, "insert_statement_frame", counted)
    records = [
        *_components(F1, AT1),
        _sf("revenue", 7, f"{DUAL}-19-000101", AT1, cik=DUAL),
        _sf("total_assets", 9, f"{DUAL}-19-000101", AT1, cik=DUAL, period=(None, FY18[1])),
    ]
    _edgar(_switched(settings), _StatementSource(records))
    assert inserts == [{ACME}, {DUAL}]
    assert read("SELECT cik, count(*) FROM statement_facts GROUP BY cik ORDER BY cik") == [
        (ACME, 3),
        (DUAL, 2),
    ]


def test_a_frame_with_a_naive_timestamp_is_refused_before_the_insert(settings: Settings) -> None:
    row = _statement_row_for_test()
    with open_for_write(settings) as conn:
        init_schema(conn)
        with pytest.raises(TypeError, match="known_at must be tz-aware"):
            insert_statement_frame(
                conn, statement_frame([{**row, "known_at": AT1.replace(tzinfo=None)}])
            )
        assert conn.execute("SELECT count(*) FROM statement_facts").fetchone() == (0,)
        insert_statement_frame(conn, statement_frame([row]))
        assert conn.execute("SELECT count(*) FROM statement_facts").fetchone() == (1,)


def _statement_row_for_test() -> dict[str, Any]:
    rows, _ = statement_fact_rows([_sf("revenue", 100, F1, AT1)], {}, set(), ingested_at=NOW)
    return rows[0]


# --- statement facts: the fetch pass and the lock, over the EDGAR adapter ------


class _AdapterStatements(FixtureFilingSource):
    """The fixture master's answers, with `statement_facts` and its counts
    served by a real `EdgarFilingSource` over a fake transport; `calls`
    logs each CIK asked and whether the write phase was running."""

    def __init__(self, adapter: EdgarFilingSource) -> None:
        base = _filings()
        super().__init__(
            index=base._index,
            snapshot=base._snapshot,
            facts=base._facts,
            headers=base._headers,
            cover_pages=base._cover_pages,
            delistings=base._delistings,
        )
        self.adapter = adapter
        self.writing = False
        self.calls: list[tuple[str, bool]] = []

    def statement_facts(self, cik: str) -> list[StatementFactRecord]:
        self.calls.append((cik, self.writing))
        return self.adapter.statement_facts(cik)

    def __getattr__(self, name: str) -> Any:  # the adapter's plain statement_* attributes
        if name.startswith("statement_"):
            return getattr(self.adapter, name)
        raise AttributeError(name)


def _companyfacts_entry(accession: str, period: tuple[date, date] | date, value: float) -> Any:
    row: dict[str, Any] = {"accn": accession, "val": value, "fy": 2018, "fp": "FY"}
    row.update(form="10-K", filed="2019-03-01")
    if isinstance(period, tuple):
        row["start"], row["end"] = period[0].isoformat(), period[1].isoformat()
    else:
        row["end"] = period.isoformat()
    return row


def test_under_the_lock_each_cik_is_one_cache_read_and_the_proxy_holds_no_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    settings = Settings(
        _env_file=None,
        sec_edgar_user_agent="TradePartner test-agent test@example.com",
        store={"path": str(tmp_path / "store.duckdb"), "lock_retry_seconds": 1},
        edgar={"cache_dir": str(tmp_path / "cache"), "statement_facts_enabled": True},
    )
    settings = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"requests_per_second": 1e6})}
    )
    accession = f"{ACME}-19-000001"  # the fixture's cover-page 10-K
    body = {
        "cik": int(ACME),
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {"shares": [_companyfacts_entry(accession, date(2019, 2, 15), 5)]}
                }
            },
            "us-gaap": {
                "Revenues": {"units": {"USD": [_companyfacts_entry(accession, FY18, 100)]}},
                "CostOfRevenue": {"units": {"USD": [_companyfacts_entry(accession, FY18, 60)]}},
                "GrossProfit": {
                    "units": {
                        "USD": [  # a same-tag conflict for FY2017: withheld, listed
                            _companyfacts_entry(accession, FY17, 30),
                            _companyfacts_entry(accession, FY17, 31),
                        ]
                    }
                },
            },
        },
    }
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        assert str(request.url) == f"https://data.sec.gov/api/xbrl/companyfacts/CIK{ACME}.json"
        return httpx.Response(200, json=body)

    adapter = EdgarFilingSource(
        settings, client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    adapter._filing_index_ran = True
    adapter._fsn_ready = True
    adapter._fsn_loaded_periods = ("2099_01",)
    adapter._save_stamps(
        ACME, {accession: SubmissionRecord(accession, "10-K", "doc.htm", True, _at(2019, 3, 1))}
    )  # DUAL has no stamped filing: answered with no request, as `facts` is
    source = _AdapterStatements(adapter)
    recorded = _Recorded(source)
    _prefetch(recorded, settings, dry_run=False)
    assert source.calls == [(ACME, False), (DUAL, False)]
    assert not any(key[0] == "statement_facts" for key in recorded._answers)
    fetched = (adapter.requests, adapter.statement_conflicts, adapter.statement_none)
    assert fetched == (1, 1, 0)

    real = ingest_module._write_statement_facts

    def locked(*args: Any, **kwargs: Any) -> Any:
        source.writing = True
        return real(*args, **kwargs)

    monkeypatch.setattr(ingest_module, "_write_statement_facts", locked)
    with open_for_write(settings) as conn:
        init_schema(conn)
        _, message = _ingest_filings(conn, settings, recorded, lambda: NOW, "run-1")
    assert [cik for cik, writing in source.calls if writing] == [ACME, DUAL]
    assert (adapter.requests, adapter.statement_conflicts, adapter.statement_none) == fetched
    assert urls == [f"https://data.sec.gov/api/xbrl/companyfacts/CIK{ACME}.json"]
    assert not any(key[0] == "statement_facts" for key in recorded._answers)
    assert statement_counts(message)["derived"] == 1
    assert ("gross_profit", FY17[1], 0.0) not in [(r[0], r[1], r[2]) for r in _statement_rows(read)]
    assert [r[:3] for r in _statement_rows(read)] == [
        ("cost_of_revenue", FY18[1], 60),
        ("gross_profit", FY18[1], 40),
        ("revenue", FY18[1], 100),
    ]


# --- filing events (amendment 2026-10-09, #1358; plan T164e) ----------------

#: The fixture's three 8-K shapes (T164b), for ACME in 2019, before `NOW`: the
#: 16:05 New York `2.02,9.01` whose `filed` date is its session (the trap),
#: the 20:30 one (the lag case) and a `5.02` before the open.
EVENTS = (
    FilingEvent(
        ACME, f"{ACME}-19-000101", "8-K", "2.02,9.01", datetime(2019, 5, 1, 20, 5, tzinfo=UTC)
    ),
    FilingEvent(
        ACME, f"{ACME}-19-000102", "8-K", "2.02,9.01", datetime(2019, 5, 7, 0, 30, tzinfo=UTC)
    ),
    FilingEvent(ACME, f"{ACME}-19-000103", "8-K", "5.02", datetime(2019, 5, 13, 13, 0, tzinfo=UTC)),
)


class _EventSource(FixtureFilingSource):
    """`_filings()` with filing events, recording each `filing_events` call
    and exposing the adapter's three counts as plain attributes."""

    def __init__(self, events: Sequence[FilingEvent] = EVENTS) -> None:
        base = _filings()
        super().__init__(
            index=base._index,
            snapshot=base._snapshot,
            facts=base._facts,
            headers=base._headers,
            cover_pages=base._cover_pages,
            delistings=base._delistings,
            filing_events=events,
        )
        self.event_calls: list[str] = []
        self.filing_events_unstamped = 2
        self.filing_events_items_missing = 1
        self.filing_events_clock_suspect = 0

    def filing_events(self, cik: str) -> list[FilingEvent]:
        self.event_calls.append(cik)
        return super().filing_events(cik)


def _events_on(settings: Settings, on: bool = True) -> Settings:
    edgar = settings.edgar.model_copy(update={"filing_events_enabled": on})
    return settings.model_copy(update={"edgar": edgar})


def _event_rows(read: Callable[[str], list[tuple[Any, ...]]]) -> list[tuple[Any, ...]]:
    return read(
        "SELECT cik, accession, form, items, accepted_at, known_at FROM filing_events "
        "ORDER BY accepted_at"
    )


def test_the_fixture_run_stores_the_three_rows_at_their_acceptances(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    on = _events_on(settings)
    source = _EventSource()
    run = _edgar(on, source)
    assert _event_rows(read) == [
        (e.cik, e.accession, e.form, e.items, e.accepted_at, e.accepted_at) for e in EVENTS
    ]
    assert read("SELECT DISTINCT ingested_at, source, provenance FROM filing_events") == [
        (NOW, "edgar", "filing")
    ]
    assert filing_event_counts(run.message) == {
        "added": 3,
        "not_yet_known": 0,
        "unstamped": 2,
        "items_missing": 1,
        "clock_suspect": 0,
    }
    # The fetch pass asks every issuer CIK once, the write phase once more.
    assert source.event_calls == [ACME, DUAL, ACME, DUAL]


def test_an_events_rerun_adds_zero_rows(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    on = _events_on(settings)
    _edgar(on, _EventSource())
    before = _event_rows(read)
    again = _edgar(on, _EventSource())
    assert filing_event_counts(again.message)["added"] == 0
    assert _event_rows(read) == before


def test_events_switch_off_asks_nothing_and_adds_no_row(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """The default: the ingest never asks `filing_events`, so the adapter
    makes no request and no cache write for it, and no row is added."""
    assert settings.edgar.filing_events_enabled is False
    source = _EventSource()
    run = _edgar(settings, source)
    assert source.event_calls == []
    assert "filing_events_" not in run.message
    assert read("SELECT count(*) FROM filing_events") == [(0,)]
    with pytest.raises(ValueError, match="filing_events_enabled"):
        _run(settings, filings=source, source="edgar", rebuild_filing_events=True)
    assert source.event_calls == []
    assert read("SELECT count(*) FROM filing_events") == [(0,)]


def test_an_events_dry_run_writes_nothing(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    on = _events_on(settings)
    _run(on)  # the store and its other tables, with no events
    runs_before = read("SELECT count(*) FROM ingestion_runs")
    result = _run(on, filings=_EventSource(), source="edgar", dry_run=True)
    assert result.ok
    assert result.runs[0].message.startswith("dry run")
    assert read("SELECT count(*) FROM filing_events") == [(0,)]
    assert read("SELECT count(*) FROM ingestion_runs") == runs_before


def test_a_record_accepted_after_the_clock_is_skipped_and_counted(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """Never clamped, never fatal: no row until a run whose clock has passed it."""
    late = FilingEvent(ACME, f"{ACME}-19-000104", "8-K", "2.02", NOW + timedelta(hours=3))
    on = _events_on(settings)
    run = _edgar(on, _EventSource((*EVENTS, late)))
    assert filing_event_counts(run.message)["not_yet_known"] == 1
    assert late.accession not in [r[1] for r in _event_rows(read)]
    later = _run(
        on, filings=_EventSource((*EVENTS, late)), source="edgar", now=NOW + timedelta(days=1)
    )
    assert later.ok
    assert filing_event_counts(later.runs[0].message)["added"] == 1
    assert _event_rows(read)[-1][4:] == (late.accepted_at, late.accepted_at)


def test_a_form_outside_event_forms_is_never_a_row(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    amended = FilingEvent(
        ACME, f"{ACME}-19-000105", "8-K/A", "2.02", datetime(2019, 5, 2, 12, tzinfo=UTC)
    )
    on = _events_on(settings)
    edgar = on.edgar.model_copy(update={"event_forms": ["8-K"]})
    _edgar(on.model_copy(update={"edgar": edgar}), _EventSource((*EVENTS, amended)))
    assert [r[2] for r in _event_rows(read)] == ["8-K", "8-K", "8-K"]


def test_the_rebuild_deletes_and_reinserts_and_records_the_counts(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    on = _events_on(settings)
    _edgar(on, _EventSource(EVENTS[:2]))
    rebuilt = _edgar(on, _EventSource(EVENTS), rebuild_filing_events=True)
    counts = filing_event_counts(rebuilt.message)
    assert (counts["before"], counts["added"], counts["after"]) == (2, 3, 3)
    assert read("SELECT DISTINCT ingested_at FROM filing_events") == [(NOW,)]
    assert len(_event_rows(read)) == 3


def test_a_failed_rebuild_rolls_back_the_delete_with_the_chunk(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[str], list[tuple[Any, ...]]],
) -> None:
    """The delete and the re-insert are one transaction: a failure after the
    delete leaves every earlier row in place."""
    on = _events_on(settings)
    _edgar(on, _EventSource())
    before = _event_rows(read)

    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("insert failed")

    monkeypatch.setattr(ingest_module, "_insert_event_frame", broken)
    result = _run(on, filings=_EventSource(), source="edgar", rebuild_filing_events=True)
    assert result.runs[0].status == FAILED
    assert _event_rows(read) == before


def test_the_rebuild_needs_the_edgar_source(settings: Settings) -> None:
    with pytest.raises(ValueError, match="edgar source"):
        _run(_events_on(settings), source="alpaca", rebuild_filing_events=True)


# --- a rebuild replaces per CIK, never wiping a CIK whose read is empty (#2956) --

_DUAL_F1 = f"{DUAL}-19-000101"
_BOTH_STATEMENTS = (
    *_components(F1, AT1),
    _sf("revenue", 7, _DUAL_F1, AT1, cik=DUAL),
    _sf("total_assets", 9, _DUAL_F1, AT1, cik=DUAL, period=(None, FY18[1])),
)
_DUAL_EVENT = FilingEvent(DUAL, _DUAL_F1, "8-K", "2.02", datetime(2019, 5, 2, 20, 5, tzinfo=UTC))


def _all_statement_rows(read: Callable[[str], list[tuple[Any, ...]]]) -> list[tuple[Any, ...]]:
    return read("SELECT * FROM statement_facts ORDER BY ALL")


def _all_event_rows(read: Callable[[str], list[tuple[Any, ...]]]) -> list[tuple[Any, ...]]:
    return read("SELECT * FROM filing_events ORDER BY ALL")


def test_a_statement_rebuild_keeps_a_cik_whose_read_is_empty(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """#2956: DUAL's statement cache is missing on the rebuild's day, so its read
    is empty. Its stored rows stay, known_at and all, and it is counted; ACME,
    which reads rows, is replaced."""
    on = _switched(settings)
    _edgar(on, _StatementSource(_BOTH_STATEMENTS))
    dual_before = read(f"SELECT * FROM statement_facts WHERE cik = '{DUAL}' ORDER BY ALL")
    assert len(dual_before) == 2
    acme_only = [r for r in _BOTH_STATEMENTS if r.cik == ACME]
    rebuilt = _edgar(on, _StatementSource(acme_only), rebuild_statement_facts=True)
    counts = statement_counts(rebuilt.message)
    acme_rows = read(f"SELECT count(*) FROM statement_facts WHERE cik = '{ACME}'")[0][0]
    assert (counts["deleted"], counts["added"]) == (acme_rows, acme_rows)
    assert counts["rebuild_kept_empty_read"] == 1
    assert f"statement_rebuild_kept_empty_read: 1 (first: {DUAL})" in rebuilt.message
    assert read(f"SELECT * FROM statement_facts WHERE cik = '{DUAL}' ORDER BY ALL") == dual_before


def test_a_statement_rebuild_with_the_switch_off_refuses_and_keeps_every_row(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    on = _switched(settings)
    source = _StatementSource(_BOTH_STATEMENTS)
    _edgar(on, source)
    before = _all_statement_rows(read)
    assert before
    with pytest.raises(ValueError, match="statement_facts_enabled"):
        _run(
            _switched(settings, False), filings=source, source="edgar", rebuild_statement_facts=True
        )
    assert _all_statement_rows(read) == before


def test_a_statement_rebuild_of_ciks_that_read_rows_writes_todays_rows(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """Pinned: when every CIK reads rows, the rebuild's rows are exactly a fresh
    ingest's into an empty table (the old delete-all-then-insert), and
    `deleted` is every stored row."""
    on = _switched(settings)
    _edgar(on, _StatementSource([_sf("revenue", 110, F2, AT2), *_BOTH_STATEMENTS[2:]]))
    stored = read("SELECT count(*) FROM statement_facts")[0][0]
    late = [_sf("revenue", 100, F1, AT1), _sf("revenue", 110, F2, AT2), *_BOTH_STATEMENTS]
    rebuilt = _edgar(on, _StatementSource(late), rebuild_statement_facts=True)
    counts = statement_counts(rebuilt.message)
    assert counts["deleted"] == stored
    assert counts["rebuild_kept_empty_read"] == 0
    rows = _all_statement_rows(read)
    with open_for_write(on) as conn:
        conn.execute("DELETE FROM statement_facts")
    fresh = _edgar(on, _StatementSource(late))
    assert _all_statement_rows(read) == rows
    fresh_counts = statement_counts(fresh.message)
    for name in ("added", "held", "vintage_late", "restated", "derived"):
        assert counts[name] == fresh_counts[name], name


def test_an_events_rebuild_keeps_a_cik_whose_read_is_empty(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    on = _events_on(settings)
    _edgar(on, _EventSource((*EVENTS, _DUAL_EVENT)))
    dual_before = read(f"SELECT * FROM filing_events WHERE cik = '{DUAL}'")
    assert len(dual_before) == 1
    rebuilt = _edgar(on, _EventSource(EVENTS), rebuild_filing_events=True)
    counts = filing_event_counts(rebuilt.message)
    assert (counts["before"], counts["added"], counts["after"]) == (4, 3, 4)
    assert counts["rebuild_kept_empty_read"] == 1
    assert f"filing_events_rebuild_kept_empty_read: 1 (first: {DUAL})" in rebuilt.message
    assert read(f"SELECT * FROM filing_events WHERE cik = '{DUAL}'") == dual_before


def test_an_events_rebuild_with_the_switch_off_refuses_and_keeps_every_row(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    source = _EventSource((*EVENTS, _DUAL_EVENT))
    _edgar(_events_on(settings), source)
    before = _all_event_rows(read)
    assert len(before) == 4
    with pytest.raises(ValueError, match="filing_events_enabled"):
        _run(settings, filings=source, source="edgar", rebuild_filing_events=True)
    assert _all_event_rows(read) == before


def test_an_events_rebuild_of_ciks_that_read_rows_writes_todays_rows(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    on = _events_on(settings)
    _edgar(on, _EventSource((EVENTS[0], _DUAL_EVENT)))
    rebuilt = _edgar(on, _EventSource((*EVENTS, _DUAL_EVENT)), rebuild_filing_events=True)
    counts = filing_event_counts(rebuilt.message)
    assert (counts["before"], counts["added"], counts["after"]) == (2, 4, 4)
    assert counts["rebuild_kept_empty_read"] == 0
    rows = _all_event_rows(read)
    with open_for_write(on) as conn:
        conn.execute("DELETE FROM filing_events")
    _edgar(on, _EventSource((*EVENTS, _DUAL_EVENT)))
    assert _all_event_rows(read) == rows


# --- the store restamp from a stamps-repair manifest (#1382, T166b) ----------


def test_a_plain_ingest_of_a_moved_stamp_keeps_the_row_at_the_old_known_at(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """T166b's check before build: move one accession's stamp in the cache
    (ACME's cover page, four hours later) and run a plain ingest. The
    revision rule keeps the stored row (same values, earlier known_at), so
    the row stays at the old stamp and the restamp flag is needed."""
    old, new = _at(2019, 3, 1), _at(2019, 3, 1) + timedelta(hours=4)
    assert _run(settings, source="edgar").ok
    moved = _filings()
    moved_cover = [
        CoverPage(p.cik, p.accession, new if p.cik == ACME else p.accepted_at, p.listings)
        for p in moved.cover_pages(ACME)
    ]
    source = FixtureFilingSource(
        index=moved.filing_index(),
        snapshot=moved.companies_snapshot(),
        facts=[*moved.facts(ACME, list(FACT_NAMES)), *moved.facts(DUAL, list(FACT_NAMES))],
        headers=[*moved.filing_headers(ACME, ["10-K"]), *moved.filing_headers(DUAL, ["10-K"])],
        cover_pages=[*moved_cover, *moved.cover_pages(DUAL)],
    )
    later = NOW + timedelta(days=3)
    assert _run(settings, filings=source, now=later, source="edgar").ok
    stamps = {
        r[0] for r in read(f"SELECT l.known_at FROM listings l WHERE l.security_id = '{ACME}'")
    }
    assert old in stamps
    assert new not in stamps


def test_a_restamp_needs_the_edgar_source(settings: Settings) -> None:
    with pytest.raises(ValueError, match="restamp needs the edgar source"):
        _run(settings, source="all", restamp=[])


# --- The classification rebuild (#1541, plan T182) ---

_CLASS_SQL = (
    "SELECT security_id, sic, security_type, rule, known_at "
    "FROM classifications ORDER BY security_id, known_at, rule"
)


def _stale_acme_row(settings: Settings, known_at: datetime) -> None:
    """A stored classification an older rule set wrote for ACME at its
    first-knowable instant: `unclassifiable`, as `title_unrecognized` was."""
    with open_for_write(settings) as conn:
        conn.execute("DELETE FROM classifications WHERE security_id = ?", [ACME])
        insert_row(
            conn,
            "classifications",
            {
                "security_id": ACME,
                "sic": None,
                "security_type": "unclassifiable",
                "rule": "title_unrecognized",
                "known_at": known_at,
                "ingested_at": known_at,
                "source": "edgar",
                "provenance": "filing",
            },
        )


def _acme_first_known(read: Callable[[str], list[tuple[Any, ...]]]) -> datetime:
    return read(f"SELECT min(known_at) FROM securities WHERE security_id = '{ACME}'")[0][0]


def test_a_plain_reingest_keeps_a_stale_classification_and_the_rebuild_replaces_it(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """The reason for the flag: a re-derive adds at the run, so the as-of read
    before it still says `unclassifiable`; the rebuild restores the build's
    rows at their own `known_at`, never at the run."""
    assert _run(settings, source="edgar").ok
    built = read(_CLASS_SQL)
    first = _acme_first_known(read)
    _stale_acme_row(settings, first)
    later = NOW + timedelta(days=3)

    assert _run(settings, source="edgar", now=later).ok
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        stale = classifications_as_of(conn, first, [ACME])["security_type"].to_list()
    assert stale == ["unclassifiable"]  # forward-only without the rebuild

    stored = read("SELECT count(*) FROM classifications")[0][0]
    result = _run(settings, source="edgar", now=later, rebuild_classifications=True)
    (run,) = result.runs
    assert run.status == OK and f"classifications_deleted: {stored}" in run.message
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        fixed = classifications_as_of(conn, first, [ACME])["security_type"].to_list()
    assert fixed == ["common"]
    assert read(_CLASS_SQL) == built  # the build's rows, stamps unchanged
    assert read(
        f"SELECT count(*) FROM classifications WHERE known_at = TIMESTAMPTZ '{later.isoformat()}'"
    ) == [(0,)]


def test_a_rebuild_with_unchanged_rules_leaves_every_as_of_read_identical(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    assert _run(settings, source="edgar").ok
    before = read(_CLASS_SQL)
    assert before
    instants = sorted({r[4] for r in before} | {NOW})
    probes = [t + d for t in instants for d in (timedelta(microseconds=-1), timedelta(0))]
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        reads = [classifications_as_of(conn, t).drop("ingested_at").rows() for t in probes]
    assert _run(
        settings, source="edgar", now=NOW + timedelta(days=2), rebuild_classifications=True
    ).ok
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        assert [classifications_as_of(conn, t).drop("ingested_at").rows() for t in probes] == reads
    assert read(_CLASS_SQL) == before


def test_the_rebuild_leaves_the_classifications_of_ciks_it_does_not_cover(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    assert _run(settings, source="edgar").ok
    other = datetime(2019, 1, 2, tzinfo=UTC)
    with open_for_write(settings) as conn:
        insert_row(
            conn,
            "classifications",
            {
                "security_id": "0000555555",
                "sic": None,
                "security_type": "common",
                "rule": "common_default",
                "known_at": other,
                "ingested_at": other,
                "source": "edgar",
                "provenance": "filing",
            },
        )
    assert _run(settings, source="edgar", rebuild_classifications=True).ok
    assert read("SELECT count(*) FROM classifications WHERE security_id = '0000555555'") == [(1,)]


def test_a_dry_run_rebuild_deletes_nothing(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    assert _run(settings, source="edgar").ok
    _stale_acme_row(settings, _acme_first_known(read))
    stored = read(_CLASS_SQL)
    assert _run(settings, source="edgar", dry_run=True, rebuild_classifications=True).ok
    assert read(_CLASS_SQL) == stored


def test_the_classification_rebuild_needs_the_edgar_source(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    assert _run(settings, source="edgar").ok
    stored = read(_CLASS_SQL)
    with pytest.raises(ValueError, match="rebuild_classifications needs the edgar source"):
        _run(settings, source="alpaca", rebuild_classifications=True)
    assert read(_CLASS_SQL) == stored


def _plant_classification(settings: Settings, security_id: str, at: datetime) -> None:
    with open_for_write(settings) as conn:
        insert_row(
            conn,
            "classifications",
            {
                "security_id": security_id,
                "sic": None,
                "security_type": "common",
                "rule": "common_default",
                "known_at": at,
                "ingested_at": at,
                "source": "edgar",
                "provenance": "filing",
            },
        )


def test_the_rebuild_keeps_a_stored_security_the_build_does_not_derive(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """An owner-kept successor (#922) is a stored security of a covered CIK
    that the build no longer derives: nothing would write its rows back."""
    assert _run(settings, source="edgar").ok
    at = datetime(2019, 1, 2, tzinfo=UTC)
    successor = f"{ACME}@2018-01-01"
    with open_for_write(settings) as conn:
        insert_row(conn, "securities", {**_security("Old Acme", at, at), "security_id": successor})
    _plant_classification(settings, successor, at)
    assert _run(settings, source="edgar", rebuild_classifications=True).ok
    assert read(f"SELECT count(*) FROM classifications WHERE security_id = '{successor}'") == [(1,)]


class _QuarantinedAcme(FixtureFilingSource):
    """A fixture source that reports ACME's filings as quarantined this run."""

    def __init__(self, base: FixtureFilingSource) -> None:
        super().__init__(
            index=base._index,
            snapshot=base._snapshot,
            facts=base._facts,
            headers=base._headers,
            cover_pages=base._cover_pages,
            delistings=base._delistings,
        )
        self._quarantined_this_run = {e.accession for e in base._index if e.cik == ACME}


def test_the_rebuild_holds_a_cik_whose_filings_failed_this_run(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    assert _run(settings, source="edgar").ok
    _stale_acme_row(settings, _acme_first_known(read))
    stored = read(f"SELECT * FROM classifications WHERE security_id = '{ACME}'")
    assert stored
    result = _run(
        settings,
        filings=_QuarantinedAcme(_filings()),
        source="edgar",
        rebuild_classifications=True,
    )
    assert result.ok
    after = read(f"SELECT * FROM classifications WHERE security_id = '{ACME}'")
    assert all(row in after for row in stored)  # nothing deleted; the plain add may add


def test_recorded_source_keeps_the_partial_filename_ciks_after_the_freeze() -> None:
    class Partial(FixtureFilingSource):
        filename_incomplete_ciks = frozenset({"0000000993"})

    recorded = _Recorded(Partial())
    assert recorded.filename_listings("0000000993") == []
    assert recorded.filename_listings("0000000994") == []
    recorded.frozen = True
    assert recorded.filename_incomplete_ciks == {"0000000993"}


def test_actions_backfill_floor_dry_run_and_idempotent_month(
    fixture_store_path: Path,
) -> None:
    from alpaca.data.enums import CorporateActionsType

    from tradepartner.ingest import ingest_actions_backfill

    settings = Settings(_env_file=None, store={"path": str(fixture_store_path)})
    calls: list[tuple[tuple[CorporateActionsType, ...], date, date]] = []

    def scan(types: Sequence[CorporateActionsType], start: date, end: date) -> dict[str, Any]:
        calls.append((tuple(types), start, end))
        return {
            "spin_offs": [
                {
                    "source_symbol": "SPY",
                    "new_symbol": "MTUM",
                    "ex_date": "2020-06-15",
                    "process_date": "2020-06-16",
                    "source_rate": 4,
                    "new_rate": 1,
                }
            ],
            "name_changes": [
                {
                    "id": "rename-2020-1",
                    "old_symbol": "SPY",
                    "new_symbol": "SPYNEW",
                    "old_cusip": "OLD",
                    "new_cusip": "NEW",
                    "process_date": "2020-06-16",
                }
            ],
        }

    now = datetime(2020, 7, 2, 20, tzinfo=UTC)
    with pytest.raises(ValueError, match="2020-06-01"):
        ingest_actions_backfill(
            settings,
            since=date(2020, 5, 1),
            through=date(2020, 5, 31),
            clock=lambda: now,
            scan=scan,
        )
    assert calls == []
    with duckdb.connect(str(fixture_store_path)) as conn:
        before = conn.execute(
            "SELECT count(*) FROM corporate_actions WHERE action_type='spinoff'"
        ).fetchone()[0]
    dry = ingest_actions_backfill(
        settings,
        since=date(2020, 6, 1),
        through=date(2020, 6, 30),
        clock=lambda: now,
        scan=scan,
        dry_run=True,
    )
    assert dry.runs[0].rows_added == 2
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM corporate_actions WHERE action_type='spinoff'"
            ).fetchone()[0]
            == before
        )
        assert (
            conn.execute(
                "SELECT count(*) FROM symbol_changes WHERE source_action_id='rename-2020-1'"
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute("SELECT count(*) FROM ingestion_runs WHERE mode='actions'").fetchone()[0]
            == 0
        )
    first = ingest_actions_backfill(
        settings, since=date(2020, 6, 1), through=date(2020, 6, 30), clock=lambda: now, scan=scan
    )
    second = ingest_actions_backfill(
        settings, since=date(2020, 6, 1), through=date(2020, 6, 30), clock=lambda: now, scan=scan
    )
    assert first.runs[0].rows_added == 2 and second.runs[0].rows_added == 0
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM corporate_actions WHERE action_type='spinoff'"
            ).fetchone()[0]
            == before + 1
        )
        assert (
            conn.execute(
                "SELECT count(*) FROM ingestion_runs WHERE mode='actions' AND status='filled'"
            ).fetchone()[0]
            == 2
        )
        assert conn.execute(
            "SELECT security_id, old_symbol, new_symbol FROM symbol_changes "
            "WHERE source_action_id='rename-2020-1'"
        ).fetchall() == [("SEC_SPY", "SPY", "SPYNEW")]
    assert (
        calls
        == [
            (
                (
                    CorporateActionsType.SPIN_OFF,
                    CorporateActionsType.NAME_CHANGE,
                    CorporateActionsType.CASH_MERGER,
                    CorporateActionsType.STOCK_MERGER,
                    CorporateActionsType.STOCK_AND_CASH_MERGER,
                ),
                date(2020, 6, 1),
                date(2020, 6, 30),
            )
        ]
        * 3
    )


def test_actions_backfill_name_changes_only_asks_name_changes_from_their_floor(
    fixture_store_path: Path,
) -> None:
    """#3054: the pre-2020 name-change scan asks only name changes, from
    `alpaca.name_change_backfill_floor`; spin-offs and mergers keep their floor."""
    from alpaca.data.enums import CorporateActionsType

    from tradepartner.ingest import ingest_actions_backfill

    settings = Settings(_env_file=None, store={"path": str(fixture_store_path)})
    calls: list[tuple[CorporateActionsType, ...]] = []

    def scan(types: Sequence[CorporateActionsType], start: date, end: date) -> dict[str, Any]:
        calls.append(tuple(types))
        return {"name_changes": []}

    now = datetime(2020, 7, 2, 20, tzinfo=UTC)
    with pytest.raises(ValueError, match="2016-01-01"):
        ingest_actions_backfill(
            settings,
            since=date(2015, 12, 1),
            through=date(2015, 12, 31),
            clock=lambda: now,
            scan=scan,
            name_changes_only=True,
        )
    result = ingest_actions_backfill(
        settings,
        since=date(2019, 5, 1),
        through=date(2019, 5, 31),
        clock=lambda: now,
        scan=scan,
        dry_run=True,
        name_changes_only=True,
    )
    assert [run.status for run in result.runs] == ["filled"]
    assert calls == [(CorporateActionsType.NAME_CHANGE,)]
    with pytest.raises(ValueError, match="2020-06-01"):
        ingest_actions_backfill(
            settings,
            since=date(2019, 5, 1),
            through=date(2019, 5, 31),
            clock=lambda: now,
            scan=scan,
        )


def test_daily_fixture_stores_spinoff_and_symbol_change_once(
    fixture_store_path: Path,
) -> None:
    from tradepartner.adapters.fixture_prices import FixturePriceSource

    settings = Settings(_env_file=None, store={"path": str(fixture_store_path)})
    prices = FixturePriceSource(Path(__file__).parent / "fixtures" / "universe")
    with duckdb.connect(str(fixture_store_path)) as conn:
        conn.execute("DELETE FROM corporate_actions WHERE action_type = 'spinoff'")
        conn.execute("DELETE FROM symbol_changes")
    rename_at = datetime(2018, 11, 8, 22, tzinfo=UTC)
    spin_at = datetime(2018, 12, 14, 22, tzinfo=UTC)
    rename = _run(settings, prices=prices, now=rename_at, source="alpaca")
    spin = _run(settings, prices=prices, now=spin_at, source="alpaca")
    assert rename.ok and spin.ok, (rename.runs, spin.runs)
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert conn.execute("SELECT security_id, known_at FROM symbol_changes").fetchall() == [
            ("SEC_TICKCHANGE", datetime(2018, 11, 8, 21, tzinfo=UTC))
        ]
        assert conn.execute(
            "SELECT security_id, source_action_id, known_at FROM corporate_actions "
            "WHERE action_type = 'spinoff'"
        ).fetchall() == [
            ("SEC_SPLIT_PLAIN", "SEC_TICKCHANGE", datetime(2018, 12, 14, 21, tzinfo=UTC))
        ]
    again = _run(settings, prices=prices, now=spin_at, source="alpaca")
    assert again.ok
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM corporate_actions WHERE action_type = 'spinoff'"
            ).fetchone()[0]
            == 1
        )
        assert conn.execute("SELECT count(*) FROM symbol_changes").fetchone()[0] == 1


def test_daily_run_stores_a_name_change_processed_on_a_month_end(
    fixture_store_path: Path,
) -> None:
    """#1665 review: a rename processed on a month's last session is stamped
    at the next session's close, so the first run of the next month stores it."""
    from tradepartner.adapters.fixture_prices import FixturePriceSource
    from tradepartner.adapters.prices import SymbolChange, announcement_date_known_at

    month_end = date(2018, 11, 30)
    change = SymbolChange(
        "SEC_TICKCHANGE",
        "TCKB",
        "TCKC",
        "SYNTH-NEW",
        "SYNTH-NEWER",
        month_end,
        announcement_date_known_at(month_end),
        "alpaca",
        "month-end-rename",
    )

    class MonthEnd(FixturePriceSource):
        def symbol_changes(
            self, security_ids: Sequence[str], start: date, end: date
        ) -> list[SymbolChange]:
            found = super().symbol_changes(security_ids, start, end)
            return [*found, change] if start <= month_end <= end else found

    settings = Settings(_env_file=None, store={"path": str(fixture_store_path)})
    prices = MonthEnd(Path(__file__).parent / "fixtures" / "universe")
    on_the_day = _run(
        settings, prices=prices, now=datetime(2018, 11, 30, 22, tzinfo=UTC), source="alpaca"
    )
    next_month = _run(
        settings, prices=prices, now=datetime(2018, 12, 3, 22, tzinfo=UTC), source="alpaca"
    )
    assert on_the_day.ok and next_month.ok
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert conn.execute(
            "SELECT known_at FROM symbol_changes WHERE source_action_id = 'month-end-rename'"
        ).fetchall() == [(datetime(2018, 12, 3, 21, tzinfo=UTC),)]


def test_actions_backfill_writes_one_filled_run_per_process_month(
    fixture_store_path: Path,
) -> None:
    from tradepartner.backfill import _resume_from
    from tradepartner.ingest import ingest_actions_backfill

    settings = Settings(_env_file=None, store={"path": str(fixture_store_path)})
    scanned: list[tuple[date, date]] = []

    def scan(_types: Sequence[Any], first: date, last: date) -> dict[str, Any]:
        scanned.append((first, last))
        return {"spin_offs": [], "name_changes": []}

    result = ingest_actions_backfill(
        settings,
        since=date(2020, 6, 1),
        through=date(2020, 8, 17),
        clock=lambda: datetime(2020, 9, 1, 21, tzinfo=UTC),
        scan=scan,
    )
    assert result.ok and [run.status for run in result.runs] == ["filled"] * 3
    assert scanned == [
        (date(2020, 6, 1), date(2020, 6, 30)),
        (date(2020, 7, 1), date(2020, 7, 31)),
        (date(2020, 8, 1), date(2020, 8, 17)),
    ]
    assert _resume_from(settings, date(2020, 6, 1)) == date(2020, 6, 1)
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert (
            conn.execute(
                "SELECT mode, status, rows_added FROM ingestion_runs ORDER BY chunk_cursor"
            ).fetchall()
            == [("actions", "filled", 0)] * 3
        )


def test_actions_backfill_retries_unresolved_child_with_original_stamp(
    fixture_store_path: Path,
) -> None:
    from tradepartner.adapters.prices import announcement_date_known_at
    from tradepartner.ingest import ingest_actions_backfill

    settings = Settings(_env_file=None, store={"path": str(fixture_store_path)})
    payload = {
        "spin_offs": [
            {
                "source_symbol": "SPY",
                "new_symbol": "LATECHILD",
                "ex_date": "2020-06-15",
                "process_date": "2020-06-16",
                "source_rate": 4,
                "new_rate": 1,
            }
        ],
        "name_changes": [],
    }
    now = datetime(2020, 7, 2, 21, tzinfo=UTC)

    def scan(_types: Sequence[Any], _first: date, _last: date) -> dict[str, Any]:
        return payload

    def run() -> IngestResult:
        return ingest_actions_backfill(
            settings,
            since=date(2020, 6, 1),
            through=date(2020, 6, 30),
            clock=lambda: now,
            scan=scan,
        )

    first = run()
    assert first.ok and first.runs[0].rows_added == 0
    assert "actions_unresolved=1" in first.runs[0].message
    with duckdb.connect(str(fixture_store_path)) as conn:
        conn.execute(
            "INSERT INTO listings (security_id, ticker, exchange, class_title, "
            "valid_from, known_at, ingested_at, source, provenance) "
            "VALUES ('SEC_SPLIT_PLAIN', 'LATECHILD', 'NYSE', 'Common Stock', "
            "DATE '2020-06-15', TIMESTAMPTZ '2020-06-01 20:00:00+00', "
            "TIMESTAMPTZ '2020-06-01 20:00:00+00', 'fixture', 'snapshot_static')"
        )
    second = run()
    assert second.ok and second.runs[0].rows_added == 1
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert conn.execute(
            "SELECT security_id, source_action_id, known_at FROM corporate_actions "
            "WHERE action_type='spinoff' AND ex_date=DATE '2020-06-15'"
        ).fetchall() == [
            ("SEC_SPLIT_PLAIN", "SEC_SPY", announcement_date_known_at(date(2020, 6, 16)))
        ]


def test_actions_backfill_stores_a_known_distribution_behind_an_unknown_revision(
    fixture_store_path: Path,
) -> None:
    # #1673 (2): two distributions of one (child, parent) in one month are
    # revisions, not a malformed payload; a later one not yet knowable at
    # the run never hides the earlier one that is, and the next run revises.
    from tradepartner.adapters.prices import announcement_date_known_at
    from tradepartner.ingest import ingest_actions_backfill

    settings = Settings(_env_file=None, store={"path": str(fixture_store_path)})
    with duckdb.connect(str(fixture_store_path)) as conn:
        conn.execute(
            "INSERT INTO listings (security_id, ticker, exchange, class_title, "
            "valid_from, known_at, ingested_at, source, provenance) "
            "VALUES ('SEC_SPLIT_PLAIN', 'LATECHILD', 'NYSE', 'Common Stock', "
            "DATE '2020-06-15', TIMESTAMPTZ '2020-06-01 20:00:00+00', "
            "TIMESTAMPTZ '2020-06-01 20:00:00+00', 'fixture', 'snapshot_static')"
        )
    row = {"source_symbol": "SPY", "new_symbol": "LATECHILD", "source_rate": 4, "new_rate": 1}
    payload = {
        "spin_offs": [
            {**row, "ex_date": "2020-06-22", "process_date": "2020-06-29", "new_rate": 3},
            {**row, "ex_date": "2020-06-15", "process_date": "2020-06-16"},
        ],
        "name_changes": [],
    }

    def run(now: datetime) -> IngestResult:
        return ingest_actions_backfill(
            settings,
            since=date(2020, 6, 1),
            through=date(2020, 6, 30),
            clock=lambda: now,
            scan=lambda _types, _first, _last: payload,
        )

    query = (
        "SELECT ex_date, ratio_or_amount, known_at FROM corporate_actions "
        "WHERE action_type='spinoff' AND security_id='SEC_SPLIT_PLAIN' "
        "AND source_action_id='SEC_SPY' ORDER BY known_at"
    )
    first = run(datetime(2020, 6, 26, 21, tzinfo=UTC))
    assert first.ok and first.runs[0].rows_added == 1
    assert "actions_spinoff_revisions=1" in first.runs[0].message
    assert "actions_not_yet_known=1" in first.runs[0].message
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert [(d, r, k.astimezone(UTC)) for d, r, k in conn.execute(query).fetchall()] == [
            (date(2020, 6, 15), 0.25, announcement_date_known_at(date(2020, 6, 16)))
        ]
    later = datetime(2020, 7, 2, 21, tzinfo=UTC)
    second = run(later)
    assert second.ok and second.runs[0].rows_added == 1
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert [(d, r, k.astimezone(UTC)) for d, r, k in conn.execute(query).fetchall()] == [
            (date(2020, 6, 15), 0.25, announcement_date_known_at(date(2020, 6, 16))),
            (date(2020, 6, 22), 0.75, later),
        ]


def test_filename_form25_unmatched_counts_only_an_exchange_mismatch() -> None:
    # #1662: an unmatched Form 25 of a CIK with an earlier `filing_name` row
    # counts only when no such row is on its exchange; a warrant's, filed on
    # the common's own exchange, is no mismatch.
    from types import SimpleNamespace

    cik = "0000012345"
    master = SimpleNamespace(
        filename_enabled=True,
        filename_counts={},
        filename_form25_accessions=("A-1", "A-2"),
        listings=[
            {
                "security_id": cik,
                "provenance": "filing_name",
                "known_at": _at(2017, 3, 1),
                "exchange": "NYSE",
            }
        ],
    )

    def form25(accession: str, exchange: str) -> SimpleNamespace:
        return SimpleNamespace(
            cik=cik, accession=accession, accepted_at=_at(2018, 6, 1), exchange=exchange
        )

    delistings = SimpleNamespace(
        unmatched=(form25("A-1", "NYSE"), form25("A-2", "NASDAQ")), delistings=()
    )
    text = ingest_module._filename_counts(master, delistings, SimpleNamespace())  # type: ignore[arg-type]
    assert "filename_form25_unmatched: 1" in text


def test_filename_counts_name_the_conflicting_ciks() -> None:
    # #2929: a class conflict fails one CIK closed; the run message counts it
    # and names the first few CIKs, so the owner can look them up.
    from types import SimpleNamespace

    ciks = tuple(f"{n:010d}" for n in range(1, 8))
    master = SimpleNamespace(
        filename_enabled=True,
        filename_counts={"filename_conflicts": 7},
        filename_conflict_ciks=ciks,
        listings=[],
    )
    delistings = SimpleNamespace(unmatched=(), delistings=())
    text = ingest_module._filename_counts(master, delistings, SimpleNamespace())  # type: ignore[arg-type]
    assert "; filename_conflicts: 7" in text
    assert text.endswith(f"; filename_conflict_ciks: {', '.join(ciks[:5])} (+2)")
    quiet = SimpleNamespace(
        filename_enabled=True, filename_counts={}, filename_conflict_ciks=(), listings=[]
    )
    text = ingest_module._filename_counts(quiet, delistings, SimpleNamespace())  # type: ignore[arg-type]
    assert "; filename_conflicts: 0" in text
    assert "filename_conflict_ciks" not in text


def test_a_filename_fetch_failed_cik_is_not_judged() -> None:
    # #2932 (quant-auditor): a CIK failed closed on a filename fetch has no
    # answer, so the master check and `master-retract` must not judge it.
    from types import SimpleNamespace

    source = SimpleNamespace(filename_fetch_failed_ciks={"0000320193": "HTTPStatusError: 503"})
    unjudged = ingest_module._unjudged_ciks(source)  # type: ignore[arg-type]
    assert unjudged.ciks == frozenset({"0000320193"})


def test_filename_counts_name_the_fetch_failed_ciks() -> None:
    # #2932: a CIK whose filename fetch failed past the retries is failed
    # closed; the run message counts it and names the first few CIKs.
    from types import SimpleNamespace

    ciks = {f"{n:010d}": "HTTPStatusError: 503" for n in range(1, 8)}
    master = SimpleNamespace(
        filename_enabled=True, filename_counts={}, filename_conflict_ciks=(), listings=[]
    )
    delistings = SimpleNamespace(unmatched=(), delistings=())
    source = SimpleNamespace(filename_fetch_failed_ciks=ciks)
    text = ingest_module._filename_counts(master, delistings, source)  # type: ignore[arg-type]
    shown = ", ".join(list(ciks)[:5])
    assert f"; filename fetch incomplete: 7 ({shown}, +2)" in text
    clean = ingest_module._filename_counts(master, delistings, SimpleNamespace())  # type: ignore[arg-type]
    assert "filename fetch incomplete" not in clean


# --- the borrow-status snapshot (#1506, T171c; ADR 0021) --------------------
#
# Payloads are constructed in Alpaca's raw shape (`id`, `class`,
# `borrow_status`); the request is a fake `assets` callable. Every borrow
# settings object points `borrow.raw_dir` at the test's own directory (or
# empties it), so no test writes the project's `data/alpaca_assets`.


def _borrow(settings: Settings, tmp_path: Path, **borrow: Any) -> Settings:
    """`settings` with `borrow.*` overridden and the raw keep under `tmp_path`."""
    values = {"raw_dir": str(tmp_path / "raw"), **borrow}
    return settings.model_copy(update={"borrow": BorrowConfig(**values)})


def _asset(
    number: int,
    symbol: str,
    *,
    asset_class: str = "us_equity",
    status: str = "active",
    shortable: bool = True,
    etb: bool = True,
    borrow_status: str | None = "easy_to_borrow",
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": f"00000000-0000-4000-8000-{number:012d}",
        "class": asset_class,
        "symbol": symbol,
        "exchange": "NYSE",
        "status": status,
        "tradable": True,
        "marginable": True,
        "shortable": shortable,
        "easy_to_borrow": etb,
        "fractionable": True,
        "name": f"{symbol} Inc",
    }
    if borrow_status is not None:
        entry["borrow_status"] = borrow_status
    return entry


def _aid(number: int) -> str:
    return f"00000000-0000-4000-8000-{number:012d}"


class _Tick:
    """A strictly increasing fake clock: each reading one second later."""

    def __init__(self, start: datetime = NOW) -> None:
        self.now = start
        self.readings: list[datetime] = []

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        self.readings.append(self.now)
        return self.now


@dataclass
class _Assets:
    """The fake request: reads `clock` before and after the "call", like
    `alpaca_raw.assets_all`, and serves `payloads` in turn (the last one
    again once they run out); `fail` raises instead, `reverse` returns the
    finish reading before the start one, `future` adds that much to the
    finish reading (a fetch time after the run's clock)."""

    clock: Callable[[], datetime]
    payloads: list[list[dict[str, Any]]]
    fail: Exception | None = None
    reverse: bool = False
    future: timedelta | None = None
    on_call: Callable[[], None] | None = None
    calls: int = 0
    finished: list[datetime] = field(default_factory=list)

    def __call__(self) -> AssetsFetch:
        started = self.clock()
        self.calls += 1
        if self.on_call is not None:
            self.on_call()
        if self.fail is not None:
            raise self.fail
        payload = self.payloads[min(self.calls, len(self.payloads)) - 1]
        finished = self.clock()
        if self.future is not None:
            finished += self.future
        self.finished.append(finished)
        if self.reverse:
            return AssetsFetch(payload, finished, started)
        return AssetsFetch(payload, started, finished)


def _init_store(settings: Settings) -> None:
    """The store with its schema and nothing else, as the owner's exists."""
    with open_for_write(settings) as conn:
        init_schema(conn)


def _borrow_rows(read: Callable[[str], list[tuple[Any, ...]]]) -> list[tuple[Any, ...]]:
    return read(
        "SELECT asset_id, symbol, easy_to_borrow, borrow_status, present, known_at "
        "FROM borrow_status ORDER BY known_at, asset_id"
    )


def _assets_runs(read: Callable[[str], list[tuple[Any, ...]]]) -> list[tuple[Any, ...]]:
    return read(
        "SELECT status, mode, rows_added, chunk_cursor, message FROM ingestion_runs "
        f"WHERE source = '{ASSETS_SOURCE}' ORDER BY chunk_cursor, started_at"
    )


#: Snapshot one: unchanged, flips, vanishes, renamed, vanishes and returns;
#: one crypto asset, counted and not stored.
_SNAP_1 = [
    _asset(1, "UNCH"),
    _asset(2, "FLIP"),
    _asset(3, "GONE"),
    _asset(5, "OLDN"),
    _asset(6, "BACK"),
    _asset(9, "BTC/USD", asset_class="crypto"),
]
#: Snapshot two: FLIP goes hard to borrow, GONE and BACK vanish, NEWB is
#: new, OLDN is renamed NEWN under the same id.
_SNAP_2 = [
    _asset(1, "UNCH"),
    _asset(2, "FLIP", etb=False, borrow_status="hard_to_borrow"),
    _asset(4, "NEWB"),
    _asset(5, "NEWN"),
    _asset(9, "BTC/USD", asset_class="crypto"),
]
#: Snapshot three: BACK returns with its old values.
_SNAP_3 = [*_SNAP_2, _asset(6, "BACK")]


def test_borrow_switch_off_makes_no_request_and_no_write_under_source_all(
    settings: Settings, tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """`borrow.enabled` is off by default: `--source all` asks nothing and
    writes nothing for the snapshot, so the nightly ingest is unchanged."""
    assert settings.borrow.enabled is False
    off = _borrow(settings, tmp_path)  # the default switch, the keep in tmp
    fake = _Assets(clock=lambda: NOW, payloads=[_SNAP_1])
    result = _run(off, source="all", assets=fake)
    assert result.ok
    assert [run.source for run in result.runs] == ["edgar", "alpaca"]
    assert fake.calls == 0
    assert _assets_runs(read) == []
    assert read("SELECT count(*) FROM borrow_status") == [(0,)]
    assert not (tmp_path / "raw").exists()


def test_borrow_enabled_runs_last_after_every_other_source_has_committed(
    settings: Settings, tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """On, the snapshot runs after `edgar`, `alpaca` and `fred`, each already
    committed when its request is made."""
    on = _borrow(settings, tmp_path, enabled=True)
    old = RateObservation("DTB3", date(2019, 6, 26), 0.1, date(2019, 6, 26))
    new = RateObservation("DTB3", date(2019, 6, 27), 0.2, date(2019, 6, 27))
    ingest_module.ingest_rates(
        on,
        FixtureRateSource([old]),
        since=old.observation_date,
        clock=lambda: datetime(2019, 6, 28, 22, tzinfo=UTC),
    )
    seen: list[list[tuple[Any, ...]]] = []

    def committed() -> None:
        seen.append(read("SELECT source, status FROM ingestion_runs ORDER BY source"))

    fake = _Assets(clock=lambda: NOW, payloads=[_SNAP_1], on_call=committed)
    result = _run(on, source="all", assets=fake, rates=FixtureRateSource([new]))
    assert result.ok, result.runs
    assert [run.source for run in result.runs] == ["edgar", "alpaca", "fred", ASSETS_SOURCE]
    assert fake.calls == 1
    assert seen == [[("alpaca", OK), ("edgar", OK), ("fred", OK), ("fred", OK)]]
    assert read("SELECT count(*) FROM borrow_status") == [(5,)]


def test_borrow_failed_request_writes_only_its_failed_run_row(
    settings: Settings, tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """A failed assets request costs no bars: the earlier chunks stand, the
    snapshot writes only its failed run row and the run exits non-zero."""
    on = _borrow(settings, tmp_path, enabled=True)
    fake = _Assets(clock=lambda: NOW, payloads=[], fail=RuntimeError("assets 503"))
    result = _run(on, source="all", assets=fake)
    assert [(r.source, r.status) for r in result.runs] == [
        ("edgar", OK),
        ("alpaca", OK),
        (ASSETS_SOURCE, FAILED),
    ]
    assert result.exit_code == 1
    assert "assets 503" in result.runs[-1].message
    assert _counts(read)["prices_daily"] > 0
    assert read("SELECT count(*) FROM borrow_status") == [(0,)]
    assert [row[:3] for row in _assets_runs(read)] == [(FAILED, "session", 0)]
    assert not (tmp_path / "raw").exists()


def test_borrow_snapshot_stamps_known_at_after_the_call_and_ingested_at_after_it(
    settings: Settings, tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """Under a strictly increasing clock, `known_at` is the reading taken
    after the response and `ingested_at` a later reading; the run row's
    cursor is the fetch time and its message the counts."""
    tick = _Tick()
    fake = _Assets(clock=tick, payloads=[_SNAP_1])
    result = ingest_session(
        _borrow(settings, tmp_path),
        prices=_Prices(),
        filings=_filings(),
        source=ASSETS_SOURCE,
        clock=tick,
        assets=fake,
    )
    assert result.ok, result.runs
    (finished,) = fake.finished
    stamps = read("SELECT DISTINCT known_at, ingested_at, source, provenance FROM borrow_status")
    assert len(stamps) == 1
    known_at, ingested_at, source, provenance = stamps[0]
    assert known_at == finished
    assert ingested_at > known_at
    assert tick.readings.index(ingested_at) > tick.readings.index(finished)
    assert (source, provenance) == ("alpaca", "snapshot")
    ((status, mode, rows, cursor, message),) = _assets_runs(read)
    assert (status, mode, rows) == (OK, "session", 5)
    assert datetime.fromisoformat(cursor) == finished
    assert message == (
        "borrow_assets=6; borrow_us_equity=5; borrow_new=5; borrow_changed=0; "
        "borrow_vanished=0; borrow_other_class=1"
    )


def test_borrow_snapshots_write_the_diff_rows(
    settings: Settings, tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """Three snapshots write one row per new, changed, vanished or returned
    asset and none for an unchanged one; every snapshot writes its run row."""
    tick = _Tick()
    fake = _Assets(clock=tick, payloads=[_SNAP_1, _SNAP_2, _SNAP_3, _SNAP_3])
    loose = _borrow(settings, tmp_path, max_vanished_share=0.5)  # two of five vanish
    for _ in range(4):
        assert ingest_module.ingest_assets(loose, fake, clock=tick).ok
    first, second, third, fourth = fake.finished
    assert _borrow_rows(read) == [
        (_aid(1), "UNCH", True, "easy_to_borrow", True, first),
        (_aid(2), "FLIP", True, "easy_to_borrow", True, first),
        (_aid(3), "GONE", True, "easy_to_borrow", True, first),
        (_aid(5), "OLDN", True, "easy_to_borrow", True, first),
        (_aid(6), "BACK", True, "easy_to_borrow", True, first),
        (_aid(2), "FLIP", False, "hard_to_borrow", True, second),
        (_aid(3), "GONE", True, "easy_to_borrow", False, second),
        (_aid(4), "NEWB", True, "easy_to_borrow", True, second),
        (_aid(5), "NEWN", True, "easy_to_borrow", True, second),
        (_aid(6), "BACK", True, "easy_to_borrow", False, second),
        (_aid(6), "BACK", True, "easy_to_borrow", True, third),
    ]
    runs = _assets_runs(read)
    assert [(r[0], r[2]) for r in runs] == [(OK, 5), (OK, 5), (OK, 1), (OK, 0)]
    assert [datetime.fromisoformat(r[3]) for r in runs] == [first, second, third, fourth]
    assert "borrow_new=1; borrow_changed=2; borrow_vanished=2" in runs[1][4]
    assert "borrow_new=0; borrow_changed=1; borrow_vanished=0" in runs[2][4]


def test_borrow_dry_run_writes_nothing(
    settings: Settings, tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    _init_store(settings)
    fake = _Assets(clock=_Tick(), payloads=[_SNAP_1])
    result = ingest_module.ingest_assets(
        _borrow(settings, tmp_path), fake, clock=_Tick(), dry_run=True
    )
    assert result.ok
    (run,) = result.runs
    assert run.rows_added == 5
    assert run.message.startswith("dry run: borrow_assets=6")
    assert read("SELECT count(*) FROM borrow_status") == [(0,)]
    assert read("SELECT count(*) FROM ingestion_runs") == [(0,)]
    assert not (tmp_path / "raw").exists()


def test_borrow_vanished_share_guard_refuses_with_a_failed_run_row(
    settings: Settings, tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """Two of forty vanished (0.05) is a snapshot; three (0.075) is a
    truncated list: refused, only its failed run row written."""
    forty = [_asset(n, f"S{n}") for n in range(1, 41)]
    tick = _Tick()
    fake = _Assets(clock=tick, payloads=[forty, forty[2:], forty[5:]])
    guarded = _borrow(settings, tmp_path)
    assert ingest_module.ingest_assets(guarded, fake, clock=tick).ok
    assert ingest_module.ingest_assets(guarded, fake, clock=tick).ok
    before = _borrow_rows(read)
    assert len(before) == 42
    refused = ingest_module.ingest_assets(guarded, fake, clock=tick)
    assert refused.exit_code == 1
    assert refused.runs[0].status == FAILED
    assert "TruncatedSnapshotError" in refused.runs[0].message
    assert _borrow_rows(read) == before
    assert [r[0] for r in _assets_runs(read)] == [OK, OK, FAILED]


@pytest.mark.parametrize(
    ("reverse", "future", "why"),
    [
        (True, None, "is before fetch_started_utc"),
        (False, timedelta(hours=1), "not yet known"),
    ],
)
def test_borrow_snapshot_with_unusable_clocks_is_refused(
    settings: Settings,
    tmp_path: Path,
    read: Callable[[str], list[tuple[Any, ...]]],
    reverse: bool,
    future: timedelta | None,
    why: str,
) -> None:
    """A finish reading before the start one, or a fetch time after the
    run's clock, is refused with a failed run row, never clamped."""
    tick = _Tick()
    fake = _Assets(clock=tick, payloads=[_SNAP_1], reverse=reverse, future=future)
    result = ingest_module.ingest_assets(_borrow(settings, tmp_path), fake, clock=tick)
    assert result.runs[0].status == FAILED
    assert "SnapshotClockError" in result.runs[0].message and why in result.runs[0].message
    assert read("SELECT count(*) FROM borrow_status") == [(0,)]
    assert [r[0] for r in _assets_runs(read)] == [FAILED]


def test_borrow_raw_keep_writes_the_recorders_file_and_an_empty_dir_writes_none(
    settings: Settings, tmp_path: Path
) -> None:
    """The daily payload is kept in the recorder's file shape under
    `borrow.raw_dir`, which `--import-dir` reads back; empty keeps nothing."""
    tick = _Tick()
    fake = _Assets(clock=tick, payloads=[_SNAP_1])
    assert ingest_module.ingest_assets(_borrow(settings, tmp_path), fake, clock=tick).ok
    (kept,) = (tmp_path / "raw").iterdir()
    (finished,) = fake.finished
    assert kept.name == f"assets-{finished:%Y%m%dT%H%M%SZ}.json.gz"
    with gzip.open(kept, "rt", encoding="utf-8") as handle:
        document = json.load(handle)
    assert set(document) == {"fetch_started_utc", "fetch_finished_utc", "endpoint", "assets"}
    assert datetime.fromisoformat(document["fetch_finished_utc"]) == finished
    assert document["endpoint"] == "paper GET /v2/assets"
    assert document["assets"] == _SNAP_1
    other = Settings(
        _env_file=None,
        store={"path": str(tmp_path / "other.duckdb"), "lock_retry_seconds": 1},
    )
    imported = ingest_module.import_assets(
        _borrow(other, tmp_path / "unused"), tmp_path / "raw", clock=_Tick(finished)
    )
    assert imported.ok and [run.rows_added for run in imported.runs] == [5]

    off = _borrow(settings, tmp_path, raw_dir="")
    assert ingest_module.ingest_assets(off, _Assets(clock=tick, payloads=[_SNAP_1]), clock=tick).ok
    assert len(list((tmp_path / "raw").iterdir())) == 1


def _record(
    directory: Path,
    name: str,
    finished: datetime,
    assets: list[dict[str, Any]],
    *,
    started: datetime | None = None,
    endpoint: str = "paper GET /v2/assets",
) -> Path:
    """One file in the scratch recorder's shape (`snap.py`)."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    with gzip.open(path, "wt") as handle:
        json.dump(
            {
                "fetch_started_utc": (started or finished - timedelta(seconds=2)).isoformat(),
                "fetch_finished_utc": finished.isoformat(),
                "endpoint": endpoint,
                "assets": assets,
            },
            handle,
        )
    return path


#: Three recorder fetches, a day apart, before the import's clock.
_REC = (
    datetime(2026, 10, 11, 8, 9, 54, tzinfo=UTC),
    datetime(2026, 10, 12, 8, 10, 2, tzinfo=UTC),
    datetime(2026, 10, 13, 8, 9, 58, tzinfo=UTC),
)
_IMPORT_NOW = datetime(2026, 10, 13, 22, 0, tzinfo=UTC)


def _three_files(directory: Path) -> None:
    """The three snapshots, named so name order is the reverse of fetch
    order: the import must sort by `fetch_finished_utc`."""
    _record(directory, "assets-c.json.gz", _REC[0], _SNAP_1)
    _record(directory, "assets-b.json.gz", _REC[1], _SNAP_2)
    _record(directory, "assets-a.json.gz", _REC[2], _SNAP_3)


def test_import_applies_files_in_fetch_order_and_a_rerun_adds_nothing(
    settings: Settings, tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    loose = _borrow(settings, tmp_path, max_vanished_share=0.5)
    _three_files(tmp_path / "rec")
    first = ingest_module.import_assets(loose, tmp_path / "rec", clock=_Tick(_IMPORT_NOW))
    assert first.ok and first.exit_code == 0
    assert [run.rows_added for run in first.runs] == [5, 5, 1]
    assert [datetime.fromisoformat(run.chunk_cursor) for run in first.runs] == list(_REC)
    assert first.skipped == () and first.refused == ()
    assert [row[5] for row in _borrow_rows(read)] == [_REC[0]] * 5 + [_REC[1]] * 5 + [_REC[2]]
    assert read("SELECT min(ingested_at) > max(known_at) FROM borrow_status") == [(True,)]
    runs = _assets_runs(read)
    assert [(r[0], r[1]) for r in runs] == [(OK, "import")] * 3
    assert runs[0][4].startswith("assets-c.json.gz: borrow_assets=6")

    again = ingest_module.import_assets(loose, tmp_path / "rec", clock=_Tick(_IMPORT_NOW))
    assert again.ok and again.runs == ()
    assert sorted(again.skipped) == ["assets-a.json.gz", "assets-b.json.gz", "assets-c.json.gz"]
    assert read("SELECT count(*) FROM borrow_status") == [(11,)]
    assert len(_assets_runs(read)) == 3


def test_import_skips_a_file_at_or_before_the_latest_run_cursor(
    settings: Settings, tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """The quiet-day ordering case: a daily run that changed nothing still
    moves the latest observation past the table's latest `known_at`, so a
    file recorded before it is skipped, never applied as the latest."""
    loose = _borrow(settings, tmp_path, max_vanished_share=0.5)
    _record(tmp_path / "rec", "assets-1.json.gz", _REC[0], _SNAP_1)
    assert ingest_module.import_assets(loose, tmp_path / "rec", clock=_Tick(_IMPORT_NOW)).ok
    daily = _Tick(_REC[2])
    assert ingest_module.ingest_assets(
        loose, _Assets(clock=daily, payloads=[_SNAP_1]), clock=daily
    ).ok
    rows = _borrow_rows(read)
    assert {row[5] for row in rows} == {_REC[0]}  # the daily run changed nothing
    _record(tmp_path / "rec", "assets-2.json.gz", _REC[1], _SNAP_2)  # earlier than it
    late = ingest_module.import_assets(loose, tmp_path / "rec", clock=_Tick(_IMPORT_NOW))
    assert late.ok and late.runs == ()
    assert sorted(late.skipped) == ["assets-1.json.gz", "assets-2.json.gz"]
    assert _borrow_rows(read) == rows


def test_import_refuses_and_counts_unusable_files_and_applies_the_rest(
    settings: Settings, tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    rec = tmp_path / "rec"
    _record(rec, "assets-good.json.gz", _REC[0], _SNAP_1)
    _record(rec, "assets-future.json.gz", _IMPORT_NOW + timedelta(hours=1), _SNAP_2)
    _record(rec, "assets-reversed.json.gz", _REC[1], _SNAP_2, started=_REC[1] + timedelta(1))
    _record(rec, "assets-filtered.json.gz", _REC[2], _SNAP_2, endpoint="GET /v2/assets?x=1")
    (rec / "assets-junk.json.gz").write_bytes(b"not gzip")
    result = ingest_module.import_assets(_borrow(settings, tmp_path), rec, clock=_Tick(_IMPORT_NOW))
    assert result.exit_code == 1
    assert [run.rows_added for run in result.runs] == [5]
    refused = dict(result.refused)
    assert sorted(refused) == [
        "assets-filtered.json.gz",
        "assets-future.json.gz",
        "assets-junk.json.gz",
        "assets-reversed.json.gz",
    ]
    assert "not yet known" in refused["assets-future.json.gz"]
    assert "is before fetch_started_utc" in refused["assets-reversed.json.gz"]
    assert {row[5] for row in _borrow_rows(read)} == {_REC[0]}


def test_import_dry_run_counts_every_file_and_writes_nothing(
    settings: Settings, tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    _init_store(settings)
    loose = _borrow(settings, tmp_path, max_vanished_share=0.5)
    _three_files(tmp_path / "rec")
    dry = ingest_module.import_assets(
        loose, tmp_path / "rec", clock=_Tick(_IMPORT_NOW), dry_run=True
    )
    assert dry.ok
    assert [run.rows_added for run in dry.runs] == [5, 5, 1]  # each over the one before
    assert all(run.message.startswith("dry run: assets-") for run in dry.runs)
    assert read("SELECT count(*) FROM borrow_status") == [(0,)]
    assert read("SELECT count(*) FROM ingestion_runs") == [(0,)]


def test_import_stops_at_a_file_the_guard_refuses_with_its_failed_run_row(
    settings: Settings, tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """The truncation guard holds on the import too: the earlier files stay
    committed, the refused one writes its failed run row, the rest wait."""
    _three_files(tmp_path / "rec")  # snapshot two vanishes two of five
    result = ingest_module.import_assets(
        _borrow(settings, tmp_path), tmp_path / "rec", clock=_Tick(_IMPORT_NOW)
    )
    assert result.exit_code == 1
    assert [(run.status, run.rows_added) for run in result.runs] == [(OK, 5), (FAILED, 0)]
    assert "assets-b.json.gz: TruncatedSnapshotError" in result.runs[-1].message
    assert [(r[0], r[1]) for r in _assets_runs(read)] == [(OK, "import"), (FAILED, "import")]
    assert {row[5] for row in _borrow_rows(read)} == {_REC[0]}


def test_borrow_raw_keep_skips_a_refused_snapshot(settings: Settings, tmp_path: Path) -> None:
    """Only a committed snapshot is kept: a payload the guard refuses is never
    archived where a later `--import-dir` would stop on it."""
    forty = [_asset(n, f"S{n}") for n in range(1, 41)]
    tick = _Tick()
    fake = _Assets(clock=tick, payloads=[forty, forty[5:]])
    guarded = _borrow(settings, tmp_path)
    assert ingest_module.ingest_assets(guarded, fake, clock=tick).ok
    assert not ingest_module.ingest_assets(guarded, fake, clock=tick).ok
    (kept,) = (tmp_path / "raw").iterdir()
    assert kept.name == f"assets-{fake.finished[0]:%Y%m%dT%H%M%SZ}.json.gz"


def test_import_dry_run_keeps_the_counts_before_a_failing_file(
    settings: Settings, tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    _init_store(settings)
    _three_files(tmp_path / "rec")  # the guard refuses the second file
    dry = ingest_module.import_assets(
        _borrow(settings, tmp_path), tmp_path / "rec", clock=_Tick(_IMPORT_NOW), dry_run=True
    )
    assert [(run.status, run.rows_added) for run in dry.runs] == [(OK, 5), (FAILED, 0)]
    assert dry.runs[0].message.startswith("dry run: assets-c.json.gz")
    assert read("SELECT count(*) FROM ingestion_runs") == [(0,)]


# --- successor chains (#821, plan T187) -------------------------------------

_CHAIN_FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "universe" / "chains"
_CHAIN_CASES = json.loads((_CHAIN_FIXTURE_DIR / "chain_cases.json").read_text())
_CHAIN_CASE = next(case for case in _CHAIN_CASES if case["case"] == "chain_1to1")


def _chain_parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _chain_filings(
    case: dict[str, Any],
    *,
    cover_shift: timedelta = timedelta(0),
    successor_ticker: str | None = None,
    accession: str | None = None,
):
    """`_filings()` plus the fixture's `chain_1to1` pair: each CIK's issuer
    filings, its cover page listing the pair's ticker and exchange, and the
    successor's 8-K12B. `cover_shift` moves the successor's listing row (to
    drive `chains_moved`)."""
    predecessor = case["predecessor"]
    successor = case["successor"]
    ticker = case["ticker"]
    evidence = case["evidence"]
    successor_cover = _chain_parse(successor["cover"]) + cover_shift
    return _filings(
        extra_index=[
            FilingIndexEntry(
                predecessor["cik"],
                predecessor["name"],
                "10-K",
                f"{predecessor['cik']}-20-000001",
                _chain_parse(predecessor["first_index"]),
            ),
            FilingIndexEntry(
                predecessor["cik"],
                predecessor["name"],
                "10-K",
                f"{predecessor['cik']}-20-000002",
                _chain_parse(predecessor["cover"]),
            ),
            FilingIndexEntry(
                successor["cik"],
                successor["name"],
                "10-K",
                f"{successor['cik']}-20-000001",
                _chain_parse(successor["first_index"]),
            ),
            FilingIndexEntry(
                successor["cik"],
                successor["name"],
                evidence["form"],
                accession or evidence["accession"],
                _chain_parse(evidence["accepted_at"]),
            ),
        ],
        extra_covers=[
            CoverPage(
                predecessor["cik"],
                f"{predecessor['cik']}-20-000002",
                _chain_parse(predecessor["cover"]),
                (CoverListing("Common Stock", ticker, "NYSE"),),
            ),
            CoverPage(
                successor["cik"],
                f"{successor['cik']}-20-000002",
                successor_cover,
                (CoverListing("Common Stock", successor_ticker or ticker, "NYSE"),),
            ),
        ],
    )


def _chained_settings(settings: Settings, case: dict[str, Any]) -> Settings:
    entry = (
        f"{case['predecessor']['cik']}->{case['successor']['cik']}@{case['evidence']['accession']}"
    )
    return settings.model_copy(
        update={"master": settings.master.model_copy(update={"chains": [entry]})}
    )


def _chain_settings_for(settings: Settings, *, accession: str | None) -> Settings:
    """`settings` with `master.chains` set to the fixture pair and `accession`."""
    entry = (
        f"{_CHAIN_CASE['predecessor']['cik']}->{_CHAIN_CASE['successor']['cik']}"
        f"@{accession or _CHAIN_CASE['evidence']['accession']}"
    )
    return settings.model_copy(
        update={"master": settings.master.model_copy(update={"chains": [entry]})}
    )


def _chain_now() -> datetime:
    return datetime(2026, 1, 2, 3, 0, tzinfo=UTC)


def _candidate_filings(*cases: dict[str, Any]) -> FixtureFilingSource:
    """`_filings()` plus each case's pair, with the successor's 8-K12B only
    where the case has evidence (#821 candidates)."""
    index: list[FilingIndexEntry] = []
    covers: list[CoverPage] = []
    for case in cases:
        predecessor = case["predecessor"]
        successor = case["successor"]
        ticker = case["ticker"]
        index += [
            FilingIndexEntry(
                predecessor["cik"],
                predecessor["name"],
                "10-K",
                f"{predecessor['cik']}-20-000001",
                _chain_parse(predecessor["first_index"]),
            ),
            FilingIndexEntry(
                predecessor["cik"],
                predecessor["name"],
                "10-K",
                f"{predecessor['cik']}-20-000002",
                _chain_parse(predecessor["cover"]),
            ),
            FilingIndexEntry(
                successor["cik"],
                successor["name"],
                "10-K",
                f"{successor['cik']}-20-000001",
                _chain_parse(successor["first_index"]),
            ),
        ]
        evidence = case["evidence"]
        if evidence is not None:
            index.append(
                FilingIndexEntry(
                    successor["cik"],
                    successor["name"],
                    evidence["form"],
                    evidence["accession"],
                    _chain_parse(evidence["accepted_at"]),
                )
            )
        covers += [
            CoverPage(
                predecessor["cik"],
                f"{predecessor['cik']}-20-000002",
                _chain_parse(predecessor["cover"]),
                (CoverListing("Common Stock", ticker, "NYSE"),),
            ),
            CoverPage(
                successor["cik"],
                f"{successor['cik']}-20-000002",
                _chain_parse(successor["cover"]),
                (CoverListing("Common Stock", ticker, "NYSE"),),
            ),
        ]
    return _filings(extra_index=index, extra_covers=covers)


def test_the_edgar_run_row_names_chain_candidates(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """#821, T187c: the run row counts and names `chain_candidates` -- the
    8-K12B filer whose listing row takes the ticker, never the spin-off pair
    with no successor filing. The gap is 63 sessions without a Form 25 in
    the source, inside the default 65."""
    spin_off = next(case for case in _CHAIN_CASES if case["case"] == "chain_spinoff")
    _run(settings, filings=_candidate_filings(_CHAIN_CASE, spin_off), now=_chain_now())
    message = read("SELECT message FROM ingestion_runs WHERE source = 'edgar'")[0][0]
    assert "chain_candidates: 1: 0001000011" in message
    assert "0001000017" not in message


def test_a_chain_entry_removes_its_candidate(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """#821, T187c: a successor on a `master.chains` entry is no candidate."""
    _run(
        _chained_settings(settings, _CHAIN_CASE),
        filings=_candidate_filings(_CHAIN_CASE),
        now=_chain_now(),
    )
    message = read("SELECT message FROM ingestion_runs WHERE source = 'edgar'")[0][0]
    assert "chain_candidates: none" in message


def test_a_dismissed_successor_is_no_candidate(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """#821, T187c: a successor in `master.chains_dismissed` is no candidate."""
    dismissed = settings.model_copy(
        update={
            "master": settings.master.model_copy(
                update={"chains_dismissed": [_CHAIN_CASE["successor"]["cik"]]}
            )
        }
    )
    _run(dismissed, filings=_candidate_filings(_CHAIN_CASE), now=_chain_now())
    message = read("SELECT message FROM ingestion_runs WHERE source = 'edgar'")[0][0]
    assert "chain_candidates: none" in message


def test_a_chain_entry_writes_a_row_and_the_run_row_counts_it(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """#821: the run row counts `chains_written` and `chains_refused`, the row
    is stored at the evidence's `known_at`, and a second run adds nothing."""
    chained = _chained_settings(settings, _CHAIN_CASE)
    _run(chained, filings=_chain_filings(_CHAIN_CASE), now=_chain_now())
    rows = read(
        "SELECT predecessor_id, successor_id, evidence_form, known_at, ingested_at "
        "FROM successor_chains"
    )
    assert rows == [
        (
            _CHAIN_CASE["predecessor"]["cik"],
            _CHAIN_CASE["successor"]["cik"],
            "8-K12B",
            _chain_parse(_CHAIN_CASE["expected_known_at"]),
            _chain_now(),
        )
    ]
    message = read("SELECT message FROM ingestion_runs WHERE source = 'edgar'")[0][0]
    assert "chains_written: 1" in message
    assert "chains_refused: none" in message
    _run(chained, filings=_chain_filings(_CHAIN_CASE), now=_chain_now())
    assert read("SELECT count(*) FROM successor_chains")[0][0] == 1
    second = [m for (m,) in read("SELECT message FROM ingestion_runs WHERE source = 'edgar'")]
    assert any("chains_written: 0" in m for m in second)


#: The live chain `schema.successor_chains` documents: the successor's
#: unretracted row with the greatest `ingested_at`, unless a retraction was
#: written after it. A read at `t` shows it only when its `known_at <= t` (the
#: corrected history the UPDATE-moved listing rows give, T166b).
_CHAIN_LIVE_SQL = """
    SELECT predecessor_id, evidence_accession, known_at FROM successor_chains c
    WHERE successor_id = ? AND NOT retracted
      AND NOT EXISTS (
          SELECT 1 FROM successor_chains n
          WHERE n.successor_id = c.successor_id AND n.ingested_at > c.ingested_at
      )
"""


def _chain_live(
    read: Callable[[str], list[tuple[Any, ...]]], at: datetime | None = None
) -> tuple[Any, ...] | None:
    """The chain of the fixture's successor read at `at` (every revision
    applied), or the live row with no `at`; None when there is none."""
    successor = _CHAIN_CASE["successor"]["cik"]
    rows = read(_CHAIN_LIVE_SQL.replace("?", f"'{successor}'"))
    assert len(rows) <= 1, rows
    if not rows or (at is not None and rows[0][2] > at):
        return None
    return rows[0]


def _chain_unretracted(read: Callable[[str], list[tuple[Any, ...]]]) -> int:
    """Unretracted rows no later write supersedes: one at most, always."""
    successor = _CHAIN_CASE["successor"]["cik"]
    return len(read(_CHAIN_LIVE_SQL.replace("?", f"'{successor}'")))


_ACC2 = "0001000011-24-000009"

#: The reviewer's sequences (quant-auditor pass 4 on #1836): each step is the
#: successor listing row's shift from the fixture stamp (days) and the
#: evidence accession (None: the fixture's).
_CHAIN_SEQUENCES = {
    "move later": [(0, None), (30, None)],
    "move earlier then later": [(0, None), (-20, None), (30, None)],
    "same-stamp correction then later": [(0, None), (0, _ACC2), (30, _ACC2)],
    "later, earlier, later": [(0, None), (30, None), (10, None), (60, None)],
    "A->B->A, B later": [(0, None), (30, None), (0, None)],
    "A->B->A, B earlier": [(0, None), (-20, None), (0, None)],
}


@pytest.mark.parametrize("steps", _CHAIN_SEQUENCES.values(), ids=_CHAIN_SEQUENCES.keys())
def test_every_revision_supersedes_every_earlier_one(
    settings: Settings,
    read: Callable[[str], list[tuple[Any, ...]]],
    steps: list[tuple[int, str | None]],
) -> None:
    """#821: a write that differs from the live chain retracts it at the
    run's clock and writes the derived row at its evidence stamp, so after
    every run exactly one row is live and every earlier revision is gone. A
    read at `t` gives the newest revision only from its own `known_at`:
    absent at every earlier stamp the sequence used (the successor's listing
    row, moved by UPDATE, reads absent there too), present from it, before the
    last run's clock and after it. An unchanged last run writes nothing and
    raises nothing."""
    base = _chain_parse(_CHAIN_CASE["expected_known_at"])
    predecessor = _CHAIN_CASE["predecessor"]["cik"]
    default = _CHAIN_CASE["evidence"]["accession"]
    clocks = [_chain_now() + timedelta(days=60 * i) for i in range(len(steps) + 1)]
    stamps = []
    for (shift, accession), clock in zip(steps, clocks, strict=False):
        _run(
            _chain_settings_for(settings, accession=accession),
            filings=_chain_filings(
                _CHAIN_CASE, cover_shift=timedelta(days=shift), accession=accession
            ),
            now=clock,
        )
        stamp = base + timedelta(days=shift)
        stamps.append(stamp)
        assert _chain_unretracted(read) == 1
        assert _chain_live(read) == (predecessor, accession or default, stamp)
    changes = sum(1 for a, b in pairwise(steps) if a != b)
    assert read("SELECT count(*) FROM successor_chains WHERE retracted") == [(changes,)]
    final = (predecessor, steps[-1][1] or default, stamps[-1])
    for stamp in stamps:
        expected = final if stamp >= stamps[-1] else None
        assert _chain_live(read, stamp) == expected, stamp
        assert _chain_live(read, stamp - timedelta(microseconds=1)) == (
            final if stamp - timedelta(microseconds=1) >= stamps[-1] else None
        ), stamp
    assert _chain_live(read, clocks[len(steps) - 1] - timedelta(seconds=1)) == final
    assert _chain_live(read, clocks[len(steps) - 1] + timedelta(days=1)) == final
    rows = read("SELECT count(*) FROM successor_chains")
    shift, accession = steps[-1]
    _run(
        _chain_settings_for(settings, accession=accession),
        filings=_chain_filings(_CHAIN_CASE, cover_shift=timedelta(days=shift), accession=accession),
        now=clocks[-1],
    )
    assert read("SELECT count(*) FROM successor_chains") == rows
    last = read("SELECT message FROM ingestion_runs WHERE source = 'edgar' ORDER BY started_at")
    assert "chains_written: 0" in last[-1][0]
    assert "chains_moved: 0" in last[-1][0]
    assert _chain_live(read) == final


def test_a_moved_chain_is_retracted_and_rewritten_in_one_run(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """#821: a listing row restamped later moves the row's `known_at`; the run
    retracts the live row at its clock (`withdrawn_known_at` names its stamp)
    and writes the new one at the new stamp, counting `chains_moved`."""
    chained = _chained_settings(settings, _CHAIN_CASE)
    _run(chained, filings=_chain_filings(_CHAIN_CASE), now=_chain_now())
    old_known = _chain_parse(_CHAIN_CASE["expected_known_at"])
    moved_known = old_known + timedelta(days=30)
    clock = _chain_now() + timedelta(days=60)
    _run(
        chained,
        filings=_chain_filings(_CHAIN_CASE, cover_shift=timedelta(days=30)),
        now=clock,
    )
    assert read(
        "SELECT known_at, ingested_at, withdrawn_known_at FROM successor_chains WHERE retracted"
    ) == [(clock, clock, old_known)]
    assert read(
        "SELECT known_at, ingested_at FROM successor_chains WHERE NOT retracted ORDER BY 2"
    ) == [(old_known, _chain_now()), (moved_known, clock)]
    assert _chain_live(read) == (
        _CHAIN_CASE["predecessor"]["cik"],
        _CHAIN_CASE["evidence"]["accession"],
        moved_known,
    )
    messages = [m for (m,) in read("SELECT message FROM ingestion_runs WHERE source = 'edgar'")]
    assert any("chains_moved: 1" in m for m in messages)


def test_a_chain_stamped_at_the_run_clock_does_not_collide(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """#821 (pass-4 nit): evidence whose stamp equals the run's clock is
    written beside the retraction at that clock without a key collision."""
    chained = _chained_settings(settings, _CHAIN_CASE)
    base = _chain_parse(_CHAIN_CASE["expected_known_at"])
    _run(chained, filings=_chain_filings(_CHAIN_CASE), now=base + timedelta(days=1))
    clock = base + timedelta(days=30)
    _run(chained, filings=_chain_filings(_CHAIN_CASE, cover_shift=timedelta(days=30)), now=clock)
    assert _chain_live(read) == (
        _CHAIN_CASE["predecessor"]["cik"],
        _CHAIN_CASE["evidence"]["accession"],
        clock,
    )
    assert read("SELECT count(*) FROM successor_chains WHERE retracted") == [(1,)]


def test_a_held_predecessor_is_refused_then_written_after_the_window_closes(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """#821: an open paper window holding the predecessor names `held` on the
    run row and writes nothing; the first run after the window closes writes
    the row."""
    chained = _chained_settings(settings, _CHAIN_CASE)
    predecessor = _CHAIN_CASE["predecessor"]["cik"]
    with duckdb.connect(chained.store.path) as conn:
        init_schema(conn)
        conn.execute(
            "INSERT INTO paper_windows (window_id, hypothesis_id, first_rebalance_session, "
            "account_id, starting_cash, starting_equity, code_version, started_at, frozen_json, "
            "frozen_sha256, known_at, ingested_at) VALUES "
            "(1, 1, DATE '2025-12-01', 'acc', 1.0, 1.0, 'v', "
            "TIMESTAMPTZ '2025-12-01 14:00:00+00', '{}', 'sha', "
            "TIMESTAMPTZ '2025-12-01 14:00:00+00', TIMESTAMPTZ '2025-12-01 14:00:00+00')"
        )
        conn.execute(
            "INSERT INTO adjustments (adjustment_id, window_id, run_id, session, kind, origin, "
            "security_id, quantity, cash, explanation_json, known_at, ingested_at) VALUES "
            "(1, 1, NULL, DATE '2025-12-02', 'spinoff_receipt', NULL, ?, 1.0, NULL, NULL, "
            "TIMESTAMPTZ '2025-12-02 14:00:00+00', TIMESTAMPTZ '2025-12-02 14:00:00+00')",
            [predecessor],
        )
    _run(chained, filings=_chain_filings(_CHAIN_CASE), now=_chain_now())
    assert read("SELECT count(*) FROM successor_chains")[0][0] == 0
    messages = [m for (m,) in read("SELECT message FROM ingestion_runs WHERE source = 'edgar'")]
    assert any(f"{_CHAIN_CASE['successor']['cik']}=held" in m for m in messages)
    with duckdb.connect(chained.store.path) as conn:
        init_schema(conn)
        conn.execute(
            'INSERT INTO paper_window_stops (window_id, "at", state, reason, known_at, '
            "ingested_at) VALUES (1, TIMESTAMPTZ '2025-12-03 14:00:00+00', 'closed', NULL, "
            "TIMESTAMPTZ '2025-12-03 14:00:00+00', TIMESTAMPTZ '2025-12-03 14:00:00+00')"
        )
    _run(chained, filings=_chain_filings(_CHAIN_CASE), now=_chain_now() + timedelta(days=1))
    assert read("SELECT count(*) FROM successor_chains WHERE NOT retracted")[0][0] == 1


def test_a_missing_listing_row_is_refused_and_written_on_the_next_run(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """#821: an entry whose successor has no listing row under the
    predecessor's ticker names `no_listing` on the run row and writes nothing;
    the next run, with the row known, writes it."""
    chained = _chained_settings(settings, _CHAIN_CASE)
    _run(
        chained,
        filings=_chain_filings(_CHAIN_CASE, successor_ticker="CHNZ"),
        now=_chain_now(),
    )
    assert read("SELECT count(*) FROM successor_chains")[0][0] == 0
    messages = [m for (m,) in read("SELECT message FROM ingestion_runs WHERE source = 'edgar'")]
    assert any(f"{_CHAIN_CASE['successor']['cik']}=no_listing" in m for m in messages)
    _run(chained, filings=_chain_filings(_CHAIN_CASE), now=_chain_now() + timedelta(days=1))
    assert read("SELECT count(*) FROM successor_chains WHERE NOT retracted")[0][0] == 1


def test_a_chain_write_refuses_a_clock_before_the_live_row() -> None:
    """#821: the live chain is the latest written row, so a run whose clock
    is not after the live row's `ingested_at` would leave an earlier revision
    live; the writer raises instead of writing."""
    conn = duckdb.connect(":memory:")
    try:
        init_schema(conn)
        stamp = datetime(2020, 2, 7, 20, 30, tzinfo=UTC)
        first = Chain("0001000010", "0001000011", "0001000011-24-000001", "8-K12B", stamp, stamp)
        clock = datetime(2026, 1, 2, tzinfo=UTC)
        master = MasterBuild((), (), (), (), chains=(first,))
        ingest_module._write_chains(conn, master, clock)
        moved = replace(first, known_at=stamp + timedelta(days=30))
        with pytest.raises(ValueError, match="not after"):
            ingest_module._write_chains(conn, replace(master, chains=(moved,)), clock)
        assert conn.execute("SELECT count(*) FROM successor_chains").fetchone() == (1,)
    finally:
        conn.close()


def test_held_ids_reads_open_windows_only() -> None:
    """#821: `_held_ids` is `retract.py`'s `[traded]` test limited to open
    windows: an adjustment of a window with no closing stop row holds its
    security; a `closed` stop releases it."""
    conn = duckdb.connect(":memory:")
    try:
        init_schema(conn)
        conn.execute(
            "INSERT INTO paper_windows (window_id, hypothesis_id, first_rebalance_session, "
            "account_id, starting_cash, starting_equity, code_version, started_at, frozen_json, "
            "frozen_sha256, known_at, ingested_at) VALUES "
            "(1, 1, DATE '2025-12-01', 'acc', 1.0, 1.0, "
            "'v', TIMESTAMPTZ '2025-12-01 14:00:00+00', '{}', 'sha', "
            "TIMESTAMPTZ '2025-12-01 14:00:00+00', TIMESTAMPTZ '2025-12-01 14:00:00+00')"
        )
        conn.execute(
            "INSERT INTO adjustments (adjustment_id, window_id, run_id, session, kind, origin, "
            "security_id, quantity, cash, explanation_json, known_at, ingested_at) VALUES "
            "(1, 1, NULL, DATE '2025-12-02', 'spinoff_receipt', NULL, 'HELD', 1.0, NULL, NULL, "
            "TIMESTAMPTZ '2025-12-02 14:00:00+00', TIMESTAMPTZ '2025-12-02 14:00:00+00')"
        )
        assert ingest_module._held_ids(conn, ["HELD", "FREE"]) == frozenset({"HELD"})
        conn.execute(
            'INSERT INTO paper_window_stops (window_id, "at", state, reason, known_at, '
            "ingested_at) VALUES (1, TIMESTAMPTZ '2025-12-03 14:00:00+00', 'closed', NULL, "
            "TIMESTAMPTZ '2025-12-03 14:00:00+00', TIMESTAMPTZ '2025-12-03 14:00:00+00')"
        )
        assert ingest_module._held_ids(conn, ["HELD"]) == frozenset()
    finally:
        conn.close()


_HELD_TS = "TIMESTAMPTZ '2025-12-02 14:00:00+00'"

#: One journal row naming security `HELD` in window 1 (run 1), per source the
#: held gate reads (`ingest._HELD_SQL`).
_HELD_ROWS = {
    "order": (
        "INSERT INTO orders (client_order_id, decision_id, run_id, session, attempt, phase, "
        "security_id, symbol, side, sells_in_flight_at_submit, known_at, ingested_at) VALUES "
        f"('c1', 1, 1, DATE '2025-12-02', 1, 'buy', 'HELD', 'HLD', 'buy', FALSE, {_HELD_TS}, "
        f"{_HELD_TS})"
    ),
    "daily position": (
        "INSERT INTO positions_daily (run_id, session, security_id, quantity, known_at, "
        f"ingested_at) VALUES (1, DATE '2025-12-02', 'HELD', 1.0, {_HELD_TS}, {_HELD_TS})"
    ),
    "lot": (
        "INSERT INTO lots (lot_id, account_id, account_type, account_owner, security_id, symbol, "
        "trade_at, trade_date_local, quantity, cost_basis, known_at, ingested_at) VALUES "
        f"(1, 'acc', 'paper', 'owner', 'HELD', 'HLD', {_HELD_TS}, DATE '2025-12-02', 1.0, 1.0, "
        f"{_HELD_TS}, {_HELD_TS})"
    ),
    "adjustment": (
        "INSERT INTO adjustments (adjustment_id, window_id, run_id, session, kind, origin, "
        "security_id, quantity, cash, explanation_json, known_at, ingested_at) VALUES "
        "(1, 1, NULL, DATE '2025-12-02', 'spinoff_receipt', NULL, 'HELD', 1.0, NULL, NULL, "
        f"{_HELD_TS}, {_HELD_TS})"
    ),
}


@pytest.mark.parametrize("source", _HELD_ROWS)
@pytest.mark.parametrize(
    ("state", "held"), [("requested", True), ("closed", False), ("abandoned", False)]
)
def test_every_journal_source_holds_until_a_closing_stop(
    source: str, state: str, held: bool
) -> None:
    """#821 (safety review): an order (in flight or not), a daily position, a
    lot or an adjustment of an open window holds its security; a `requested`
    stop keeps the window open, a `closed` or `abandoned` one releases it."""
    conn = duckdb.connect(":memory:")
    try:
        init_schema(conn)
        conn.execute(
            "INSERT INTO paper_windows (window_id, hypothesis_id, first_rebalance_session, "
            "account_id, starting_cash, starting_equity, code_version, started_at, frozen_json, "
            "frozen_sha256, known_at, ingested_at) VALUES "
            "(1, 1, DATE '2025-12-01', 'acc', 1.0, 1.0, 'v', "
            "TIMESTAMPTZ '2025-12-01 14:00:00+00', '{}', 'sha', "
            "TIMESTAMPTZ '2025-12-01 14:00:00+00', TIMESTAMPTZ '2025-12-01 14:00:00+00')"
        )
        conn.execute(
            "INSERT INTO paper_runs (run_id, window_id, started_at, invoked_by, code_version, "
            f"known_at, ingested_at) VALUES (1, 1, {_HELD_TS}, 'tty', 'v', {_HELD_TS}, {_HELD_TS})"
        )
        conn.execute(_HELD_ROWS[source])
        assert ingest_module._held_ids(conn, ["HELD", "FREE"]) == frozenset({"HELD"})
        conn.execute(
            'INSERT INTO paper_window_stops (window_id, "at", state, reason, known_at, '
            "ingested_at) VALUES (1, TIMESTAMPTZ '2025-12-03 14:00:00+00', ?, NULL, "
            "TIMESTAMPTZ '2025-12-03 14:00:00+00', TIMESTAMPTZ '2025-12-03 14:00:00+00')",
            [state],
        )
        expected = frozenset({"HELD"}) if held else frozenset()
        assert ingest_module._held_ids(conn, ["HELD", "FREE"]) == expected
    finally:
        conn.close()


def test_the_held_gate_fails_loud_without_the_journal() -> None:
    """#821 (safety review): a store missing a journal table raises rather
    than reading as holding nothing."""
    conn = duckdb.connect(":memory:")
    try:
        init_schema(conn)
        conn.execute("DROP TABLE lots")
        with pytest.raises(duckdb.CatalogException):
            ingest_module._held_ids(conn, ["HELD"])
    finally:
        conn.close()


def test_an_unjudged_entry_is_refused_and_writes_nothing() -> None:
    """#821: an entry whose CIK this run did not judge is refused `unjudged`,
    so a transient fetch failure never moves a chain."""
    import duckdb as _duckdb

    from tradepartner.config import Settings as _Settings

    source = _chain_filings(_CHAIN_CASE)
    predecessor = _CHAIN_CASE["predecessor"]["cik"]
    settings = _Settings(
        _env_file=None,
        master={
            "chains": [
                f"{predecessor}->{_CHAIN_CASE['successor']['cik']}"
                f"@{_CHAIN_CASE['evidence']['accession']}"
            ]
        },
    )
    built = build_master(source, settings, ingested_at=_chain_now())
    chains = build_chains(source, settings, built, {}, ingested_at=_chain_now())
    master = replace(built, chains=chains.chains, chain_refusals=chains.refusals)
    conn = _duckdb.connect(":memory:")
    try:
        init_schema(conn)
        tally = ingest_module._write_chains(
            conn, master, _chain_now(), unjudged=frozenset({predecessor})
        )
        assert tally.written == 0
        assert tally.refusals[-1].reason == "unjudged"
        assert conn.execute("SELECT count(*) FROM successor_chains").fetchone() == (0,)
    finally:
        conn.close()


def _transport_failing_prices(
    root: Path, change: Any, windows: list[tuple[date, date]], fail_on: date
) -> Any:
    """A fixture price source behaving as `AlpacaPriceSource.symbol_changes`
    does on a transport error (#1676): `[]` and a report naming the category,
    for the run whose window ends on `fail_on`; the change is found when asked
    again over a window that covers its day."""
    from tradepartner.adapters.alpaca_prices import ActionsParse
    from tradepartner.adapters.fixture_prices import FixturePriceSource

    class Flaky(FixturePriceSource):
        def symbol_changes(self, security_ids: Sequence[str], start: date, end: date) -> Any:
            windows.append((start, end))
            if end == fail_on:
                self.report = ActionsParse((), (), (), unanswered_categories=("name_changes",))
                return []
            self.report = None
            return [change] if start <= change.process_date <= end else []

        def resolution_summary(self) -> str:
            base = super().resolution_summary()
            if self.report is None:
                return base
            return base + "; name_changes request unanswered (transport error)"

    prices = Flaky(root)
    prices.report = None
    return prices


def test_a_missed_days_name_change_is_asked_again_and_applied_next_run(
    fixture_store_path: Path,
) -> None:
    """#1676: a transport error on the name-change request leaves the day's
    prices stored with a warning in the run's message; the next run's window
    still covers the missed day, finds the change, and stores it, known no
    earlier than its announcement close (no look-ahead)."""
    from tradepartner.adapters.prices import SymbolChange, announcement_date_known_at
    from tradepartner.calendar import next_session
    from tradepartner.store.asof import symbol_changes_as_of

    day = date(2018, 11, 8)
    known_at = announcement_date_known_at(day)
    change = SymbolChange(
        "SEC_TICKCHANGE", "TCKB", "TCKC", "SYNTH-NEW", "SYNTH-NEWER", day, known_at, "alpaca", "r1"
    )
    settings = Settings(_env_file=None, store={"path": str(fixture_store_path)})
    windows: list[tuple[date, date]] = []
    prices = _transport_failing_prices(
        Path(__file__).parent / "fixtures" / "universe", change, windows, day
    )
    with duckdb.connect(str(fixture_store_path)) as conn:
        conn.execute("DELETE FROM symbol_changes")
    first = _run(
        settings, prices=prices, now=datetime(2018, 11, 8, 22, tzinfo=UTC), source="alpaca"
    )
    assert first.ok, first.runs
    assert "name_changes request unanswered" in first.runs[0].message
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert (
            conn.execute("SELECT count(*) FROM prices_daily WHERE session = ?", [day]).fetchone()[0]
            > 0
        )
        assert conn.execute("SELECT count(*) FROM symbol_changes").fetchone()[0] == 0
    next_day = next_session(day)
    second = _run(
        settings, prices=prices, now=datetime(2018, 11, 9, 22, tzinfo=UTC), source="alpaca"
    )
    assert second.ok, second.runs
    assert next_day == date(2018, 11, 9)
    # The re-ask window starts before the missed day: no cursor moved past it.
    assert windows[0][0] <= day and windows[1][0] <= day <= windows[1][1]
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert conn.execute("SELECT security_id, known_at FROM symbol_changes").fetchall() == [
            ("SEC_TICKCHANGE", known_at)
        ]
        # No look-ahead: invisible before its known_at, visible at it.
        before = known_at - timedelta(seconds=1)
        assert symbol_changes_as_of(conn, before).height == 0
        assert symbol_changes_as_of(conn, known_at).height == 1


def test_a_month_end_name_change_missed_by_a_transport_error_is_asked_again_next_month(
    fixture_store_path: Path,
) -> None:
    """#1676 audit: the re-ask crosses a month boundary because the window
    starts `alpaca.actions_process_lag_days` (default 90) before the month."""
    from tradepartner.adapters.prices import SymbolChange, announcement_date_known_at

    day = date(2018, 11, 30)
    change = SymbolChange(
        "SEC_TICKCHANGE", "TCKB", "TCKC", "S-NEW", "S-NEWER", day,
        announcement_date_known_at(day), "alpaca", "month-end",
    )  # fmt: skip
    settings = Settings(_env_file=None, store={"path": str(fixture_store_path)})
    windows: list[tuple[date, date]] = []
    prices = _transport_failing_prices(
        Path(__file__).parent / "fixtures" / "universe", change, windows, day
    )
    with duckdb.connect(str(fixture_store_path)) as conn:
        conn.execute("DELETE FROM symbol_changes")
    assert _run(
        settings, prices=prices, now=datetime(2018, 11, 30, 22, tzinfo=UTC), source="alpaca"
    ).ok
    assert _run(
        settings, prices=prices, now=datetime(2018, 12, 3, 22, tzinfo=UTC), source="alpaca"
    ).ok
    assert windows[1][0] <= day <= windows[1][1]
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert conn.execute("SELECT count(*) FROM symbol_changes").fetchone()[0] == 1


def test_daily_fixture_stores_both_mergers_at_their_stamps_once(
    fixture_store_path: Path,
) -> None:
    """The symbol-less daily request stores the fixture's cash merger (its
    acquiree delisted) and stock merger at the close after their
    `process_date`, a run before the stamp stores nothing (no look-ahead),
    and a re-run adds zero rows."""
    from tradepartner.adapters.fixture_prices import FixturePriceSource
    from tradepartner.adapters.prices import announcement_date_known_at

    settings = Settings(_env_file=None, store={"path": str(fixture_store_path)})
    prices = FixturePriceSource(Path(__file__).parent / "fixtures" / "universe")
    cash_stamp = announcement_date_known_at(date(2018, 7, 25))
    stock_stamp = announcement_date_known_at(date(2020, 2, 14))
    with duckdb.connect(str(fixture_store_path)) as conn:
        conn.execute("DELETE FROM mergers")
    cash = _run(settings, prices=prices, now=cash_stamp + timedelta(hours=1), source="alpaca")
    assert cash.ok, cash.runs
    stock = _run(settings, prices=prices, now=stock_stamp + timedelta(hours=1), source="alpaca")
    assert stock.ok, stock.runs
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert conn.execute(
            "SELECT security_id, source_action_id, known_at FROM mergers ORDER BY known_at"
        ).fetchall() == [
            ("SEC_CLEAN_MERGER", "fixture-merger-cash-1", cash_stamp),
            ("SEC_DIV_CANCELLED", "fixture-merger-stock-1", stock_stamp),
        ]
    again = _run(settings, prices=prices, now=stock_stamp + timedelta(hours=1), source="alpaca")
    assert again.ok
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert conn.execute("SELECT count(*) FROM mergers").fetchone() == (2,)


def test_daily_run_before_a_mergers_stamp_stores_nothing(fixture_store_path: Path) -> None:
    from tradepartner.adapters.fixture_prices import FixturePriceSource
    from tradepartner.adapters.prices import announcement_date_known_at

    settings = Settings(_env_file=None, store={"path": str(fixture_store_path)})
    prices = FixturePriceSource(Path(__file__).parent / "fixtures" / "universe")
    with duckdb.connect(str(fixture_store_path)) as conn:
        conn.execute("DELETE FROM mergers")
    stamp = announcement_date_known_at(date(2018, 7, 25))
    run = _run(settings, prices=prices, now=stamp - timedelta(hours=1), source="alpaca")
    assert run.ok, run.runs
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert conn.execute("SELECT count(*) FROM mergers").fetchone() == (0,)


def test_actions_backfill_writes_a_symbol_less_cash_merger_once(
    fixture_store_path: Path,
) -> None:
    from alpaca.data.enums import CorporateActionsType

    from tradepartner.adapters.prices import announcement_date_known_at
    from tradepartner.ingest import ingest_actions_backfill

    settings = Settings(_env_file=None, store={"path": str(fixture_store_path)})
    asked: list[tuple[CorporateActionsType, ...]] = []

    def scan(types: Sequence[CorporateActionsType], start: date, end: date) -> dict[str, Any]:
        asked.append(tuple(types))
        return {
            "cash_mergers": [
                {
                    "id": "cash-2020-1",
                    "acquiree_symbol": "SPY",
                    "acquiree_cusip": "ACQ",
                    "rate": 12.5,
                    "effective_date": "2020-06-16",
                    "process_date": "2020-06-16",
                    "payable_date": "2020-06-17",
                }
            ]
        }

    now = datetime(2020, 7, 2, 20, tzinfo=UTC)
    kwargs: dict[str, Any] = {
        "since": date(2020, 6, 1),
        "through": date(2020, 6, 30),
        "clock": lambda: now,
        "scan": scan,
    }
    dry = ingest_actions_backfill(settings, dry_run=True, **kwargs)
    assert dry.runs[0].rows_added == 1
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert conn.execute(
            "SELECT count(*) FROM mergers WHERE security_id='SEC_SPY'"
        ).fetchone() == (0,)
    first = ingest_actions_backfill(settings, **kwargs)
    second = ingest_actions_backfill(settings, **kwargs)
    assert first.runs[0].rows_added == 1 and second.runs[0].rows_added == 0
    assert {"CASH_MERGER", "STOCK_MERGER", "STOCK_AND_CASH_MERGER"} <= {t.name for t in asked[0]}
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert conn.execute(
            "SELECT kind, cash_per_share, known_at FROM mergers WHERE security_id='SEC_SPY'"
        ).fetchall() == [("cash", 12.5, announcement_date_known_at(date(2020, 6, 16)))]


def test_store_price_source_delegates_mergers() -> None:
    from tradepartner.cli import StorePriceSource

    class Inner:
        last_actions_report = "report"

        def mergers(self, start: date, end: date) -> list[Any]:
            return [(start, end)]

    source = StorePriceSource(Settings(_env_file=None))
    assert source.last_actions_report is None
    source._inner = Inner()  # type: ignore[assignment]
    assert source.mergers(date(2020, 1, 1), date(2020, 1, 2)) == [
        (date(2020, 1, 1), date(2020, 1, 2))
    ]
    assert source.last_actions_report == "report"


def test_daily_run_after_the_acquirees_delisting_still_stores_its_merger(
    fixture_store_path: Path,
) -> None:
    """The request is symbol-less, so an acquiree delisted before the run's
    session (and so absent from the names asked for) is still stored."""
    from tradepartner.adapters.fixture_prices import FixturePriceSource
    from tradepartner.adapters.prices import announcement_date_known_at

    settings = Settings(_env_file=None, store={"path": str(fixture_store_path)})
    prices = FixturePriceSource(Path(__file__).parent / "fixtures" / "universe")
    with duckdb.connect(str(fixture_store_path)) as conn:
        conn.execute("DELETE FROM mergers")
        delisted = conn.execute(
            "SELECT effective_on FROM delistings WHERE security_id = 'SEC_CLEAN_MERGER'"
        ).fetchone()
    assert delisted is not None
    now = datetime(2018, 8, 10, 22, tzinfo=UTC)
    assert now.date() > delisted[0]
    run = _run(settings, prices=prices, now=now, source="alpaca")
    assert run.ok, run.runs
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert conn.execute(
            "SELECT security_id, known_at FROM mergers WHERE security_id = 'SEC_CLEAN_MERGER'"
        ).fetchall() == [("SEC_CLEAN_MERGER", announcement_date_known_at(date(2018, 7, 25)))]
        assert conn.execute(
            "SELECT count(*) FROM prices_daily WHERE security_id = 'SEC_CLEAN_MERGER' "
            "AND session = DATE '2018-08-10'"
        ).fetchone() == (0,)


def test_an_unresolved_merger_is_stored_by_a_later_run_with_the_same_stamp(
    fixture_store_path: Path,
) -> None:
    """A record the resolver could not place is not stored; once a later run's
    request returns it, it is stored at its own stamp, not at that run's clock."""
    from tradepartner.adapters.fixture_prices import FixturePriceSource
    from tradepartner.adapters.prices import announcement_date_known_at

    class Late(FixturePriceSource):
        answer = False

        last_actions_report: Any = None

        def mergers(self, start: date, end: date) -> list[Any]:
            from tradepartner.adapters.alpaca_prices import ActionsParse

            if self.answer:
                return super().mergers(start, end)
            self.last_actions_report = ActionsParse((), (("CLNM", date(2018, 7, 25)),), ())
            return []

    settings = Settings(_env_file=None, store={"path": str(fixture_store_path)})
    prices = Late(Path(__file__).parent / "fixtures" / "universe")
    with duckdb.connect(str(fixture_store_path)) as conn:
        conn.execute("DELETE FROM mergers")
    stamp = announcement_date_known_at(date(2018, 7, 25))
    first = _run(settings, prices=prices, now=stamp + timedelta(hours=1), source="alpaca")
    assert first.ok and "actions_unresolved=1" in first.runs[-1].message, first.runs
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert conn.execute("SELECT count(*) FROM mergers").fetchone() == (0,)
    prices.answer = True
    assert _run(settings, prices=prices, now=stamp + timedelta(days=3), source="alpaca").ok
    with duckdb.connect(str(fixture_store_path)) as conn:
        assert conn.execute("SELECT known_at FROM mergers").fetchall() == [(stamp,)]


def test_sec_form4_accession_write_is_atomic_idempotent_and_refuses_changes(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    xml = (
        Path(__file__).parent / "fixtures/edgar/sec_forms/form4_purchase_gift_indirect.xml"
    ).read_text()
    parsed = parse_form4(xml)
    accession = "0000320193-26-000123"
    accepted = datetime(2026, 9, 24, 21, 0, tzinfo=UTC)
    filing = SecFormFiling(
        accession,
        "4",
        accepted,
        date(2026, 9, 24),
        (parsed.issuer_cik,),
        parsed.filer_ciks,
        parsed.transactions,
    )
    write = ingest_module.write_sec_form_accession
    first = write(fixture_store, filing, ingested_at=accepted + timedelta(hours=1))
    assert first.added == len(parsed.filer_ciks) + len(parsed.transactions)
    identical = write(fixture_store, filing, ingested_at=accepted + timedelta(hours=2))
    assert (identical.added, identical.changed) == (0, 0)
    changed = replace(filing, accepted_at=accepted + timedelta(minutes=1))
    assert write(fixture_store, changed, ingested_at=accepted + timedelta(hours=2)).changed == 1
    assert fixture_store.execute(
        "SELECT DISTINCT known_at FROM sec_form4_transactions WHERE accession = ?", [accession]
    ).fetchall() == [(accepted,)]


def test_sec_form4_bulk_republication_keeps_identical_rows_and_refuses_changed_stamp(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    xml = (
        Path(__file__).parent / "fixtures/edgar/sec_forms/form4_purchase_gift_indirect.xml"
    ).read_text()
    parsed = parse_form4(xml)
    accepted = datetime(2026, 9, 24, 21, tzinfo=UTC)
    filing = SecFormFiling(
        "0000320193-26-000123",
        "4",
        accepted,
        date(2026, 9, 24),
        (parsed.issuer_cik,),
        parsed.filer_ciks,
        parsed.transactions,
    )
    write = ingest_module.write_sec_form_accession
    first = write(
        fixture_store,
        filing,
        ingested_at=accepted,
        source="sec_insider_bulk",
    )
    same = write(
        fixture_store,
        filing,
        ingested_at=accepted + timedelta(days=1),
        source="sec_insider_bulk",
    )
    changed = write(
        fixture_store,
        replace(filing, accepted_at=accepted + timedelta(minutes=1)),
        ingested_at=accepted + timedelta(days=1),
        source="sec_insider_bulk",
    )
    assert first.added > 0
    assert (same.added, same.changed) == (0, 0)
    assert (changed.added, changed.changed) == (0, 1)
    assert fixture_store.execute(
        "SELECT DISTINCT provenance FROM sec_form4_transactions WHERE accession = ?",
        [filing.accession],
    ).fetchall() == [("filing",)]


def test_form4_bulk_quarter_run_records_zip_sha_and_row_counts(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tradepartner.adapters.form4_route import Quarter

    parsed = parse_form4(
        (
            Path(__file__).parent / "fixtures/edgar/sec_forms/form4_purchase_gift_indirect.xml"
        ).read_text()
    )
    accepted = datetime(2026, 9, 24, 21, tzinfo=UTC)
    accession = "0000320193-26-000123"
    filed = date(2026, 9, 24)
    quarter = Quarter(2026, 3)
    filing = SecFormFiling(
        accession,
        "4",
        accepted,
        filed,
        (parsed.issuer_cik,),
        parsed.filer_ciks,
        parsed.transactions,
    )
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: accepted)
    row = UnstampedFiling(parsed.issuer_cik, "Issuer", "4", accession, filed)
    monkeypatch.setattr(source, "_rows", lambda *_: iter([((2026, 3), row)]))
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {})
    monkeypatch.setattr(
        ingest_module,
        "load_bulk_quarters",
        lambda *_args, **_kwargs: (
            {quarter: InsiderBulk({})},
            {quarter: "a" * 64},
            Counter(),
            frozenset(),
        ),
    )

    next_filing = [filing]

    def route(_rows, *, write_bulk, **_kwargs):
        tally = write_bulk(next_filing[0], quarter)
        counts = Counter({"sec_forms_changed": tally.changed})
        return BulkRouteResult(counts, 0, 0)

    monkeypatch.setattr(ingest_module, "run_form4_bulk_route", route)
    added, _message = ingest_module._write_form4_bulk(
        fixture_store, enabled, source, frozenset({parsed.issuer_cik}), accepted
    )
    assert added > 0
    runs = fixture_store.execute(
        "SELECT source, chunk_cursor, message FROM ingestion_runs WHERE source='sec_insider_bulk'"
    ).fetchall()
    assert len(runs) == 1
    assert runs[0][:2] == ("sec_insider_bulk", "2026q3")
    assert "zip_sha256=" + "a" * 64 in runs[0][2]
    assert "rows_added=" in runs[0][2]
    next_filing[0] = replace(filing, accepted_at=accepted + timedelta(minutes=1))
    _added, message = ingest_module._write_form4_bulk(
        fixture_store, enabled, source, frozenset({parsed.issuer_cik}), accepted + timedelta(days=1)
    )
    assert "sec_forms_changed: 1" in message
    assert "sec_forms_changed: 2" not in message


def test_form4_bulk_stamp_exclusions_are_counted_once_by_source(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tradepartner.adapters.form4_route import Quarter

    now = datetime(2026, 4, 2, tzinfo=UTC)
    filed = date(2026, 3, 31)
    accessions = ("0001577526-26-000036", "0001577526-26-000037")
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: now)
    rows = [UnstampedFiling(ACME, "Issuer", "4", accession, filed) for accession in accessions]
    monkeypatch.setattr(source, "_rows", lambda *_: iter(((2026, 1), row) for row in rows))
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {})
    monkeypatch.setattr(
        source,
        "_fetch_submissions",
        lambda _cik, wanted: SimpleNamespace(
            records={
                accession: SubmissionRecord(
                    accession, "4", "form4.xml", False, now, filing_date=filed
                )
                for accession in wanted
            }
        ),
    )

    def reject(_cik: str, accession: str, _filed: date) -> None:
        source.sec_forms_counts["clock_suspect" if accession == accessions[0] else "unstamped"] += 1
        return None

    monkeypatch.setattr(source, "_sec_stamped", reject)
    quarter = Quarter(2026, 1)
    monkeypatch.setattr(
        ingest_module,
        "load_bulk_quarters",
        lambda *_args, **_kwargs: (
            {quarter: InsiderBulk({})},
            {quarter: "a" * 64},
            Counter(),
            frozenset(),
        ),
    )
    added, message = ingest_module._write_form4_bulk(
        fixture_store, enabled, source, frozenset({ACME}), now
    )
    assert added == 0
    assert "sec_forms_unstamped" not in message
    assert source.sec_forms_counts == {"clock_suspect": 1, "unstamped": 1}


def test_form4_backfill_mode_only_on_explicit_edgar_backfill(settings: Settings) -> None:
    observed: list[bool] = []

    def work(_conn: duckdb.DuckDBPyConnection, _run_id: str) -> tuple[int, str]:
        observed.append(ingest_module._FORM4_BACKFILL.get())
        return 0, "mode observed"

    for name, mode in (("edgar", "ingest"), ("alpaca", "backfill"), ("edgar", "backfill")):
        ingest_module._run_source(
            name, work, settings, NOW, lambda: NOW, "test", dry_run=True, mode=mode
        )
    assert observed == [False, False, True]
    assert not ingest_module._FORM4_BACKFILL.get()


def test_form4_bulk_ingest_call_is_disabled_by_default_and_windowed_at_night(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off: never called. On: the nightly's final chunk calls it with the current
    window only (#4096; until then the nightly had no Form 4 path at all), the
    backfill's EDGAR chunk with the whole history (no window)."""
    from tradepartner.adapters import edgar_source
    from tradepartner.backfill import backfill

    calls: list[datetime] = []
    windows: list[object] = []

    def bulk_call(
        _conn: duckdb.DuckDBPyConnection,
        _settings: Settings,
        _source: FixtureFilingSource,
        _subjects: frozenset[str],
        now: datetime,
        *,
        provenance: object = None,
        window: object = None,
    ) -> tuple[int, str]:
        assert provenance is None  # the archive is off in this test
        calls.append(now)
        windows.append(window)
        return 0, "Form 4 bulk called"

    monkeypatch.setattr(edgar_source, "EdgarFilingSource", FixtureFilingSource)
    monkeypatch.setattr(ingest_module, "_write_form4_bulk", bulk_call)
    source = _filings()
    source._client = httpx.Client()  # type: ignore[attr-defined]
    source.requests = 0  # type: ignore[attr-defined]
    off = backfill(
        settings,
        prices=_Prices(),
        filings=source,
        since=SESSION,
        source="edgar",
        clock=lambda: NOW,
    )
    assert off.ok and calls == []
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    ordinary = _run(enabled, filings=source, source="edgar")
    assert ordinary.ok and len(calls) == 1
    assert windows == [ingest_module.FilingWindow(SESSION - timedelta(days=7))]
    assert [run.source for run in ordinary.runs] == ["edgar", "sec_forms"]
    assert "Form 4 bulk called" in ordinary.runs[-1].message
    calls.clear()
    windows.clear()
    on = backfill(
        enabled,
        prices=_Prices(),
        filings=source,
        since=SESSION,
        source="edgar",
        clock=lambda: NOW,
    )
    assert on.ok and calls == [NOW] and windows == [None]
    assert "Form 4 bulk called" in on.runs[0].message


def test_form4_bulk_ingest_refuses_plan_over_budget_before_writes(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tradepartner.adapters.form4_route import Quarter

    events = settings.events.model_copy(
        update={"sec_forms_enabled": True, "sec_forms_max_requests": 1}
    )
    limited = settings.model_copy(update={"events": events})
    now = datetime(2026, 4, 1, tzinfo=UTC)
    source = EdgarFilingSource(limited, client=httpx.Client(), clock=lambda: now)
    accession = "0001577526-26-000036"
    row = UnstampedFiling(ACME, "ACME", "4", accession, date(2026, 3, 31))
    monkeypatch.setattr(source, "_rows", lambda *_: iter([((2026, 1), row)]))
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {})
    monkeypatch.setattr(
        ingest_module,
        "load_bulk_quarters",
        lambda *_args, **_kwargs: (
            {Quarter(2026, 1): InsiderBulk({})},
            {Quarter(2026, 1): "digest"},
            {},
            frozenset(),
        ),
    )
    added, message = ingest_module._write_form4_bulk(
        fixture_store, limited, source, frozenset({ACME}), now
    )
    assert added == 0
    assert "sec_forms_budget_refused: 1" in message
    assert "plan" in message
    assert fixture_store.execute("SELECT count(*) FROM sec_filing_events").fetchone() == (0,)


def test_form4_bulk_ingest_old_quarter_404_writes_nothing(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tradepartner.adapters.form4_route import Quarter

    events = settings.events.model_copy(
        update={"sec_forms_enabled": True, "sec_forms_max_requests": 1}
    )
    enabled = settings.model_copy(update={"events": events})
    now = datetime(2026, 10, 29, tzinfo=UTC)
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: now)
    row = UnstampedFiling(ACME, "ACME", "4", "0001577526-26-000036", date(2026, 3, 31))
    monkeypatch.setattr(source, "_rows", lambda *_: iter([((2026, 1), row)]))
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {})
    monkeypatch.setattr(
        ingest_module,
        "load_bulk_quarters",
        lambda *_args, **_kwargs: ({Quarter(2026, 1): None}, {}, {}, frozenset()),
    )
    added, message = ingest_module._write_form4_bulk(
        fixture_store, enabled, source, frozenset({ACME}), now
    )
    assert added == 0
    assert "sec_forms_bulk_quarter_missing: 1" in message
    assert "1 remaining" in message
    assert fixture_store.execute("SELECT count(*) FROM sec_filing_events").fetchone() == (0,)


def test_form4_bulk_ingest_chooses_issuer_index_row_even_if_owner_is_first(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tradepartner.adapters.form4_route import Quarter

    events = settings.events.model_copy(update={"sec_forms_enabled": True})
    enabled = settings.model_copy(update={"events": events})
    now = datetime(2026, 4, 1, tzinfo=UTC)
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: now)
    accession = "0001577526-26-000036"
    issuer = "0001577526"
    owner = "0000873860"
    rows = [
        UnstampedFiling(owner, "Owner", "4", accession, date(2026, 3, 31)),
        UnstampedFiling(issuer, "Issuer", "4", accession, date(2026, 4, 1)),
    ]
    monkeypatch.setattr(source, "_rows", lambda *_: iter([((2026, 1), row) for row in rows]))
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {accession: object()})
    bulk = InsiderBulk(
        {
            accession: BulkAccession(
                accession, "4", date(2026, 3, 31), issuer, (owner,), (), 0, (), False, False
            )
        }
    )
    monkeypatch.setattr(
        ingest_module,
        "load_bulk_quarters",
        lambda *_args, **_kwargs: (
            {Quarter(2026, 1): bulk},
            {Quarter(2026, 1): "digest"},
            Counter(),
            frozenset(),
        ),
    )
    captured: list[tuple[str, str, str, date]] = []
    routed_quarters: list[dict[str, Quarter]] = []

    def record(accessions: Iterable[tuple[str, str, str, date]], **_kwargs: Any) -> BulkRouteResult:
        captured.extend(accessions)
        routed_quarters.append(dict(_kwargs["accession_quarters"]))
        return BulkRouteResult(Counter(), 0, 0)

    monkeypatch.setattr(ingest_module, "run_form4_bulk_route", record)
    ingest_module._write_form4_bulk(fixture_store, enabled, source, frozenset({issuer, owner}), now)
    assert captured == [(accession, issuer, "4", date(2026, 4, 1))]
    assert routed_quarters == [{accession: Quarter(2026, 1)}]
    captured.clear()
    ingest_module._write_form4_bulk(fixture_store, enabled, source, frozenset({owner}), now)
    assert captured == []


def test_form4_bulk_changed_zip_fails_quarter_closed(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tradepartner.adapters.form4_route import Quarter

    quarter = Quarter(2026, 1)
    now = datetime(2026, 4, 2, tzinfo=UTC)
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: now)
    row = UnstampedFiling(ACME, "ACME", "4", "0001577526-26-000036", date(2026, 3, 31))
    monkeypatch.setattr(source, "_rows", lambda *_: iter([((2026, 1), row)]))
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {})
    reads: list[bool] = []

    def load(_quarters: Iterable[Quarter], **kwargs: Any) -> Any:
        second = kwargs.get("revalidate") is False
        reads.append(second)
        return (
            {quarter: InsiderBulk({})},
            {quarter: "b" * 64 if second else "a" * 64},
            Counter(),
            frozenset(),
        )

    monkeypatch.setattr(ingest_module, "load_bulk_quarters", load)
    added, message = ingest_module._write_form4_bulk(
        fixture_store, enabled, source, frozenset({ACME}), now
    )
    assert reads == [False, True]
    assert added == 0 and "1 remaining" in message
    assert "sec_forms_bulk_unreadable: 1" in message
    assert fixture_store.execute("SELECT count(*) FROM sec_filing_events").fetchone() == (0,)


def test_form4_bulk_budget_stop_counts_later_quarter_rows(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tradepartner.adapters.form4_route import Quarter

    now = datetime(2026, 7, 2, tzinfo=UTC)
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: now)
    rows = [
        UnstampedFiling(ACME, "ACME", "4", f"0001577526-26-0000{i:02d}", filed)
        for i, filed in enumerate((date(2026, 3, 31), date(2026, 4, 1), date(2026, 4, 2)))
    ]
    monkeypatch.setattr(
        source,
        "_rows",
        lambda *_: iter([((r.filed_on.year, 1 if r.filed_on.month == 3 else 2), r) for r in rows]),
    )
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {})

    def load(quarters: Iterable[Quarter], **_kwargs: Any) -> Any:
        quarter = next(iter(quarters))
        return {quarter: InsiderBulk({})}, {quarter: "a" * 64}, Counter(), frozenset()

    monkeypatch.setattr(ingest_module, "load_bulk_quarters", load)
    calls = 0

    def route(_rows: Iterable[Any], **_kwargs: Any) -> BulkRouteResult:
        nonlocal calls
        calls += 1
        return BulkRouteResult(Counter({"sec_forms_budget_stopped": 1}), 0, 1)

    monkeypatch.setattr(ingest_module, "run_form4_bulk_route", route)
    added, message = ingest_module._write_form4_bulk(
        fixture_store, enabled, source, frozenset({ACME}), now
    )
    assert added == 0 and calls == 1
    assert "3 remaining" in message


def _three_quarter_bulk_run(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    route: Callable[..., BulkRouteResult],
) -> tuple[int, str, dict[str, tuple[str, int, str]]]:
    """One bulk run over 2026q1 (one row), 2026q2 (one) and 2026q3 (two) with `route`
    in place of the route; returns the run's figures and each quarter's run row."""
    from tradepartner.adapters.form4_route import Quarter

    now = datetime(2026, 10, 2, tzinfo=UTC)
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: now)
    filed = (date(2026, 3, 31), date(2026, 5, 1), date(2026, 8, 3), date(2026, 8, 4))
    rows = [
        UnstampedFiling(ACME, "ACME", "4", f"0001577526-26-0000{i:02d}", day)
        for i, day in enumerate(filed)
    ]
    monkeypatch.setattr(
        source,
        "_rows",
        lambda *_: iter([((r.filed_on.year, (r.filed_on.month - 1) // 3 + 1), r) for r in rows]),
    )
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {})

    def load(quarters: Iterable[Quarter], **_kwargs: Any) -> Any:
        quarter = next(iter(quarters))
        return {quarter: InsiderBulk({})}, {quarter: "a" * 64}, Counter(), frozenset()

    monkeypatch.setattr(ingest_module, "load_bulk_quarters", load)
    monkeypatch.setattr(ingest_module, "run_form4_bulk_route", route)
    added, message = ingest_module._write_form4_bulk(
        fixture_store, enabled, source, frozenset({ACME}), now
    )
    runs = {
        cursor: (status, rows_added, run_message)
        for cursor, status, rows_added, run_message in fixture_store.execute(
            "SELECT chunk_cursor, status, rows_added, message FROM ingestion_runs "
            "WHERE source = 'sec_insider_bulk'"
        ).fetchall()
    }
    return added, message, runs


def test_form4_bulk_quarter_rows_carry_their_own_remaining_and_status(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2728: a complete quarter reads `ok` with its own `remaining=0`; a budget stop
    leaves its quarter and every unreached one `partial` with their own counts."""
    from tradepartner.adapters.form4_route import Quarter

    def route(rows: Iterable[tuple[str, str, str, date]], **kwargs: Any) -> BulkRouteResult:
        quarter = kwargs["accession_quarters"][next(iter(rows))[0]]
        if quarter == Quarter(2026, 1):
            return BulkRouteResult(Counter(), 0, 0)
        return BulkRouteResult(Counter({"sec_forms_budget_stopped": 1}), 0, 1)

    added, message, runs = _three_quarter_bulk_run(fixture_store, settings, monkeypatch, route)
    assert added == 0 and "3 remaining" in message
    assert {cursor: status for cursor, (status, _, _) in runs.items()} == {
        "2026q1": "ok",
        "2026q2": "partial",
        "2026q3": "partial",
    }
    fields_by_quarter = {
        cursor: ingest_module._bulk_run_fields(run_message)
        for cursor, (_, _, run_message) in runs.items()
    }
    assert {cursor: f["remaining"] for cursor, f in fields_by_quarter.items()} == {
        "2026q1": "0",
        "2026q2": "1",
        "2026q3": "2",
    }
    assert all(f["quarter"] == cursor for cursor, f in fields_by_quarter.items())
    assert all(f["run_remaining"] == "3" for f in fields_by_quarter.values())
    # The planner's reader still finds the digests in the new message.
    assert fields_by_quarter["2026q1"]["checked_sha256"] == "a" * 64
    assert fields_by_quarter["2026q2"]["zip_sha256"] == "a" * 64
    assert fields_by_quarter["2026q2"]["checked_sha256"] == "none"


def test_form4_bulk_quarter_rows_change_only_the_run_rows_not_the_store(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2728, no look-ahead: per-quarter reporting writes the same facts a direct write
    would, each at its acceptance time, and nothing for an unfinished quarter."""
    from tradepartner.adapters.form4_route import Quarter

    accepted = datetime(2026, 3, 31, 21, tzinfo=UTC)
    filing = SecFormFiling(
        "0001577526-26-000000", "4", accepted, date(2026, 3, 31), (ACME,), (ACME,), ()
    )

    def route(rows: Iterable[tuple[str, str, str, date]], **kwargs: Any) -> BulkRouteResult:
        quarter = kwargs["accession_quarters"][next(iter(rows))[0]]
        if quarter == Quarter(2026, 1):
            kwargs["write_bulk"](filing, quarter)
            return BulkRouteResult(Counter(), 0, 0)
        return BulkRouteResult(Counter(), 0, len(list(rows)))

    columns = "accession, form, accepted_at, known_at, filed_date, subject_cik, filer_cik"
    before = fixture_store.execute(f"SELECT {columns} FROM sec_filing_events").fetchall()
    _added, _message, runs = _three_quarter_bulk_run(fixture_store, settings, monkeypatch, route)
    after = fixture_store.execute(f"SELECT {columns} FROM sec_filing_events").fetchall()
    direct = duckdb.connect(":memory:")
    init_schema(direct)
    ingest_module.write_sec_form_accession(
        direct, filing, ingested_at=datetime(2026, 10, 2, tzinfo=UTC), source="sec_insider_bulk"
    )
    assert (
        sorted(set(after) - set(before))
        == direct.execute(f"SELECT {columns} FROM sec_filing_events").fetchall()
    )
    assert all(row[3] == accepted for row in set(after) - set(before))
    assert runs["2026q1"][0] == "ok" and runs["2026q3"][0] == "partial"


def test_form4_bulk_unreached_quarter_keeps_previous_checked_digest(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tradepartner.adapters.form4_route import Quarter

    now = datetime(2026, 7, 2, tzinfo=UTC)
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: now)
    early = UnstampedFiling(ACME, "ACME", "4", "0001577526-26-000036", date(2026, 3, 31))
    later = UnstampedFiling(ACME, "ACME", "4", "0001577526-26-000037", date(2026, 4, 1))
    monkeypatch.setattr(source, "_rows", lambda *_: iter([((2026, 1), early), ((2026, 2), later)]))
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {})
    ingest_module.write_sec_form_accession(
        fixture_store,
        SecFormFiling(later.accession, "4", now, later.filed_on, (ACME,), (ACME,), ()),
        ingested_at=now,
        source="sec_insider_bulk",
    )
    fixture_store.execute(
        "INSERT INTO ingestion_runs "
        "(run_id, started_at, finished_at, status, source, mode, rows_added, "
        "chunk_cursor, message) "
        "VALUES ('older', ?, ?, 'ok', 'sec_insider_bulk', 'backfill', 0, '2026q2', ?)",
        [now - timedelta(days=1), now - timedelta(days=1), f"zip_sha256={'a' * 64}"],
    )

    def load(quarters: Iterable[Quarter], **_kwargs: Any) -> Any:
        quarter = next(iter(quarters))
        return {quarter: InsiderBulk({})}, {quarter: "b" * 64}, Counter(), frozenset()

    monkeypatch.setattr(ingest_module, "load_bulk_quarters", load)
    routed: list[tuple[Quarter, frozenset[str]]] = []
    stop = True

    def route(rows: Iterable[tuple[str, str, str, date]], **kwargs: Any) -> BulkRouteResult:
        quarter = kwargs["accession_quarters"][next(iter(rows))[0]]
        routed.append((quarter, kwargs["skip_accessions"]))
        if stop:
            return BulkRouteResult(Counter({"sec_forms_budget_stopped": 1}), 0, 1)
        return BulkRouteResult(Counter(), 0, 0)

    monkeypatch.setattr(ingest_module, "run_form4_bulk_route", route)
    ingest_module._write_form4_bulk(fixture_store, enabled, source, frozenset({ACME}), now)
    assert [quarter for quarter, _ in routed] == [Quarter(2026, 1)]
    partial_message = fixture_store.execute(
        "SELECT message FROM ingestion_runs WHERE source='sec_insider_bulk' "
        "AND chunk_cursor='2026q2' ORDER BY finished_at DESC LIMIT 1"
    ).fetchone()[0]
    assert f"zip_sha256={'b' * 64}" in partial_message
    assert f"checked_sha256={'a' * 64}" in partial_message

    stop = False
    routed.clear()
    ingest_module._write_form4_bulk(
        fixture_store, enabled, source, frozenset({ACME}), now + timedelta(minutes=1)
    )
    assert [quarter for quarter, _ in routed] == [Quarter(2026, 1), Quarter(2026, 2)]
    assert later.accession not in routed[1][1]


def test_form4_bulk_order_mismatch_quarter_keeps_previous_checked_digest(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2685: a quarter the route skipped on an order mismatch was not checked."""
    from tradepartner.adapters.form4_route import Quarter

    now = datetime(2026, 7, 2, tzinfo=UTC)
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: now)
    filing = UnstampedFiling(ACME, "ACME", "4", "0001577526-26-000038", date(2026, 4, 1))
    monkeypatch.setattr(source, "_rows", lambda *_: iter([((2026, 2), filing)]))
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {})
    ingest_module.write_sec_form_accession(
        fixture_store,
        SecFormFiling(filing.accession, "4", now, filing.filed_on, (ACME,), (ACME,), ()),
        ingested_at=now,
        source="sec_insider_bulk",
    )
    fixture_store.execute(
        "INSERT INTO ingestion_runs "
        "(run_id, started_at, finished_at, status, source, mode, rows_added, "
        "chunk_cursor, message) "
        "VALUES ('older', ?, ?, 'ok', 'sec_insider_bulk', 'backfill', 0, '2026q2', ?)",
        [now - timedelta(days=1), now - timedelta(days=1), f"zip_sha256={'a' * 64}"],
    )

    def load(quarters: Iterable[Quarter], **_kwargs: Any) -> Any:
        quarter = next(iter(quarters))
        return {quarter: InsiderBulk({})}, {quarter: "b" * 64}, Counter(), frozenset()

    monkeypatch.setattr(ingest_module, "load_bulk_quarters", load)
    monkeypatch.setattr(
        ingest_module,
        "run_form4_bulk_route",
        lambda rows, **_kwargs: BulkRouteResult(
            Counter({"sec_forms_bulk_order_mismatch": 1}), 0, len(list(rows))
        ),
    )
    ingest_module._write_form4_bulk(fixture_store, enabled, source, frozenset({ACME}), now)
    message = fixture_store.execute(
        "SELECT message FROM ingestion_runs WHERE source='sec_insider_bulk' "
        "AND chunk_cursor='2026q2' ORDER BY finished_at DESC LIMIT 1"
    ).fetchone()[0]
    assert f"zip_sha256={'b' * 64}" in message
    assert f"checked_sha256={'a' * 64}" in message


@pytest.mark.parametrize("failure", ["stamp", "xml"])
def test_form4_bulk_failed_stored_accession_keeps_previous_checked_digest(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    from tradepartner.adapters.form4_route import Quarter

    now = datetime(2026, 7, 2, tzinfo=UTC)
    filed = date(2026, 4, 1)
    accession = "0001577526-26-000038"
    quarter = Quarter(2026, 2)
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: now)
    row = UnstampedFiling(ACME, "ACME", "4", accession, filed)
    filing = SecFormFiling(accession, "4", now, filed, (ACME,), (ACME,), ())
    ingest_module.write_sec_form_accession(
        fixture_store, filing, ingested_at=now, source="sec_insider_bulk"
    )
    fixture_store.execute(
        "INSERT INTO ingestion_runs "
        "(run_id, started_at, finished_at, status, source, mode, rows_added, "
        "chunk_cursor, message) "
        "VALUES ('older', ?, ?, 'ok', 'sec_insider_bulk', 'backfill', 0, '2026q2', ?)",
        [now - timedelta(days=1), now - timedelta(days=1), f"zip_sha256={'a' * 64}"],
    )
    monkeypatch.setattr(source, "_rows", lambda *_: iter([((2026, 2), row)]))
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {})
    monkeypatch.setattr(
        ingest_module,
        "load_bulk_quarters",
        lambda *_args, **_kwargs: (
            {quarter: InsiderBulk({})},
            {quarter: "b" * 64},
            Counter(),
            frozenset(),
        ),
    )
    monkeypatch.setattr(
        source,
        "_fetch_submissions",
        lambda *_args: SimpleNamespace(
            records={
                accession: SubmissionRecord(
                    accession, "4", "form4.xml", False, now, filing_date=filed
                )
            }
        ),
    )
    failed = True
    attempts: list[str] = []

    def stamped(*_args: Any) -> Any:
        attempts.append("stamp")
        return None if failed and failure == "stamp" else SimpleNamespace(accepted_at=now)

    def xml(*_args: Any) -> SecFormFiling | None:
        attempts.append("xml")
        return None if failed and failure == "xml" else filing

    monkeypatch.setattr(source, "_sec_stamped", stamped)
    monkeypatch.setattr(source, "sec_form4_accession", xml)
    ingest_module._write_form4_bulk(fixture_store, enabled, source, frozenset({ACME}), now)
    message = fixture_store.execute(
        "SELECT message FROM ingestion_runs WHERE source='sec_insider_bulk' "
        "AND chunk_cursor='2026q2' ORDER BY finished_at DESC LIMIT 1"
    ).fetchone()[0]
    assert f"checked_sha256={'a' * 64}" in message

    failed = False
    attempts.clear()
    ingest_module._write_form4_bulk(
        fixture_store, enabled, source, frozenset({ACME}), now + timedelta(minutes=1)
    )
    assert attempts == ["stamp", "xml"]


def test_form4_bulk_stored_accession_without_zip_is_not_skipped(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 7, 2, tzinfo=UTC)
    filed = date(2026, 7, 1)
    accession = "0001577526-26-000038"
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: now)
    row = UnstampedFiling(ACME, "ACME", "4", accession, filed)
    ingest_module.write_sec_form_accession(
        fixture_store,
        SecFormFiling(accession, "4", now, filed, (ACME,), (ACME,), ()),
        ingested_at=now,
        source="sec_insider_bulk",
    )
    monkeypatch.setattr(source, "_rows", lambda *_: iter([((2026, 3), row)]))
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {})
    monkeypatch.setattr(
        ingest_module,
        "load_bulk_quarters",
        lambda *_args, **_kwargs: ({}, {}, Counter(), frozenset()),
    )
    routed: list[frozenset[str]] = []

    def route(_rows: Iterable[Any], **kwargs: Any) -> BulkRouteResult:
        routed.append(kwargs["skip_accessions"])
        return BulkRouteResult(Counter(), 0, 0)

    monkeypatch.setattr(ingest_module, "run_form4_bulk_route", route)
    ingest_module._write_form4_bulk(fixture_store, enabled, source, frozenset({ACME}), now)
    assert accession not in routed[0]


def test_form4_bulk_new_failure_does_not_hold_checked_digest(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tradepartner.adapters.form4_route import Quarter

    now = datetime(2026, 7, 2, tzinfo=UTC)
    filed = date(2026, 4, 1)
    stored_accession = "0001577526-26-000038"
    new_accession = "0001577526-26-000039"
    quarter = Quarter(2026, 2)
    filing = SecFormFiling(stored_accession, "4", now, filed, (ACME,), (ACME,), ())
    ingest_module.write_sec_form_accession(
        fixture_store, filing, ingested_at=now, source="sec_insider_bulk"
    )
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: now)
    rows = [
        UnstampedFiling(ACME, "ACME", "4", accession, filed)
        for accession in (stored_accession, new_accession)
    ]
    monkeypatch.setattr(source, "_rows", lambda *_: iter([((2026, 2), row) for row in rows]))
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {})
    monkeypatch.setattr(
        ingest_module,
        "load_bulk_quarters",
        lambda *_args, **_kwargs: (
            {quarter: InsiderBulk({})},
            {quarter: "b" * 64},
            Counter(),
            frozenset(),
        ),
    )
    skipped: list[frozenset[str]] = []

    def route(_rows: Iterable[Any], **kwargs: Any) -> BulkRouteResult:
        skipped.append(kwargs["skip_accessions"])
        if stored_accession not in kwargs["skip_accessions"]:
            kwargs["write_bulk"](filing, quarter)
        return BulkRouteResult(Counter(), 0, 1)

    monkeypatch.setattr(ingest_module, "run_form4_bulk_route", route)
    ingest_module._write_form4_bulk(fixture_store, enabled, source, frozenset({ACME}), now)
    message = fixture_store.execute(
        "SELECT message FROM ingestion_runs WHERE source='sec_insider_bulk' "
        "AND chunk_cursor='2026q2' ORDER BY finished_at DESC LIMIT 1"
    ).fetchone()[0]
    assert f"checked_sha256={'b' * 64}" in message
    ingest_module._write_form4_bulk(
        fixture_store, enabled, source, frozenset({ACME}), now + timedelta(minutes=1)
    )
    assert stored_accession in skipped[1]
    assert new_accession not in skipped[1]


def test_form4_bulk_cross_route_comparison_never_rewrites_xml(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tradepartner.adapters.form4_route import Quarter

    xml = (
        Path(__file__).parent / "fixtures/edgar/sec_forms/form4_purchase_gift_indirect.xml"
    ).read_text()
    parsed = parse_form4(xml)
    accession = "0000320193-26-000123"
    filed = date(2026, 9, 24)
    accepted = datetime(2026, 9, 24, 21, tzinfo=UTC)
    filing = SecFormFiling(
        accession,
        "4",
        accepted,
        filed,
        (parsed.issuer_cik,),
        parsed.filer_ciks,
        parsed.transactions,
    )
    assert (
        ingest_module.write_sec_form_accession(
            fixture_store, filing, ingested_at=accepted, source="sec_form4_xml"
        ).added
        > 0
    )
    events = settings.events.model_copy(update={"sec_forms_enabled": True})
    enabled = settings.model_copy(update={"events": events})
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: accepted)
    row = UnstampedFiling(parsed.issuer_cik, "Issuer", "4", accession, filed)
    monkeypatch.setattr(source, "_rows", lambda *_: iter([((2026, 3), row)]))
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {})
    facts = BulkAccession(
        accession,
        "4",
        filed,
        parsed.issuer_cik,
        parsed.filer_ciks,
        parsed.transactions,
        0,
        (),
        False,
        False,
    )
    current = {Quarter(2026, 3): InsiderBulk({accession: facts})}
    monkeypatch.setattr(
        ingest_module,
        "load_bulk_quarters",
        lambda *_args, **_kwargs: (current, {Quarter(2026, 3): "hash"}, Counter(), frozenset()),
    )
    added, message = ingest_module._write_form4_bulk(
        fixture_store, enabled, source, frozenset({parsed.issuer_cik}), accepted
    )
    assert added == 0
    assert "sec_forms_bulk_xml_disagree" not in message
    changed = replace(parsed.transactions[0], security_title="Changed title")
    current[Quarter(2026, 3)] = InsiderBulk(
        {accession: replace(facts, transactions=(changed, *facts.transactions[1:]))}
    )
    added, message = ingest_module._write_form4_bulk(
        fixture_store, enabled, source, frozenset({parsed.issuer_cik}), accepted
    )
    assert added == 0
    assert "sec_forms_bulk_xml_disagree: 1" in message
    assert fixture_store.execute(
        "SELECT DISTINCT source FROM sec_form4_transactions WHERE accession = ?", [accession]
    ).fetchall() == [("sec_form4_xml",)]


@pytest.mark.parametrize(
    "partial_digest, routed, multi_owner, multi_owner_xml",
    [
        ("a" * 64, False, False, True),
        ("b" * 64, True, False, True),
        ("none", True, False, True),
        ("", True, False, True),
        (None, True, False, True),
        ("b" * 64, False, True, True),
        ("b" * 64, True, True, False),
    ],
)
def test_form4_bulk_partial_run_skips_matching_digest_or_stored_multi_owner(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    partial_digest: str | None,
    routed: bool,
    multi_owner: bool,
    multi_owner_xml: bool,
) -> None:
    from tradepartner.adapters.form4_route import Quarter

    parsed = parse_form4(
        (
            Path(__file__).parent / "fixtures/edgar/sec_forms/form4_purchase_gift_indirect.xml"
        ).read_text()
    )
    accession = "0000320193-26-000123"
    filed = date(2026, 9, 24)
    accepted = datetime(2026, 9, 24, 21, tzinfo=UTC)
    quarter = Quarter(2026, 3)
    filing = SecFormFiling(
        accession,
        "4",
        accepted,
        filed,
        (parsed.issuer_cik,),
        parsed.filer_ciks,
        parsed.transactions,
    )
    ingest_module.write_sec_form_accession(
        fixture_store, filing, ingested_at=accepted, source="sec_insider_bulk"
    )
    # The latest run controls the digest, even when an older ok run exists.
    for run_id, status, digest, finished in (
        ("older", "ok", "b" * 64 if not routed else "a" * 64, accepted),
        ("latest", "partial", partial_digest, accepted + timedelta(minutes=1)),
    ):
        fixture_store.execute(
            "INSERT INTO ingestion_runs "
            "(run_id, started_at, finished_at, status, source, mode, rows_added, "
            "chunk_cursor, message) "
            "VALUES (?, ?, ?, ?, 'sec_insider_bulk', 'backfill', 0, '2026q3', ?)",
            [
                run_id,
                finished,
                finished,
                status,
                f"zip_sha256={digest}; remaining=1" if digest else digest,
            ],
        )
    enabled = settings.model_copy(
        update={
            "events": settings.events.model_copy(
                update={"sec_forms_enabled": True, "form4_multi_owner_xml": multi_owner_xml}
            )
        }
    )
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: accepted)
    row = UnstampedFiling(parsed.issuer_cik, "Issuer", "4", accession, filed)
    monkeypatch.setattr(source, "_rows", lambda *_: iter([((2026, 3), row)]))
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {})
    calls: list[str] = []

    def submissions(_cik: str, accessions: set[str]) -> SimpleNamespace:
        calls.extend(f"submissions:{item}" for item in accessions)
        return SimpleNamespace(records={})

    def stamped(_cik: str, item: str, _filed: date) -> None:
        calls.append(f"stamp:{item}")

    monkeypatch.setattr(source, "_fetch_submissions", submissions)
    monkeypatch.setattr(source, "_sec_stamped", stamped)
    facts = BulkAccession(
        accession,
        "4",
        filed,
        parsed.issuer_cik,
        (*parsed.filer_ciks, "0000000002") if multi_owner else parsed.filer_ciks,
        parsed.transactions,
        0,
        (),
        False,
        False,
    )
    monkeypatch.setattr(
        ingest_module,
        "load_bulk_quarters",
        lambda *_args, **_kwargs: (
            {quarter: InsiderBulk({accession: facts})},
            {quarter: "a" * 64},
            Counter(),
            frozenset(),
        ),
    )

    added, message = ingest_module._write_form4_bulk(
        fixture_store, enabled, source, frozenset({parsed.issuer_cik}), accepted
    )
    assert added == 0
    assert calls == ([f"submissions:{accession}", f"stamp:{accession}"] if routed else [])
    assert ("1 remaining" in message) is routed
    assert ("sec_forms_bulk_multi_owner_stored: 1" in message) is (multi_owner and multi_owner_xml)
    latest_run = fixture_store.execute(
        "SELECT message FROM ingestion_runs WHERE source = 'sec_insider_bulk' "
        "AND message LIKE '%sec_forms_bulk_multi_owner_stored=%' LIMIT 1"
    ).fetchone()
    assert latest_run is not None
    assert ("sec_forms_bulk_multi_owner_stored=1" in latest_run[0]) is (
        multi_owner and multi_owner_xml
    )


def test_form4_bulk_planner_reads_stored_xml_rows_once_per_quarter(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2681: a rerun's parity check must not scan the table once per stored accession."""
    from tradepartner.adapters.form4_route import Quarter

    parsed = parse_form4(
        (
            Path(__file__).parent / "fixtures/edgar/sec_forms/form4_purchase_gift_indirect.xml"
        ).read_text()
    )
    filed = date(2026, 9, 24)
    accepted = datetime(2026, 9, 24, 21, tzinfo=UTC)
    accessions = sorted(f"0000320193-26-{number:06d}" for number in range(30))
    for accession in accessions:
        filing = SecFormFiling(
            accession,
            "4",
            accepted,
            filed,
            (parsed.issuer_cik,),
            parsed.filer_ciks,
            parsed.transactions,
        )
        ingest_module.write_sec_form_accession(
            fixture_store, filing, ingested_at=accepted, source="sec_form4_xml"
        )
    events = settings.events.model_copy(update={"sec_forms_enabled": True})
    enabled = settings.model_copy(update={"events": events})
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: accepted)
    rows = [
        ((2026, 3), UnstampedFiling(parsed.issuer_cik, "Issuer", "4", accession, filed))
        for accession in accessions
    ]
    monkeypatch.setattr(source, "_rows", lambda *_: iter(rows))
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {})
    current = {
        Quarter(2026, 3): InsiderBulk(
            {
                accession: BulkAccession(
                    accession,
                    "4",
                    filed,
                    parsed.issuer_cik,
                    parsed.filer_ciks,
                    parsed.transactions,
                    0,
                    (),
                    False,
                    False,
                )
                for accession in accessions
            }
        )
    }
    monkeypatch.setattr(
        ingest_module,
        "load_bulk_quarters",
        lambda *_args, **_kwargs: (current, {Quarter(2026, 3): "hash"}, Counter(), frozenset()),
    )

    class CountingConnection:
        def __init__(self) -> None:
            self.reads = 0

        def execute(self, query: str, *args: Any) -> duckdb.DuckDBPyConnection:
            if "FROM sec_form4_transactions WHERE accession" in query:
                self.reads += 1
            return fixture_store.execute(query, *args)

        def __getattr__(self, name: str) -> Any:
            return getattr(fixture_store, name)

    counting = CountingConnection()
    added, message = ingest_module._write_form4_bulk(
        counting,  # type: ignore[arg-type]
        enabled,
        source,
        frozenset({parsed.issuer_cik}),
        accepted,
    )
    assert added == 0
    assert "sec_forms_bulk_xml_disagree" not in message
    assert counting.reads == 1


def test_sec_ownership_amendment_coexists_and_filer_only_index_creates_no_security(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    accepted = datetime(2026, 9, 24, 21, 0, tzinfo=UTC)
    original = SecFormFiling(
        "0000950123-26-000001",
        "SC 13D",
        accepted,
        date(2026, 9, 24),
        ("0000111111",),
        ("0000222222",),
    )
    amendment = replace(
        original,
        accession="0000950123-26-000002",
        form="SC 13D/A",
        accepted_at=accepted + timedelta(hours=1),
    )
    assert (
        ingest_module.write_sec_form_accession(
            fixture_store, original, ingested_at=accepted + timedelta(hours=2)
        ).added
        == 1
    )
    assert (
        ingest_module.write_sec_form_accession(
            fixture_store, amendment, ingested_at=accepted + timedelta(hours=2)
        ).added
        == 1
    )
    assert fixture_store.execute(
        "SELECT count(*) FROM sec_filing_events WHERE subject_cik = '0000111111'"
    ).fetchone() == (2,)
    source = FixtureFilingSource(
        index=[FilingIndexEntry("0000222222", "Activist", "SC 13D", original.accession, accepted)]
    )
    built = build_master(source, settings, ingested_at=accepted + timedelta(hours=2))
    assert not any(row["cik"] == "0000222222" for row in built.securities)


def test_sec_13d_full_ingest_switch_and_run_message(settings: Settings) -> None:
    accepted = NOW - timedelta(hours=1)
    filing = SecFormFiling(
        "0000950123-19-000001",
        "SC 13D",
        accepted,
        SESSION,
        (ACME,),
        ("0000222222", "0000333333"),
    )
    source = _filings()
    source._sec_forms_13d = [filing]
    source.sec_forms_requests = {
        "headers": 2,
        "submissions": 1,
        "submissions_pages": 3,
        "retries_backoffs": 1,
    }
    disabled = _run(settings, filings=source, source="edgar")
    assert disabled.ok
    assert _run(settings, source="alpaca").ok
    with duckdb.connect(settings.store.path) as conn:
        assert conn.execute("SELECT count(*) FROM sec_filing_events").fetchone() == (0,)
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    first = _run(enabled, filings=source, source="edgar")
    assert first.ok and "sec_forms_added: 2" in first.runs[-1].message
    assert "sec_forms_requests_headers: 2" in first.runs[-1].message
    assert "sec_forms_requests_submissions_pages: 3" in first.runs[-1].message
    assert "sec_forms_requests_retries_backoffs: 1" in first.runs[-1].message
    second = _run(enabled, filings=source, source="edgar")
    assert second.ok and "sec_forms_added: 0" in second.runs[-1].message
    assert "sec_forms_changed: 0" in second.runs[-1].message
    with duckdb.connect(settings.store.path) as conn:
        assert conn.execute(
            "SELECT filer_cik FROM sec_filing_events ORDER BY filer_cik"
        ).fetchall() == [("0000222222",), ("0000333333",)]


def test_sec_13d_prefetch_keeps_subject_already_in_securities(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _run(settings, filings=_filings(), source="all").ok
    original_open = ingest_module.open_read_only
    retries: list[bool] = []

    def tracked_open(*args: Any, **kwargs: Any) -> Any:
        retries.append(kwargs.get("retry", False))
        return original_open(*args, **kwargs)

    monkeypatch.setattr(ingest_module, "open_read_only", tracked_open)
    filing = SecFormFiling(
        "0000950123-19-000003",
        "SC 13D",
        NOW - timedelta(hours=1),
        SESSION,
        (ACME,),
        ("0000222222",),
    )
    source = _filings()
    source._index = [entry for entry in source._index if entry.cik != ACME]
    source._sec_forms_13d = [filing]
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    result = _run(enabled, filings=source, source="edgar")
    assert result.ok and "sec_forms_added: 1" in result.runs[-1].message
    assert True in retries


def test_sec_13d_pending_subject_is_found_after_it_joins_securities(settings: Settings) -> None:
    filing = SecFormFiling(
        "0000950123-19-000004",
        "SC 13D",
        NOW - timedelta(hours=1),
        SESSION,
        (ACME,),
        ("0000222222",),
    )
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    first = _run(
        enabled,
        filings=FixtureFilingSource(sec_forms_13d=[filing]),
        source="edgar",
    )
    assert first.ok and "sec_forms_added: 0" in first.runs[-1].message
    source = _filings()
    source._sec_forms_13d = [filing]
    assert _run(settings, filings=source, source="edgar").ok
    assert _run(settings, source="alpaca").ok
    second = _run(enabled, filings=source, source="edgar")
    assert second.ok and "sec_forms_added: 1" in second.runs[-1].message


def test_ingest_all_13d_chunk_writes_same_rows_after_prices(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    filing = SecFormFiling(
        "0000950123-19-000011",
        "SC 13D",
        NOW - timedelta(hours=1),
        SESSION,
        (ACME,),
        ("0000222222", "0000333333"),
    )
    source = _filings()
    source._sec_forms_13d = [filing]
    original = source.sec_forms_13d
    requested: list[frozenset[str] | None] = []

    def fetch(
        subjects: frozenset[str] | None = None, _window: object = None
    ) -> list[SecFormFiling]:
        with duckdb.connect(enabled.store.path, read_only=True) as conn:
            assert conn.execute("SELECT count(*) FROM prices_daily").fetchone() == (len(IDS),)
        requested.append(subjects)
        return original(subjects)

    monkeypatch.setattr(source, "sec_forms_13d", fetch)
    result = _run(enabled, filings=source, source="all")
    assert result.ok, result.runs
    assert [run.source for run in result.runs] == ["edgar", "alpaca", "sec_forms"]
    assert requested == [frozenset({ACME, DUAL, SPY_TRUST})]
    with duckdb.connect(enabled.store.path, read_only=True) as conn:
        assert conn.execute(
            "SELECT accession, form, subject_cik, filer_cik, accepted_at, filed_date "
            "FROM sec_filing_events ORDER BY filer_cik"
        ).fetchall() == [
            (filing.accession, filing.form, ACME, filer, filing.accepted_at, filing.filed_date)
            for filer in filing.filer_ciks
        ]


def test_sec_forms_failure_leaves_prices_and_edgar_ok(settings: Settings) -> None:
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = _filings()

    def fail(_subjects: frozenset[str] | None = None) -> list[SecFormFiling]:
        with duckdb.connect(enabled.store.path, read_only=True) as conn:
            assert conn.execute("SELECT count(*) FROM prices_daily").fetchone() == (len(IDS),)
        raise RuntimeError("SEC unavailable")

    source.sec_forms_13d = fail  # type: ignore[method-assign]
    result = _run(enabled, filings=source, source="all")
    assert [(run.source, run.status) for run in result.runs] == [
        ("edgar", OK),
        ("alpaca", OK),
        ("sec_forms", FAILED),
    ]
    with duckdb.connect(enabled.store.path, read_only=True) as conn:
        assert conn.execute("SELECT count(*) FROM prices_daily").fetchone() == (len(IDS),)


def test_13d_rows_land_when_edgar_write_fails(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _run(settings, source="edgar").ok  # previous committed master
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    filing = SecFormFiling(
        "0000950123-19-000012",
        "SC 13D",
        NOW - timedelta(hours=1),
        SESSION,
        (ACME,),
        ("0000222222",),
    )
    source = _filings()
    source._sec_forms_13d = [filing]

    def broken(*_args: object, **_kwargs: object) -> tuple[int, str]:
        raise RuntimeError("EDGAR write failed")

    monkeypatch.setattr(ingest_module, "_ingest_filings", broken)
    result = _run(enabled, filings=source, source="all")
    assert [(run.source, run.status) for run in result.runs] == [
        ("edgar", FAILED),
        ("alpaca", OK),
        ("sec_forms", OK),
    ]
    with duckdb.connect(enabled.store.path, read_only=True) as conn:
        assert conn.execute(
            "SELECT accession, subject_cik, filer_cik FROM sec_filing_events"
        ).fetchall() == [(filing.accession, ACME, filing.filer_ciks[0])]


def test_13d_rows_land_when_edgar_failure_check_fails(settings: Settings) -> None:
    class Failing(FixtureFilingSource):
        forms_started = False
        checks = 0

        def check_failures(self) -> None:
            self.checks += 1
            if not self.forms_started:
                raise RuntimeError("EDGAR documents failed")

        def begin_sec_forms_chunk(self) -> None:
            self.forms_started = True

    assert _run(settings, source="edgar").ok
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    filing = SecFormFiling(
        "0000950123-19-000013",
        "SC 13D",
        NOW - timedelta(hours=1),
        SESSION,
        (ACME,),
        ("0000222222",),
    )
    source = _filings(cls=Failing)
    source._sec_forms_13d = [filing]
    result = _run(enabled, filings=source, source="all")
    assert [(run.source, run.status) for run in result.runs] == [
        ("edgar", FAILED),
        ("alpaca", OK),
        ("sec_forms", OK),
    ]
    assert source.checks == 2
    with duckdb.connect(enabled.store.path, read_only=True) as conn:
        assert conn.execute("SELECT accession FROM sec_filing_events").fetchall() == [
            (filing.accession,)
        ]


def test_13d_chunk_runs_after_seeded_fred(settings: Settings) -> None:
    old = RateObservation("DTB3", date(2019, 6, 26), 0.1, date(2019, 6, 26))
    new = RateObservation("DTB3", date(2019, 6, 27), 0.2, date(2019, 6, 27))
    ingest_module.ingest_rates(
        settings,
        FixtureRateSource([old]),
        since=old.observation_date,
        clock=lambda: datetime(2019, 6, 28, 22, tzinfo=UTC),
    )
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    result = _run(enabled, source="all", rates=FixtureRateSource([new]))
    assert [run.source for run in result.runs] == ["edgar", "alpaca", "fred", "sec_forms"]
    assert result.ok


def test_rebuild_index_writes_13d_in_final_chunk(settings: Settings) -> None:
    assert _run(settings, source="all").ok
    configured = settings.model_copy(
        update={
            "edgar": settings.edgar.model_copy(update={"index_first_year": 2018}),
            "events": settings.events.model_copy(update={"sec_forms_enabled": True}),
        }
    )
    with open_for_write(configured) as conn:
        init_schema(conn)
    filing = SecFormFiling(
        "0000950123-19-000014",
        "SC 13D",
        NOW - timedelta(hours=1),
        SESSION,
        (ACME,),
        ("0000222222",),
    )
    source = _filings()
    source._sec_forms_13d = [filing]
    result = _run(configured, filings=source, source="edgar", rebuild_index=True)
    assert [(run.source, run.status) for run in result.runs] == [
        ("edgar", OK),
        ("sec_forms", OK),
    ]
    with duckdb.connect(configured.store.path, read_only=True) as conn:
        assert conn.execute("SELECT accession FROM sec_filing_events").fetchall() == [
            (filing.accession,)
        ]


def test_sec_forms_failure_scope_checks_only_its_own_fetches(
    settings: Settings, tmp_path: Path
) -> None:
    configured = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"cache_dir": str(tmp_path / "edgar")})}
    )
    client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(599, request=request))
    )
    with client:
        source = EdgarFilingSource(configured, client=client, clock=lambda: NOW)
        source._item_failed[ACME] = "earlier EDGAR failure"
        source.validation_failures.record("companyfacts", f"CIK{ACME}.json", ValueError("bad"))
        with pytest.raises(FilingFailuresError):
            source.check_failures()
        source.begin_sec_forms_chunk()
        source.check_failures()
        source._item_failed[ACME] = "13D failure"
        with pytest.raises(FilingFailuresError, match="isolated item failures"):
            source.check_failures()


def test_sec_forms_history_lock_never_blocks_the_nightly_current_step(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4096: a held history lock (`--sec-forms-only` running) skips another history
    run but not the nightly's current step, which has its own lock; a held current
    lock skips the nightly's step (two current runs never overlap)."""
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = _filings()
    calls: list[object] = []

    def fetch(subjects: frozenset[str] | None = None, window: object = None) -> list[SecFormFiling]:
        calls.append(window)
        return []

    monkeypatch.setattr(source, "sec_forms_13d", fetch)
    history = Path(f"{enabled.store.path}.sec_forms.lock")
    with history.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        nightly = _run(enabled, filings=source, source="all")
        alone = ingest_module.ingest_sec_forms(enabled, source, clock=lambda: NOW)
    assert [(run.source, run.status) for run in nightly.runs] == [
        ("edgar", OK),
        ("alpaca", OK),
        ("sec_forms", OK),
    ]
    assert (alone.runs[0].source, alone.runs[0].status) == ("sec_forms", SKIPPED)
    assert "lock held" in alone.runs[0].message
    assert calls == [(SESSION - timedelta(days=7), None)]
    calls.clear()
    current = Path(f"{enabled.store.path}.sec_forms_current.lock")
    with current.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        skipped = _run(enabled, filings=source, source="all", now=NOW + timedelta(days=1))
    assert (skipped.runs[-1].source, skipped.runs[-1].status) == ("sec_forms", SKIPPED)
    assert "lock held" in skipped.runs[-1].message
    assert calls == []


def test_sec_form_write_refuses_future_acceptance(fixture_store: duckdb.DuckDBPyConnection) -> None:
    accepted = datetime(2026, 9, 24, 21, 0, tzinfo=UTC)
    filing = SecFormFiling(
        "0000950123-26-000009",
        "SC 13D",
        accepted,
        date(2026, 9, 24),
        ("0000111111",),
        ("0000222222",),
    )
    result = ingest_module.write_sec_form_accession(
        fixture_store, filing, ingested_at=accepted - timedelta(minutes=1)
    )
    assert result.not_yet_known == 1
    assert fixture_store.execute(
        "SELECT count(*) FROM sec_filing_events WHERE accession = ?", [filing.accession]
    ).fetchone() == (0,)


def test_sec_13d_later_qualifying_subject_is_added_without_changed_count(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    accepted = datetime(2026, 9, 24, 21, 0, tzinfo=UTC)
    filing = SecFormFiling(
        "0000950123-26-000010",
        "SCHEDULE 13D",
        accepted,
        date(2026, 9, 24),
        ("0000111111", "0000555555"),
        ("0000222222",),
    )
    write = ingest_module.write_sec_form_accession
    first = write(
        fixture_store,
        replace(filing, subject_ciks=(filing.subject_ciks[0],)),
        ingested_at=accepted + timedelta(hours=1),
    )
    later = write(
        fixture_store,
        replace(filing, subject_ciks=(filing.subject_ciks[1],)),
        ingested_at=accepted + timedelta(hours=2),
    )
    assert (first.added, first.changed, later.added, later.changed) == (1, 0, 1, 0)
    assert fixture_store.execute(
        "SELECT subject_cik FROM sec_filing_events WHERE accession = ? ORDER BY subject_cik",
        [filing.accession],
    ).fetchall() == [("0000111111",), ("0000555555",)]


# --- the SEC forms backfill alone (#2624) -------------------------------------------

_F4_ACCESSION = f"{ACME}-18-000123"
_F4_FILED = date(2018, 11, 15)
_F4_ACCEPTED = datetime(2018, 11, 15, 21, 0, tzinfo=UTC)
_LATER = NOW + timedelta(hours=1)


def _acme_form4() -> SecFormFiling:
    parsed = parse_form4(
        (
            Path(__file__).parent / "fixtures/edgar/sec_forms/form4_purchase_gift_indirect.xml"
        ).read_text()
    )
    transactions = tuple(replace(t, issuer_cik=ACME) for t in parsed.transactions)
    return SecFormFiling(
        _F4_ACCESSION, "4", _F4_ACCEPTED, _F4_FILED, (ACME,), parsed.filer_ciks, transactions
    )


def _forms_source(filing: SecFormFiling) -> FixtureFilingSource:
    """The fixture filings plus one 13D on ACME and the EDGAR seams the Form 4 step uses."""
    from tradepartner.adapters.edgar_source import SubmissionRecord

    source = _filings()
    source._sec_forms_13d = [  # type: ignore[attr-defined]
        SecFormFiling(
            "0000950123-18-000001",
            "SC 13D",
            datetime(2018, 11, 20, 21, 0, tzinfo=UTC),
            date(2018, 11, 20),
            (ACME, "0000777000"),
            ("0000999999",),
        )
    ]
    row = UnstampedFiling(ACME, "Acme Corp", "4", filing.accession, filing.filed_date)
    record = SubmissionRecord(
        filing.accession, "4", "form4.xml", False, filing.accepted_at, filing_date=filing.filed_date
    )
    hooks: dict[str, Any] = {
        "_client": httpx.Client(),
        "requests": 0,
        "_rows": lambda *_: iter([((2018, 4), row)]),
        "_load_stamps": lambda *_: {},
        "_fetch_submissions": lambda _cik, wanted: SimpleNamespace(
            records={a: record for a in wanted if a == filing.accession}
        ),
        "_sec_stamped": lambda *_: record,
        "sec_form4_accession": lambda *_: filing,
    }
    for name, value in hooks.items():
        setattr(source, name, value)
    return source


def _fake_bulk(filing: SecFormFiling) -> Callable[..., Any]:
    from tradepartner.adapters.edgar_insider_bulk import BulkRowFact
    from tradepartner.adapters.form4_route import quarter_of

    def load(quarters: Iterable[Any], **_kwargs: Any) -> Any:
        rows = tuple(
            BulkRowFact(t.line_no, t.transaction_code, t.price, False) for t in filing.transactions
        )
        record = BulkAccession(
            filing.accession,
            "4",
            filing.filed_date,
            ACME,
            filing.filer_ciks,
            filing.transactions,
            0,
            rows,
            False,
            False,
        )
        wanted = set(quarters)
        bulk = {q: InsiderBulk({filing.accession: record}) for q in wanted}
        mine = quarter_of(filing.filed_date)
        bulk = {q: (b if q == mine else InsiderBulk({})) for q, b in bulk.items()}
        return bulk, {q: "d" * 64 for q in wanted}, Counter(), frozenset()

    return load


def _table_rows(path: str) -> dict[str, list[str]]:
    with duckdb.connect(path, read_only=True) as conn:
        tables = [
            name
            for (name,) in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_type = 'BASE TABLE'"
            ).fetchall()
        ]
        return {t: sorted(map(repr, conn.execute(f"SELECT * FROM {t}").fetchall())) for t in tables}


def test_sec_forms_only_writes_what_the_edgar_backfill_writes_and_nothing_else(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    from tradepartner.adapters import edgar_source
    from tradepartner.backfill import backfill

    filing = _acme_form4()
    monkeypatch.setattr(edgar_source, "EdgarFilingSource", FixtureFilingSource)
    monkeypatch.setattr(ingest_module, "load_bulk_quarters", _fake_bulk(filing))
    master = backfill(
        settings,
        prices=_Prices(),
        filings=_filings(),
        since=SESSION,
        source="edgar",
        clock=lambda: NOW,
    )
    assert master.ok, master.runs
    assert _run(settings, source="alpaca").ok
    store_b = tmp_path / "forms_only.duckdb"
    shutil.copy(settings.store.path, store_b)

    def enabled(store: Path, cache: str) -> Settings:
        return settings.model_copy(
            update={
                "store": settings.store.model_copy(update={"path": str(store)}),
                "edgar": settings.edgar.model_copy(update={"cache_dir": str(tmp_path / cache)}),
                "events": settings.events.model_copy(update={"sec_forms_enabled": True}),
            }
        )

    full = backfill(
        enabled(Path(settings.store.path), "cache_a"),
        prices=_Prices(),
        filings=_forms_source(filing),
        since=SESSION,
        source="edgar",
        clock=lambda: _LATER,
    )
    assert full.ok, full.runs
    before = _table_rows(str(store_b))
    alone = ingest_module.ingest_sec_forms(
        enabled(store_b, "cache_b"), _forms_source(filing), clock=lambda: _LATER
    )
    assert alone.ok, alone.runs
    assert [(r.source, r.status) for r in alone.runs] == [("sec_forms", "ok")]
    assert "Form 4 bulk: 1 selected" in alone.runs[0].message
    after = _table_rows(str(store_b))
    full_rows = _table_rows(settings.store.path)
    written = {"sec_filing_events", "sec_form4_transactions"}
    for table in written:
        assert after[table] and after[table] == full_rows[table], table
    # Every other table is as it was, but for the new run rows.
    assert {t for t in after if after[t] != before[t]} == written | {"ingestion_runs"}
    with duckdb.connect(str(store_b), read_only=True) as conn:
        new_runs = conn.execute(
            "SELECT source, mode FROM ingestion_runs WHERE started_at = ? ORDER BY source", [_LATER]
        ).fetchall()
        quarters_b = conn.execute(
            "SELECT status, mode, rows_added, chunk_cursor, message FROM ingestion_runs "
            "WHERE source = 'sec_insider_bulk'"
        ).fetchall()
        sources = conn.execute(
            "SELECT DISTINCT form, source FROM sec_filing_events ORDER BY form"
        ).fetchall()
        # No look-ahead: known_at is the submissions acceptance, never the filing date.
        stamps = conn.execute(
            "SELECT DISTINCT known_at, accepted_at FROM sec_form4_transactions"
        ).fetchall()
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        quarters_a = conn.execute(
            "SELECT status, mode, rows_added, chunk_cursor, message FROM ingestion_runs "
            "WHERE source = 'sec_insider_bulk'"
        ).fetchall()
    assert new_runs == [("sec_forms", "backfill"), ("sec_insider_bulk", "backfill")]
    assert quarters_b == quarters_a and quarters_b[0][3] == "2018q4"
    assert ("4", "sec_insider_bulk") in sources and any(form == "SC 13D" for form, _ in sources)
    assert stamps == [(_F4_ACCEPTED, _F4_ACCEPTED)]


def test_form4_bulk_holds_one_quarter_in_memory_at_a_time(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gc
    import weakref

    from tradepartner.adapters.form4_route import Quarter, quarter_of

    now = datetime(2026, 10, 29, tzinfo=UTC)
    enabled = settings.model_copy(
        update={
            "edgar": settings.edgar.model_copy(update={"cache_dir": str(tmp_path / "cache")}),
            "events": settings.events.model_copy(update={"sec_forms_enabled": True}),
        }
    )
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: now)
    quarters = [Quarter(2024 + (i // 4), i % 4 + 1) for i in range(6)]
    rows = [
        UnstampedFiling(
            ACME, "ACME", "4", f"{ACME}-{q.year % 100}-{i:06d}", date(q.year, q.number * 3, 1)
        )
        for i, q in enumerate(quarters)
    ]
    monkeypatch.setattr(source, "_rows", lambda *_: iter(((0, 0), row) for row in rows))
    monkeypatch.setattr(source, "_load_stamps", lambda *_: {})
    monkeypatch.setattr(
        source, "_fetch_submissions", lambda *_: SimpleNamespace(records={}, empty=True)
    )
    live: list[weakref.ref[InsiderBulk]] = []
    calls: list[tuple[list[Quarter], bool, int]] = []

    def load(wanted: Iterable[Quarter], *, revalidate: bool = True, **_kwargs: Any) -> Any:
        gc.collect()
        asked = sorted(wanted)
        calls.append((asked, revalidate, sum(ref() is not None for ref in live)))
        bulk: dict[Quarter, InsiderBulk | None] = {}
        for q in asked:
            row = next(r for r in rows if quarter_of(r.filed_on) == q)
            record = BulkAccession(
                row.accession, "4", row.filed_on, ACME, ("0000888888",), (), 0, (), False, False
            )
            bulk[q] = InsiderBulk({row.accession: record})
            live.append(weakref.ref(bulk[q]))
        return bulk, {q: "e" * 64 for q in asked}, Counter(), frozenset()

    monkeypatch.setattr(ingest_module, "load_bulk_quarters", load)
    added, message = ingest_module._write_form4_bulk(
        fixture_store, enabled, source, frozenset({ACME}), now
    )
    assert added == 0 and "6 selected" in message and "6 remaining" in message
    # Each quarter is read once to plan and once to route, never two at once.
    assert [asked for asked, _, _ in calls] == [[q] for q in quarters] * 2
    assert [revalidate for _, revalidate, _ in calls] == [True] * 6 + [False] * 6
    assert {held for _, _, held in calls} == {0}


def test_sec_form_writer_with_the_stored_set_writes_the_same_rows_and_still_refuses(
    tmp_path: Path,
) -> None:
    filing = _acme_form4()
    stores = []
    for name, stored in (("plain", None), ("fast", set[str]())):
        conn = duckdb.connect(str(tmp_path / f"{name}.duckdb"))
        ingest_module.init_schema(conn)
        first = ingest_module.write_sec_form_accession(
            conn, filing, ingested_at=_LATER, source="sec_insider_bulk", stored=stored
        )
        again = ingest_module.write_sec_form_accession(
            conn, filing, ingested_at=_LATER, source="sec_insider_bulk", stored=stored
        )
        moved = ingest_module.write_sec_form_accession(
            conn,
            replace(filing, accepted_at=_F4_ACCEPTED + timedelta(minutes=1)),
            ingested_at=_LATER,
            source="sec_insider_bulk",
            stored=stored,
        )
        assert first.added > 0 and (again.added, again.changed) == (0, 0)
        assert (moved.added, moved.changed) == (0, 1)
        stores.append(
            {
                t: sorted(map(repr, conn.execute(f"SELECT * FROM {t}").fetchall()))
                for t in ("sec_filing_events", "sec_form4_transactions")
            }
        )
        conn.close()
        if stored is not None:
            assert stored == {filing.accession}
    assert stores[0] == stores[1]


def test_form4_route_reads_each_issuers_stamps_file_once_per_quarter(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2632: the route goes issuer by issuer, and the stamps file of the issuer
    in hand is parsed once; a read returns its own dict and a write drops the memo."""
    from tradepartner.adapters import edgar_source
    from tradepartner.adapters.form4_bulk_route import run_form4_bulk_route
    from tradepartner.adapters.form4_route import Quarter

    now = datetime(2026, 4, 2, tzinfo=UTC)  # 2026Q1 not yet published: every row stamps
    enabled = settings.model_copy(
        update={
            "edgar": settings.edgar.model_copy(update={"cache_dir": str(tmp_path / "cache")}),
            "events": settings.events.model_copy(update={"sec_forms_enabled": True}),
        }
    )
    source = EdgarFilingSource(enabled, client=httpx.Client(), clock=lambda: now)
    other = "0000000009"
    rows = []
    for day in (2, 3, 4):  # interleaved by date: ACME, other, ACME, other, ...
        for cik in (ACME, other):
            accession = f"{cik}-26-{day:06d}"
            rows.append((accession, cik, "4", date(2026, 1, day)))
    for cik in (ACME, other):
        source._save_stamps(
            cik,
            {
                a: SubmissionRecord(a, "4", "f.xml", False, datetime(2026, 1, 5, tzinfo=UTC))
                for a, c, _f, _d in rows
                if c == cik
            },
        )
    parses: list[str] = []
    real_loads = edgar_source.json.loads

    def counted(text: Any) -> Any:
        parsed = real_loads(text)
        if isinstance(parsed, dict) and "records" in parsed:
            parses.append(parsed["cik"])
        return parsed

    monkeypatch.setattr(edgar_source.json, "loads", counted)
    order: list[str] = []

    def stamp(cik: str, accession: str, filed: date) -> None:
        order.append(cik)
        assert source.sec_form_stamp(cik, accession, filed) is not None
        return None

    run_form4_bulk_route(
        rows,
        quarters={Quarter(2026, 1): None},
        stamp=stamp,
        xml=lambda *_: None,
        write=lambda _filing: None,
        now=now,
        price_below=Decimal("1"),
        zero_price_codes=("P", "S"),
        order_sample_size=0,
        budget=100,
    )
    assert order == [ACME] * 3 + [other] * 3
    assert parses == [ACME, other]
    copy = source._load_stamps(other)
    copy.clear()
    assert len(source._load_stamps(other)) == 3 and parses == [ACME, other]
    source._save_stamps(other, {})
    assert source._load_stamps(other) == {} and parses == [ACME, other, other]


# --- T348 (#2755): Form 4 raw retention and the rule-4 skip --------------------------

_F4_XML = Path(__file__).parent / "fixtures/edgar/sec_forms/form4_purchase_gift_indirect.xml"
_F4_XML_URL = "https://www.sec.gov/Archives/edgar/data/320193/000032019326000123/form4.xml"


def _archive_settings(settings: Settings, tmp_path: Path, *, on: bool = True) -> Settings:
    """Form 4 enabled, the EDGAR cache in `tmp_path` and, when `on`, a temp archive."""
    root = tmp_path / "archive"
    root.mkdir(exist_ok=True)
    update: dict[str, Any] = {
        "edgar": settings.edgar.model_copy(update={"cache_dir": str(tmp_path / "edgar")}),
        "events": settings.events.model_copy(update={"sec_forms_enabled": True}),
    }
    if on:
        from pydantic import SecretStr

        update["tradepartner_raw_archive"] = SecretStr(str(root))
    return settings.model_copy(update=update)


class _Form4Xml:
    """One XML-routed Form 4 accession over fake SEC seams: the bulk zip in
    `edgar.cache_dir` holds `zip` (its digest is its real SHA-256), and the XML
    request returns `body` and is counted in `fetches`."""

    def __init__(
        self,
        settings: Settings,
        monkeypatch: pytest.MonkeyPatch,
        *,
        accession: str,
        extra: tuple[str, ...] = (),
    ) -> None:
        from tradepartner import diskfloor
        from tradepartner.adapters import edgar_raw
        from tradepartner.adapters.form4_bulk_route import insider_zip_path
        from tradepartner.adapters.form4_route import Quarter

        self.settings = settings
        self.parsed = parse_form4(_F4_XML.read_text())
        self.issuer = self.parsed.issuer_cik
        self.accession = accession
        self.filed = date(2026, 9, 24)
        self.accepted = datetime(2026, 9, 24, 21, tzinfo=UTC)
        self.now = datetime(2026, 10, 2, tzinfo=UTC)
        self.quarter = Quarter(2026, 3)
        self.body = _F4_XML.read_bytes()
        self.zip = b"insider zip v1"
        self.bulk = InsiderBulk({})
        self.fetches: list[str] = []
        #: Accessions whose stamp lookup fails (a recheck that gets no filing back).
        self.unstampable: set[str] = set()
        names = (accession, *extra)
        records = {
            name: SubmissionRecord(
                name, "4", "form4.xml", False, self.accepted, filing_date=self.filed
            )
            for name in names
        }
        self.source = EdgarFilingSource(settings, client=httpx.Client(), clock=lambda: self.now)
        rows = [
            ((2026, 3), UnstampedFiling(self.issuer, "Issuer", "4", name, self.filed))
            for name in names
        ]
        monkeypatch.setattr(self.source, "_rows", lambda *_: iter(rows))
        monkeypatch.setattr(self.source, "_load_stamps", lambda *_: {})
        monkeypatch.setattr(
            self.source, "_fetch_submissions", lambda *_: SimpleNamespace(records=records)
        )
        monkeypatch.setattr(
            self.source,
            "_sec_stamped",
            lambda _cik, name, _filed: None if name in self.unstampable else records[name],
        )

        def fetch(_cik: str, name: str, *_args: Any, **_kwargs: Any) -> edgar_raw.FetchedXml:
            self.fetches.append(name)
            return edgar_raw.FetchedXml(_F4_XML_URL, self.body, self.body.decode(), self.now)

        monkeypatch.setattr(edgar_raw, "fetch_filing_xml", fetch)
        monkeypatch.setattr(edgar_raw, "filing_xml", lambda *_a, **_k: self.fetch_text())
        zip_path = insider_zip_path(settings, self.quarter)

        def load(_quarters: Iterable[Any], **kwargs: Any) -> Any:
            if kwargs.get("revalidate", True):
                zip_path.parent.mkdir(parents=True, exist_ok=True)
                zip_path.write_bytes(self.zip)
            digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
            return {self.quarter: self.bulk}, {self.quarter: digest}, Counter(), frozenset()

        monkeypatch.setattr(ingest_module, "load_bulk_quarters", load)
        monkeypatch.setattr(diskfloor, "free_bytes", lambda _path: 10**15)

    def fetch_text(self) -> str:
        self.fetches.append(self.accession)
        return self.body.decode()

    def bulk_record(self, accession: str | None = None) -> BulkAccession:
        return BulkAccession(
            accession or self.accession,
            "4",
            self.filed,
            self.issuer,
            self.parsed.filer_ciks,
            self.parsed.transactions,
            0,
            (),
            False,
            False,
        )

    def run(
        self, conn: duckdb.DuckDBPyConnection, now: datetime, run_id: str = "writer-1"
    ) -> tuple[int, str, Any]:
        """One `sec_forms` writer run: the Form 4 step, then the writer's run row."""
        self.now = now
        provenance = ingest_module._Form4Provenance.start(
            self.settings, run_id=run_id, writer="sec_forms"
        )
        added, message = ingest_module._write_form4_bulk(
            conn,
            self.settings,
            self.source,
            frozenset({self.issuer}),
            now,
            provenance=provenance,
        )
        clause = ingest_module._provenance_clause(provenance)
        ingest_module.write_run(
            conn,
            run_id,
            now,
            now,
            SourceRun("sec_forms", "ok", added, "since=x", f"1 subjects{clause}; {message}"),
            mode="backfill",
        )
        return added, message, provenance


def _held_rows(conn: duckdb.DuckDBPyConnection) -> int:
    return conn.execute(
        "SELECT (SELECT count(*) FROM sec_filing_events) "
        "+ (SELECT count(*) FROM sec_form4_transactions)"
    ).fetchone()[0]


def _quarter_message(conn: duckdb.DuckDBPyConnection) -> str:
    return conn.execute(
        "SELECT message FROM ingestion_runs WHERE source = 'sec_insider_bulk' "
        "ORDER BY started_at DESC LIMIT 1"
    ).fetchone()[0]


def _archived_bodies(root: Path) -> set[str]:
    return {path.name for path in (root / "raw").rglob("*") if path.is_file()}


def test_form4_new_accession_is_kept_before_parse_fetched_once_and_skipped_on_rerun(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tradepartner.adapters.form4_archive import message_digest, parse_manifest

    enabled = _archive_settings(settings, tmp_path)
    case = _Form4Xml(enabled, monkeypatch, accession="0000320193-26-000123")
    added, _message, provenance = case.run(fixture_store, case.now)
    root = tmp_path / "archive"
    xml_sha = hashlib.sha256(case.body).hexdigest()
    zip_sha = hashlib.sha256(case.zip).hexdigest()
    assert added > 0 and case.fetches == [case.accession]
    # The XML body and the new zip are both kept by hash; the manifest is local.
    assert _archived_bodies(root) == {xml_sha, zip_sha}
    manifest = parse_manifest((root / "manifests" / provenance.digest).read_bytes())
    assert manifest["writer"] == {"run_id": "writer-1", "source": "sec_forms", "mode": "backfill"}
    (entry,) = manifest["entries"]
    assert entry["accession"] == case.accession and entry["row_source"] == "sec_form4_xml"
    assert entry["raw_sha256"] == xml_sha and entry["url"] == _F4_XML_URL
    assert entry["fetched_at"] == case.now.isoformat() and entry["outcome"] == "added"
    assert len(entry["rows"]) == added
    assert manifest["zips"] == [
        {
            "quarter": "2026q3",
            "sha256": zip_sha,
            "url": None,
            "fetched_at": None,
            "parser_version": entry_zip_parser(),
        }
    ]
    # The quarter row and the writer row both cite the manifest.
    quarter = _quarter_message(fixture_store)
    assert quarter.startswith(f"checked_sha256={zip_sha}; provenance_sha256={provenance.digest}")
    writer = fixture_store.execute(
        "SELECT message FROM ingestion_runs WHERE run_id = 'writer-1'"
    ).fetchone()[0]
    assert message_digest(writer) == provenance.digest
    # Rerun with nothing new: no XML request and no row.
    held = _held_rows(fixture_store)
    added, _message, _p = case.run(fixture_store, case.now + timedelta(days=1), "writer-2")
    assert added == 0 and case.fetches == [case.accession]
    assert _held_rows(fixture_store) == held


def entry_zip_parser() -> str:
    from tradepartner.adapters.form4_bulk_route import BULK_READER_VERSION

    return f"bulk_reader={BULK_READER_VERSION}"


@pytest.mark.parametrize("changed_body", [False, True])
def test_form4_changed_zip_rechecks_a_held_xml_accession_once(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed_body: bool,
) -> None:
    """#2714 item 5: a changed bulk zip hash rechecks the held accession once; an
    identical XML hash writes nothing, a differing one keeps both bodies and takes
    the changed-row refusal path; the next run makes no request."""
    from tradepartner.adapters.form4_archive import parse_manifest

    enabled = _archive_settings(settings, tmp_path)
    case = _Form4Xml(enabled, monkeypatch, accession="0000320193-26-000123")
    case.run(fixture_store, case.now)
    stored = fixture_store.execute(
        "SELECT * FROM sec_form4_transactions ORDER BY filer_cik, line_no"
    ).fetchall()
    first_sha = hashlib.sha256(case.body).hexdigest()
    case.zip = b"insider zip v2"
    case.bulk = InsiderBulk({case.accession: case.bulk_record()})
    if changed_body:
        case.body = case.body.replace(b"<value>12.34</value>", b"<value>12.35</value>", 1)
    later = case.now + timedelta(days=1)
    added, message, provenance = case.run(fixture_store, later, "writer-2")
    assert added == 0 and case.fetches == [case.accession] * 2
    root = tmp_path / "archive"
    new_sha = hashlib.sha256(case.body).hexdigest()
    assert {first_sha, new_sha} <= _archived_bodies(root)
    # The changed zip is kept by its own hash beside the first one.
    zips = {hashlib.sha256(b).hexdigest() for b in (b"insider zip v1", b"insider zip v2")}
    assert zips <= _archived_bodies(root)
    (entry,) = parse_manifest((root / "manifests" / provenance.digest).read_bytes())["entries"]
    assert entry["raw_sha256"] == new_sha and entry["rows"] == []
    if changed_body:
        assert entry["outcome"] == "changed_refused"
        assert "sec_forms_xml_recheck_changed: 1" in message
        assert "sec_forms_changed: 1" in message
    else:
        assert entry["outcome"] == "recheck_same"
        assert "sec_forms_xml_recheck_same: 1" in message
    assert (
        fixture_store.execute(
            "SELECT * FROM sec_form4_transactions ORDER BY filer_cik, line_no"
        ).fetchall()
        == stored
    )
    # Once rechecked, the quarter's checked digest moved: no further request.
    case.run(fixture_store, later + timedelta(days=1), "writer-3")
    assert case.fetches == [case.accession] * 2


def test_form4_failed_recheck_is_counted_and_only_it_is_rechecked_again(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recheck that gets no filing back leaves its quarter `partial`, counted in
    `remaining`; the next run rechecks only that accession, not those already
    rechecked against the same zip hash (quant-auditor pass 1 on #2756)."""
    other = "0000320193-26-000124"
    enabled = _archive_settings(settings, tmp_path)
    case = _Form4Xml(enabled, monkeypatch, accession="0000320193-26-000123", extra=(other,))
    case.run(fixture_store, case.now)
    assert sorted(case.fetches) == sorted([case.accession, other])
    case.zip = b"insider zip v2"
    case.bulk = InsiderBulk({a: case.bulk_record(a) for a in (case.accession, other)})
    case.unstampable = {other}
    case.fetches.clear()
    later = case.now + timedelta(days=1)
    _added, message, _p = case.run(fixture_store, later, "writer-2")
    assert case.fetches == [case.accession]
    assert "sec_forms_xml_recheck_failed: 1" in message
    status, quarter = fixture_store.execute(
        "SELECT status, message FROM ingestion_runs WHERE source = 'sec_insider_bulk' "
        "ORDER BY started_at DESC LIMIT 1"
    ).fetchone()
    fields = ingest_module._bulk_run_fields(quarter)
    assert status == "partial" and fields["remaining"] == "1"
    assert fields["checked_sha256"] == hashlib.sha256(b"insider zip v1").hexdigest()
    # Next run: only the failed accession is rechecked; once it succeeds, none is.
    case.unstampable = set()
    case.fetches.clear()
    case.run(fixture_store, later + timedelta(days=1), "writer-3")
    assert case.fetches == [other]
    case.fetches.clear()
    case.run(fixture_store, later + timedelta(days=2), "writer-4")
    assert case.fetches == []


def test_form4_failed_archive_write_blocks_the_accessions_rows(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tradepartner import diskfloor
    from tradepartner.store.raw_archive_config import RawArchiveFloorError

    enabled = _archive_settings(settings, tmp_path)
    case = _Form4Xml(enabled, monkeypatch, accession="0000320193-26-000123")
    zip_free = [10**15]
    # The zip fits; the XML body would cross the floor.
    monkeypatch.setattr(diskfloor, "free_bytes", lambda _path: zip_free.pop() if zip_free else 1)
    with pytest.raises(RawArchiveFloorError):
        case.run(fixture_store, case.now)
    assert case.fetches == [case.accession]
    assert _held_rows(fixture_store) == 0
    assert fixture_store.execute(
        "SELECT count(*) FROM ingestion_runs WHERE source = 'sec_insider_bulk'"
    ).fetchone() == (0,)


def test_form4_dry_run_archives_nothing_and_reports_what_it_would_keep(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dry run has no archive side effect: no raw body and no manifest (no run row
    could cite one). Its message reports the bodies and bytes it would keep and
    names no `provenance_sha256`. A real run then keeps the same bodies."""
    from tradepartner.adapters.form4_archive import message_digest

    enabled = _archive_settings(settings, tmp_path)
    case = _Form4Xml(enabled, monkeypatch, accession="0000320193-26-000123")
    root = tmp_path / "archive"

    def work(conn: duckdb.DuckDBPyConnection, run_id: str) -> tuple[int, str]:
        provenance = ingest_module._Form4Provenance.start(
            enabled, run_id=run_id, writer="sec_forms"
        )
        added, message = ingest_module._write_form4_bulk(
            conn, enabled, case.source, frozenset({case.issuer}), case.now, provenance=provenance
        )
        return added, f"1 subjects{ingest_module._provenance_clause(provenance)}; {message}"

    def run(dry_run: bool) -> SourceRun:
        return ingest_module._run_source(
            "sec_forms", work, enabled, case.now, lambda: case.now, "x", dry_run, "backfill"
        )

    dry = run(True)
    assert dry.status == "ok", dry.message
    assert case.fetches == [case.accession]
    assert [path for path in root.rglob("*") if path.is_file()] == []
    assert message_digest(dry.message) is None
    nbytes = len(case.body) + len(case.zip)
    assert f"raw_archive_would_keep_bodies: 2, raw_archive_would_keep_bytes: {nbytes}" in (
        dry.message
    )
    real = run(False)
    assert real.status == "ok", real.message
    assert _archived_bodies(root) == {
        hashlib.sha256(case.body).hexdigest(),
        hashlib.sha256(case.zip).hexdigest(),
    }
    assert message_digest(real.message) is not None


def _order_checked_bulk(case: _Form4Xml) -> None:
    """Give `case` a bulk accession with two rows, so its quarter's order is sampled."""
    from tradepartner.adapters.edgar_insider_bulk import BulkRowFact

    facts = tuple(
        BulkRowFact(t.line_no, t.transaction_code, t.price, False) for t in case.parsed.transactions
    )
    assert len(facts) >= 2
    case.bulk = InsiderBulk({case.accession: replace(case.bulk_record(), rows=facts)})


def test_form4_dry_run_writes_no_order_check_marker_and_names_it(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dry run changes nothing on disk: a passing order sample writes no marker,
    and the message names the marker a real run would write (#2757). A real run
    after it still writes the marker."""
    from tradepartner.adapters.form4_bulk_route import order_check_path

    enabled = _archive_settings(settings, tmp_path, on=False)
    case = _Form4Xml(enabled, monkeypatch, accession="0000320193-26-000123")
    _order_checked_bulk(case)
    marker = order_check_path(enabled, case.quarter, hashlib.sha256(case.zip).hexdigest())

    def work(conn: duckdb.DuckDBPyConnection, _run_id: str) -> tuple[int, str]:
        return ingest_module._write_form4_bulk(
            conn, enabled, case.source, frozenset({case.issuer}), case.now
        )

    def run(dry_run: bool) -> SourceRun:
        return ingest_module._run_source(
            "sec_forms", work, enabled, case.now, lambda: case.now, "x", dry_run, "backfill"
        )

    dry = run(True)
    assert dry.status == "ok", dry.message
    assert case.accession in case.fetches  # the sample was fetched and passed
    assert not marker.exists()
    assert not marker.parent.exists() or list(marker.parent.iterdir()) == []
    assert f"order_check_would_write: {marker.name}" in dry.message
    real = run(False)
    assert real.status == "ok", real.message
    assert marker.read_bytes() == b"passed"
    assert "order_check_would_write" not in real.message


def test_dry_run_flag_is_reset_after_work_raises(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exception inside a dry run's `work` still resets `_DRY_RUN` (#2757): the
    next real Form 4 run, started outside `_run_source`, archives as normal."""
    from tradepartner.adapters.form4_archive import message_digest

    enabled = _archive_settings(settings, tmp_path)
    case = _Form4Xml(enabled, monkeypatch, accession="0000320193-26-000123")
    seen: list[bool] = []

    def boom(_conn: duckdb.DuckDBPyConnection, _run_id: str) -> tuple[int, str]:
        seen.append(ingest_module._DRY_RUN.get())
        raise RuntimeError("source failed mid-chunk")

    failed = ingest_module._run_source(
        "sec_forms", boom, enabled, case.now, lambda: case.now, "x", True, "backfill"
    )
    assert seen == [True]
    assert failed.status != "ok"
    assert ingest_module._DRY_RUN.get() is False
    conn = duckdb.connect(":memory:")
    init_schema(conn)
    added, _message, provenance = case.run(conn, case.now)
    assert provenance is not None and provenance.dry_run is False
    assert added > 0
    assert _archived_bodies(tmp_path / "archive") == {
        hashlib.sha256(case.body).hexdigest(),
        hashlib.sha256(case.zip).hexdigest(),
    }
    assert message_digest(_quarter_message(conn)) is not None


def test_form4_accession_fetched_twice_records_both_hashes_and_one_row_match(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An accession fetched twice in one run (an order sample, then the XML route)
    names both body hashes in the manifest, both kept; only the entry whose body
    produced the stored row lists it, so `find_entry` still finds exactly one."""
    from tradepartner import diskfloor
    from tradepartner.adapters import edgar_raw
    from tradepartner.adapters.form4_archive import (
        XML_SOURCE,
        find_entry,
        parse_manifest,
        row_digest,
    )
    from tradepartner.adapters.form4_route import Quarter

    monkeypatch.setattr(diskfloor, "free_bytes", lambda _path: 10**15)
    enabled = _archive_settings(settings, tmp_path)
    accession = "0000320193-26-000123"
    first, second = b"<form4>sample</form4>", b"<form4>route</form4>"
    at = datetime(2026, 10, 2, tzinfo=UTC)
    row = {"accession": accession, "filer_cik": "0000000001", "line_no": 1, "shares": "5"}

    def manifest() -> tuple[str, dict[str, Any]]:
        provenance = ingest_module._Form4Provenance.start(
            enabled, run_id="writer-1", writer="sec_forms"
        )
        assert provenance is not None
        for position, body in enumerate((first, second)):
            fetched = edgar_raw.FetchedXml(
                _F4_XML_URL, body, body.decode(), at + timedelta(seconds=position)
            )
            provenance.keep_xml(accession, fetched)
        assert provenance.xml_input(accession).sha256 == hashlib.sha256(second).hexdigest()
        rows = {"sec_form4_transactions": [row]}
        provenance.record(accession, XML_SOURCE, Quarter(2026, 3), "added", rows)
        digest = provenance.finish()
        return digest, parse_manifest((tmp_path / "archive" / "manifests" / digest).read_bytes())

    digest, document = manifest()
    first_sha = hashlib.sha256(first).hexdigest()
    second_sha = hashlib.sha256(second).hexdigest()
    assert {first_sha, second_sha} <= _archived_bodies(tmp_path / "archive")
    by_hash = {entry["raw_sha256"]: entry for entry in document["entries"]}
    assert set(by_hash) == {first_sha, second_sha}
    assert by_hash[second_sha]["outcome"] == "added" and by_hash[second_sha]["rows"]
    assert by_hash[first_sha]["outcome"] == "not_written" and by_hash[first_sha]["rows"] == []
    run_id, entry = find_entry(
        [document],
        row_source=XML_SOURCE,
        mode="backfill",
        accession=accession,
        table="sec_form4_transactions",
        key=[accession, "0000000001", 1],
        digest=row_digest(row),
    )
    assert run_id == "writer-1" and entry["raw_sha256"] == second_sha
    # The same fetches give the same manifest bytes: the entry order is fixed.
    assert manifest()[0] == digest


def test_form4_quarter_message_keeps_both_digests_under_a_200_character_cap(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bulk-skip parser still reads `checked_sha256` with `provenance_sha256`
    present when `ingest.max_message_chars` is 200, so the next run skips."""
    enabled = _archive_settings(settings, tmp_path)
    enabled = enabled.model_copy(
        update={"ingest": enabled.ingest.model_copy(update={"max_message_chars": 200})}
    )
    case = _Form4Xml(enabled, monkeypatch, accession="0000320193-26-000123")
    _added, _message, provenance = case.run(fixture_store, case.now)
    message = _quarter_message(fixture_store)
    assert len(message) == 200
    fields = ingest_module._bulk_run_fields(message)
    assert fields["checked_sha256"] == hashlib.sha256(case.zip).hexdigest()
    assert fields["provenance_sha256"] == provenance.digest
    # The planner reads the cut rows' digests: a changed zip rechecks once, and the
    # recheck's own cut row then holds the new digest, so the next run asks nothing.
    case.zip = b"insider zip v2"
    case.bulk = InsiderBulk({case.accession: case.bulk_record()})
    case.run(fixture_store, case.now + timedelta(days=1), "writer-2")
    assert case.fetches == [case.accession] * 2
    case.run(fixture_store, case.now + timedelta(days=2), "writer-3")
    assert case.fetches == [case.accession] * 2


def test_form4_with_the_archive_off_behaves_as_before(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No archive: no write, no manifest, no provenance key, no changed-zip recheck,
    and the XML comes through today's `filing_xml` call."""
    off = _archive_settings(settings, tmp_path, on=False)
    case = _Form4Xml(off, monkeypatch, accession="0000320193-26-000123")
    added, _message, provenance = case.run(fixture_store, case.now)
    assert provenance is None and added > 0 and case.fetches == [case.accession]
    assert list((tmp_path / "archive").iterdir()) == []
    assert "provenance_sha256" not in _quarter_message(fixture_store)
    case.zip = b"insider zip v2"
    case.bulk = InsiderBulk({case.accession: case.bulk_record()})
    case.run(fixture_store, case.now + timedelta(days=1), "writer-2")
    assert case.fetches == [case.accession]
    assert list((tmp_path / "archive").iterdir()) == []


def test_form4_bulk_with_the_archive_on_needs_its_writers_provenance(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enabled = _archive_settings(settings, tmp_path)
    case = _Form4Xml(enabled, monkeypatch, accession="0000320193-26-000123")
    with pytest.raises(ValueError, match="provenance"):
        ingest_module._write_form4_bulk(
            fixture_store, enabled, case.source, frozenset({case.issuer}), case.now
        )


def test_sec_forms_run_cites_its_manifest_and_rows_map_by_run_not_by_stamp(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end: the `sec_forms` writer row carries `provenance_sha256` inside a
    200-character cap; its zero-width quarter row cites the same digest; each stored
    bulk row (stamped with the commit time) maps by writer run ID, row source, mode,
    accession, table key and digest to exactly one manifest entry."""
    from tradepartner import diskfloor
    from tradepartner.adapters import edgar_source
    from tradepartner.adapters.form4_archive import (
        TABLE_KEYS,
        find_entry,
        message_digest,
        parse_manifest,
        row_digest,
    )
    from tradepartner.adapters.form4_bulk_route import insider_zip_path
    from tradepartner.backfill import backfill

    filing = _acme_form4()
    monkeypatch.setattr(edgar_source, "EdgarFilingSource", FixtureFilingSource)
    fake = _fake_bulk(filing)
    enabled = _archive_settings(settings, tmp_path).model_copy(
        update={"ingest": settings.ingest.model_copy(update={"max_message_chars": 200})}
    )
    monkeypatch.setattr(diskfloor, "free_bytes", lambda _path: 10**15)

    def load(quarters: Iterable[Any], **kwargs: Any) -> Any:
        bulk, _digests, counts, bad = fake(quarters, **kwargs)
        digests = {}
        for quarter in bulk:
            path = insider_zip_path(enabled, quarter)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f"zip {quarter}".encode())
            digests[quarter] = hashlib.sha256(path.read_bytes()).hexdigest()
        return bulk, digests, counts, bad

    monkeypatch.setattr(ingest_module, "load_bulk_quarters", load)
    master = backfill(
        settings,
        prices=_Prices(),
        filings=_filings(),
        since=SESSION,
        source="edgar",
        clock=lambda: NOW,
    )
    assert master.ok, master.runs
    run = ingest_module.ingest_sec_forms(enabled, _forms_source(filing), clock=lambda: _LATER)
    assert run.ok, run.runs
    digest = message_digest(run.runs[0].message)
    assert digest is not None and len(run.runs[0].message) <= 200
    manifest = parse_manifest((tmp_path / "archive" / "manifests" / digest).read_bytes())
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        (writer_id,) = conn.execute(
            "SELECT run_id FROM ingestion_runs WHERE source = 'sec_forms'"
        ).fetchone()
        quarter_rows = conn.execute(
            "SELECT started_at, finished_at, message FROM ingestion_runs "
            "WHERE source = 'sec_insider_bulk'"
        ).fetchall()
        cursor = conn.execute("SELECT * FROM sec_form4_transactions")
        columns = [column[0] for column in cursor.description]
        stored = [dict(zip(columns, values, strict=True)) for values in cursor.fetchall()]
    assert manifest["writer"] == {"run_id": writer_id, "source": "sec_forms", "mode": "backfill"}
    assert quarter_rows and all(
        start == end == _LATER and message_digest(text) == digest
        for start, end, text in quarter_rows
    )
    assert stored and {row["ingested_at"] for row in stored} == {_LATER}
    for row in stored:
        run_id, entry = find_entry(
            [manifest],
            row_source="sec_insider_bulk",
            mode="backfill",
            accession=row["accession"],
            table="sec_form4_transactions",
            key=[row[c] for c in TABLE_KEYS["sec_form4_transactions"]],
            digest=row_digest(row),
        )
        assert run_id == writer_id and entry["quarter"] == "2018q4"
        assert entry["raw_sha256"] in {z["sha256"] for z in manifest["zips"]}


# --- the additive statement backfill (#2826, plan T365) ---------------------

_NET = "us-gaap:NetIncomeLoss"
_DUAL_F1 = f"{DUAL}-19-000101"
_BACKFILL_RECORDS = (
    _sf("revenue", 100, F1, AT1),
    _sf("revenue", 110, F2, AT2, comparative=True),  # restated: counted, not stored
    _sf("net_income", 7, F1, AT1, tag=_NET),
    _sf("net_income", 7, F2, AT2, tag=_NET, comparative=True),
    _sf("revenue", 50, _DUAL_F1, AT1, cik=DUAL),
    _sf("net_income", 5, _DUAL_F1, AT1, cik=DUAL, tag=_NET),
)


class _NamedStatements(_StatementSource):
    """`_StatementSource` answering only the names `settings` lists, as the
    adapter's parse reads only the configured tags."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(_BACKFILL_RECORDS)
        self._names = set(settings.edgar.statement_tags)

    def statement_facts(self, cik: str) -> list[StatementFactRecord]:
        return [r for r in super().statement_facts(cik) if r.fact_name in self._names]


def _eight_names(settings: Settings) -> Settings:
    """`settings` under the eight names held before #2826 (the defaults hold more
    since #3792), so a backfill test adds names to a store that lacks them."""
    from tradepartner.config_edgar import PRE_2826_STATEMENT_FACTS

    tags = {n: settings.edgar.statement_tags[n] for n in PRE_2826_STATEMENT_FACTS}
    edgar = settings.edgar.model_copy(update={"statement_tags": tags, "statement_fact_units": {}})
    return settings.model_copy(update={"edgar": edgar})


def _seeded_for_backfill(settings: Settings, **edgar: Any) -> tuple[Settings, Settings]:
    """A store built under the eight names with an ok index row, and the same
    settings with `net_income` added (and `edgar` applied to both)."""
    base = _eight_names(_switched(settings))
    base = base.model_copy(update={"edgar": base.edgar.model_copy(update=edgar)})
    tags = {**base.edgar.statement_tags, "net_income": [_NET]}
    added = base.model_copy(
        update={"edgar": base.edgar.model_copy(update={"statement_tags": tags})}
    )
    _edgar(base, _NamedStatements(base))
    with open_for_write(base) as conn:
        seed = SourceRun(
            "edgar_index",
            OK,
            0,
            ingest_module._index_run_cursor(base, "seed", {}, {"lag_start": "2019-01-01"}),
            ingest_module._index_run_message(base, "index seed complete", 0),
        )
        ingest_module.write_run(conn, "seed-index", NOW, NOW, seed, "rebuild_index")
    return base, added


def _backfill(
    settings: Settings, source: FilingSource | None = None, **kwargs: Any
) -> IngestResult:
    return ingest_session(
        settings,
        prices=_Prices(),
        filings=source if source is not None else _NamedStatements(settings),
        source="edgar",
        clock=lambda: NOW,
        statement_backfill=True,
        **kwargs,
    )


def _other_tables(read: Callable[[str], list[tuple[Any, ...]]]) -> dict[str, list[Any]]:
    names = [
        name
        for (name,) in read("SELECT table_name FROM information_schema.tables ORDER BY 1")
        if name not in ("statement_facts", "ingestion_runs")
    ]
    return {name: read(f"SELECT * FROM {name} ORDER BY ALL") for name in names}


def _backfill_runs(read: Callable[[str], list[tuple[Any, ...]]]) -> list[tuple[Any, ...]]:
    return read(
        "SELECT status, rows_added, chunk_cursor FROM ingestion_runs "
        "WHERE mode = 'statement_backfill' ORDER BY rowid"
    )


def test_statement_backfill_adds_only_the_new_name_and_a_rerun_adds_nothing(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    base, added = _seeded_for_backfill(settings, statement_backfill_chunk_ciks=1)
    plain = statement_counts(_edgar(base, _NamedStatements(base)).message)
    existing = _statement_rows(read)
    others = _other_tables(read)
    result = _backfill(added)
    assert result.ok, result.runs[0].message
    rows = _statement_rows(read)
    assert [r for r in rows if r[0] != "net_income"] == existing
    assert [(r[0], r[2], r[3]) for r in rows if r[0] == "net_income"] == [
        ("net_income", 7, F1),
        ("net_income", 5, _DUAL_F1),
    ]
    assert _other_tables(read) == others
    digest = ingest_module.statement_tags_digest(added)
    runs = _backfill_runs(read)
    assert runs[:2] == [
        ("partial", 1, f"statement_backfill;through={ACME};tags={digest}"),
        ("partial", 1, f"statement_backfill;through={DUAL};tags={digest}"),
    ]
    assert [r[0] for r in runs] == ["partial", "partial", OK]
    final = json.loads(runs[2][2])
    assert final["per_name"]["edgar.statement_tags"]["net_income"] == [_NET]
    assert final["touch"] == {"lag_start": "2019-01-01"}
    (message,) = read("SELECT message FROM ingestion_runs WHERE mode = 'statement_backfill' "
                      "AND status = 'ok'")[0]  # fmt: skip
    assert message.startswith(f"rule_fingerprint: {build_fingerprint(added).hash}; ")
    counts = statement_counts(message)
    # The existing names add nothing, and count exactly what a plain run counts.
    assert counts["added"] == 2
    assert (counts["restated"], counts["vintage_late"]) == (
        plain["restated"],
        plain["vintage_late"],
    )
    assert plain["restated"] == 1

    rerun = _backfill(added)
    assert rerun.ok
    assert _statement_rows(read) == rows
    assert len(_backfill_runs(read)) == 3


def test_statement_backfill_failed_chunk_keeps_the_last_commit_and_resumes(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[str], list[tuple[Any, ...]]],
) -> None:
    _, added = _seeded_for_backfill(settings, statement_backfill_chunk_ciks=1)
    original = ingest_module._write_statement_facts

    def broken(conn: Any, filings: Any, ciks: Sequence[str], *args: Any, **kw: Any) -> Any:
        counts = original(conn, filings, ciks, *args, **kw)
        if DUAL in ciks:
            raise RuntimeError("failed after the DUAL insert")
        return counts

    monkeypatch.setattr(ingest_module, "_write_statement_facts", broken)
    failed = _backfill(added)
    assert failed.runs[0].status == FAILED
    after_first = _statement_rows(read)
    assert [(r[0], r[3]) for r in after_first if r[0] == "net_income"] == [("net_income", F1)]
    assert [r[0] for r in _backfill_runs(read)] == ["partial", FAILED]

    monkeypatch.setattr(ingest_module, "_write_statement_facts", original)
    source = _NamedStatements(added)
    assert _backfill(added, source).ok
    assert set(source.calls) == {DUAL}  # resumed after the committed ACME chunk
    assert [(r[0], r[3]) for r in _statement_rows(read) if r[0] == "net_income"] == [
        ("net_income", F1),
        ("net_income", _DUAL_F1),
    ]


@pytest.mark.parametrize("change", ["list", "migration"])
def test_statement_backfill_refuses_a_non_additive_change_before_any_write(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[str], list[tuple[Any, ...]]],
    change: str,
) -> None:
    from tradepartner.store import build_fingerprint as fingerprint_module

    _, added = _seeded_for_backfill(settings)
    if change == "list":
        tags = {**added.edgar.statement_tags, "revenue": ["us-gaap:Revenues"]}
        added = added.model_copy(
            update={"edgar": added.edgar.model_copy(update={"statement_tags": tags})}
        )
    else:
        monkeypatch.setattr(
            fingerprint_module, "EDGAR_SCHEMA_VERSION", fingerprint_module.EDGAR_SCHEMA_VERSION + 1
        )
    before = (_statement_rows(read), read("SELECT count(*) FROM ingestion_runs"))
    source = _NamedStatements(added)
    result = _backfill(added, source)
    assert result.runs[0].status == FAILED
    assert "--rebuild-index" in result.runs[0].message
    assert ingest_module.statement_backfill_refusal(added) == result.runs[0].message
    assert source.calls == []
    assert (_statement_rows(read), read("SELECT count(*) FROM ingestion_runs")) == before


def test_statement_backfill_disk_floor_stops_before_a_chunk_and_the_gate_waits_for_ok(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[str], list[tuple[Any, ...]]],
) -> None:
    from tradepartner import diskfloor

    _, added = _seeded_for_backfill(settings, statement_backfill_chunk_ciks=1)
    added = added.model_copy(
        update={"ingest": added.ingest.model_copy(update={"min_free_disk_gb": 5.0})}
    )
    enabled = added.model_copy(
        update={"edgar": added.edgar.model_copy(update={"incremental_index": True})}
    )
    with pytest.raises(ValueError, match="rules changed"):
        ingest_module._index_gate(enabled)
    reads: list[int] = []

    def free(_path: Path) -> int:
        reads.append(1)
        return 10**15 if len(reads) <= 1 else 10**9

    monkeypatch.setattr(diskfloor, "free_bytes", free)
    source = _NamedStatements(added)
    stopped = _backfill(added, source)
    assert stopped.runs[0].status == FAILED
    assert "min_free_disk_gb" in stopped.runs[0].message
    assert set(source.calls) == {ACME}
    assert [r[0] for r in _backfill_runs(read)] == ["partial"]
    with pytest.raises(ValueError, match="rules changed"):
        ingest_module._index_gate(enabled)  # a partial row never opens the gate

    monkeypatch.setattr(diskfloor, "free_bytes", lambda _path: 10**15)
    assert _backfill(added).ok
    assert [r[0] for r in _backfill_runs(read)] == ["partial", "partial", OK]
    ingest_module._index_gate(enabled)  # opens on the final ok row


def test_statement_backfill_refuses_a_resume_under_another_digest(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[str], list[tuple[Any, ...]]],
) -> None:
    from tradepartner import diskfloor

    _, added = _seeded_for_backfill(settings, statement_backfill_chunk_ciks=1)
    reads: list[int] = []
    monkeypatch.setattr(
        diskfloor, "free_bytes", lambda _p: 10**15 if reads.append(1) or len(reads) <= 1 else 0
    )
    floored = added.model_copy(
        update={"ingest": added.ingest.model_copy(update={"min_free_disk_gb": 5.0})}
    )
    assert _backfill(floored).runs[0].status == FAILED
    tags = {**added.edgar.statement_tags, "operating_income": ["us-gaap:OperatingIncomeLoss"]}
    other = added.model_copy(
        update={"edgar": added.edgar.model_copy(update={"statement_tags": tags})}
    )
    before = (_statement_rows(read), _backfill_runs(read))
    result = _backfill(other)
    assert result.runs[0].status == FAILED
    assert "--rebuild-statement-facts" in result.runs[0].message
    assert (_statement_rows(read), _backfill_runs(read)) == before


def test_statement_backfill_dry_run_writes_nothing(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    _, added = _seeded_for_backfill(settings, statement_backfill_chunk_ciks=1)
    before = (_statement_rows(read), read("SELECT * FROM ingestion_runs ORDER BY ALL"))
    result = _backfill(added, dry_run=True)
    assert result.ok, result.runs[0].message
    assert "dry run" in result.runs[0].message
    assert (_statement_rows(read), read("SELECT * FROM ingestion_runs ORDER BY ALL")) == before


def test_statement_backfill_adapter_mode_makes_no_request(
    tmp_path: Path, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """The real adapter as the CLI builds it (`reuse_cached`, statement-backfill
    mode, #2887), over a transport that answers nothing: stamps from
    `filing_index`, facts from the cached `companyfacts.zip`, an accession
    with no cached stamp skipped and counted, a zip-absent CIK whose cached
    result is empty for the same latest filing carried forward. No request,
    no `submissions.zip`, no FSN or shares `facts` cache file written."""
    import zipfile

    from tradepartner.adapters import edgar_source

    settings = Settings(
        _env_file=None,
        sec_edgar_user_agent="TradePartner test-agent test@example.com",
        store={"path": str(tmp_path / "store.duckdb"), "lock_retry_seconds": 1},
        edgar={"cache_dir": str(tmp_path / "cache"), "statement_facts_enabled": True},
    )
    base, added = _seeded_for_backfill(settings)
    acme, unstamped, dual = f"{ACME}-19-000001", f"{ACME}-19-000009", f"{DUAL}-19-000001"
    with open_for_write(base) as conn:
        for cik, accession, day in ((ACME, acme, 1), (ACME, unstamped, 2), (DUAL, dual, 4)):
            insert_row(
                conn,
                "filing_index",
                {
                    "cik": cik,
                    "accession": accession,
                    "form": "10-K",
                    "company_name": "Co",
                    "filed_on": date(2019, 3, day),
                    "accepted_at": _at(2019, 3, day),
                    "listed_on": date(2019, 3, day),
                    "known_at": _at(2019, 3, day),
                    "ingested_at": NOW,
                    "source": "edgar",
                    "provenance": "filing",
                },
            )
    body = {
        "cik": int(ACME),
        "facts": {
            "us-gaap": {
                "Revenues": {"units": {"USD": [_companyfacts_entry(acme, FY18, 100)]}},
                "NetIncomeLoss": {"units": {"USD": [_companyfacts_entry(acme, FY18, 9)]}},
            }
        },
    }
    cache = tmp_path / "cache"
    (cache / "bulk").mkdir(parents=True)
    with zipfile.ZipFile(cache / "bulk" / "companyfacts.zip", "w") as archive:
        archive.writestr(f"CIK{ACME}.json", json.dumps(body))  # DUAL is absent
    # The caches an earlier nightly left: stamp metadata (no acceptance: that
    # comes from the table) and DUAL's empty result under the old tag digest.
    writer = EdgarFilingSource(base, clock=lambda: NOW)
    writer._save_stamps(ACME, {acme: SubmissionRecord(acme, "10-K", "a.htm", True, None)})
    writer._save_stamps(DUAL, {dual: SubmissionRecord(dual, "10-K", "d.htm", True, None)})
    empty = {"version": edgar_source.STATEMENT_VERSION, "cik": DUAL, "records": [], "conflicts": []}
    empty["key"] = writer._statement_key(dual)
    writer._statement_cache_path(DUAL).parent.mkdir(parents=True, exist_ok=True)
    writer._statement_cache_path(DUAL).write_text(json.dumps(empty))
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in cache.rglob("*") if p.is_file()}
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return httpx.Response(503)

    adapter = EdgarFilingSource(
        added,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        clock=lambda: NOW,
        reuse_cached=True,
        statement_backfill=True,
    )
    result = _backfill(added, adapter)
    assert result.ok, result.runs[0].message
    assert urls == []
    counts = statement_counts(result.runs[0].message)
    assert (counts["stamps_missing"], counts["absent_carried"]) == (1, 1)
    after = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in cache.rglob("*") if p.is_file()}
    changed = {p for p, state in after.items() if before.get(p) != state}
    assert changed and {p.parent.parent.name for p in changed} == {"statement_facts"}
    assert not (cache / "bulk" / "submissions.zip").exists()
    assert ("net_income", FY18[1], 9, acme) in [r[:4] for r in _statement_rows(read)]


def test_statement_backfill_refuses_a_per_name_edit_beside_the_addition(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """A per-name list is outside the hash, so T365a passes it; the final row
    would store it and the next nightly would never touch its CIKs."""
    _, added = _seeded_for_backfill(settings)
    edited = added.model_copy(
        update={"edgar": added.edgar.model_copy(update={"filename_listings_refused": [ACME]})}
    )
    before = read("SELECT count(*) FROM ingestion_runs")
    result = _backfill(edited)
    assert result.runs[0].status == FAILED
    assert "per-name list changed" in result.runs[0].message
    assert "revert it before the nightly" in result.runs[0].message
    assert read("SELECT count(*) FROM ingestion_runs") == before


def test_the_nightly_window_starts_at_the_last_index_read_not_the_backfill(
    settings: Settings,
) -> None:
    """The backfill's ok row reads no index, so T320's window start stays at
    the seed's finish while the per-name values come from the backfill row."""
    _, added = _seeded_for_backfill(settings)
    with open_for_write(added) as conn:
        later = SourceRun("edgar_index", OK, 0, '{"per_name": "backfill"}', "done")
        ingest_module.write_run(conn, "backfill-ok", NOW, NOW + timedelta(days=1), later,
                                "statement_backfill")  # fmt: skip
    with duckdb.connect(added.store.path, read_only=True) as conn:
        cursor, previous_at = ingest_module._last_ok_index_row(conn)
    assert cursor == '{"per_name": "backfill"}'
    assert previous_at == NOW


def test_the_nightly_index_read_ignores_the_backfills_finish_time(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2873: `_prepare_index` (the nightly's index step) hands `select_quarters`
    the last index-reading ok row's finish, not a later statement backfill's."""
    from tradepartner.adapters import edgar_raw, index_reconcile

    run_at = datetime(2026, 1, 3, tzinfo=UTC)
    edgar = settings.edgar.model_copy(
        update={"index_first_year": 2026, "cache_dir": str(tmp_path / "edgar-cache")}
    )
    configured = settings.model_copy(update={"edgar": edgar})
    with open_for_write(configured) as conn:
        init_schema(conn)
        for run_id, mode, finished in (
            ("night", "session", run_at - timedelta(days=2)),
            ("backfill", "statement_backfill", run_at - timedelta(days=1)),
        ):
            row = SourceRun("edgar_index", OK, 0, "{}", "done")
            ingest_module.write_run(conn, run_id, finished, finished, row, mode)
    seen: list[datetime | None] = []
    real = index_reconcile.select_quarters

    def spy(**kwargs: Any) -> Any:
        seen.append(kwargs["last_ok_run_at"])
        return real(**kwargs)

    monkeypatch.setattr(index_reconcile, "select_quarters", spy)
    monkeypatch.setattr(
        edgar_raw, "daily_index_listing", lambda *_a, **_k: {"directory": {"item": []}}
    )
    source = EdgarFilingSource(configured, clock=lambda: run_at)
    ingest_module._prepare_index(configured, source, run_at)
    assert seen == [run_at - timedelta(days=2)]


def test_statement_backfill_refuses_an_edgar_adapter_outside_its_mode(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """#2873: a real adapter built without the statement-backfill mode could
    fetch, so the session refuses it before any write."""
    _, added = _seeded_for_backfill(settings)
    before = read("SELECT count(*) FROM ingestion_runs")
    adapter = EdgarFilingSource(added, clock=lambda: NOW, reuse_cached=True)
    with pytest.raises(ValueError, match="statement-backfill mode"):
        _backfill(added, adapter)
    assert read("SELECT count(*) FROM ingestion_runs") == before


def test_incremental_rotation_ignores_retracted_and_superseded_stored_rows(
    settings: Settings, read: Callable[[str], list[tuple[Any, ...]]]
) -> None:
    """#2840: the drift check compares the as-of current rows, so a retracted
    listing and an older revision of a key are not drift."""
    edgar = settings.edgar.model_copy(update={"index_first_year": 2018, "verify_rotation_days": 1})
    configured = settings.model_copy(update={"edgar": edgar})
    with open_for_write(configured) as conn:
        init_schema(conn)
    source = _filings()
    assert _run(configured, filings=source, source="edgar", rebuild_index=True).ok
    with open_for_write(configured) as conn:
        live = conn.execute(
            "SELECT * FROM listings WHERE security_id = ? ORDER BY known_at", [ACME]
        ).fetchall()
        columns = [item[0] for item in conn.description]
        row = dict(zip(columns, live[0], strict=True))
        stale = {**row, "ticker": "OLDX", "known_at": row["known_at"] - timedelta(days=1)}
        stale["ingested_at"] = stale["known_at"]
        insert_row(conn, "listings", stale)
        insert_row(conn, "listings", retraction(stale, row["known_at"]))
        older = {
            **row,
            "class_title": "Older Title",
            "known_at": row["known_at"] - timedelta(days=2),
        }
        older["ingested_at"] = older["known_at"]
        insert_row(conn, "listings", older)
    enabled = configured.model_copy(
        update={"edgar": edgar.model_copy(update={"incremental_index": True})}
    )
    result = _run(enabled, filings=source, source="edgar")
    assert result.ok, result.runs[0].message
    message = read(
        "SELECT message FROM ingestion_runs WHERE source = 'edgar_index' ORDER BY rowid"
    )[-1][0]
    assert "incremental_drift: 0" in message


# --- T347 (#2714): daily index provenance attribution --------------------------


def test_index_manifest_credits_a_stamped_pending_row_only_to_a_body_that_lists_it(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pending row comes back with `is_daily` set whatever its first listing.
    It is entered under an earlier run's daily file only if that cached body,
    with the stored hash and held in the archive, lists it; a row whose date has
    no daily file (first listed in a quarterly `form.idx`) or whose body does not
    list it is counted `index_unattributed`, never a failed run."""
    from pydantic import SecretStr

    from tradepartner import diskfloor
    from tradepartner.adapters import edgar_raw
    from tradepartner.adapters.daily_index import parse_index_manifest
    from tradepartner.store import filing_index as stored_index
    from tradepartner.store import raw_archive

    monkeypatch.setattr(diskfloor, "free_bytes", lambda _path: 10**15)
    root = (tmp_path / "archive").resolve()
    root.mkdir()
    configured = settings.model_copy(
        update={
            "edgar": settings.edgar.model_copy(update={"cache_dir": str(tmp_path / "edgar")}),
            "tradepartner_raw_archive": SecretStr(str(root)),
        }
    )
    now = datetime(2026, 1, 9, 4, tzinfo=UTC)
    cik = "0000009999"
    body = f"10-K  New Corp  9999  20260105    edgar/data/9999/{cik}-26-000001.txt\n".encode()
    cached = edgar_raw.daily_index_file_path(2026, 1, "form.20260105.idx", settings=configured)
    cached.parent.mkdir(parents=True)
    cached.write_bytes(body)
    digest = raw_archive.archive_body(configured, body).sha256

    def listing(n: int, filed: date, listed: date) -> stored_index.Listing:
        accepted = datetime.combine(filed, datetime.min.time(), UTC)
        return stored_index.Listing(
            cik, f"{cik}-26-00000{n}", "10-K", "New Corp", filed, accepted, listed, True, 0
        )

    listed = listing(1, date(2026, 1, 5), date(2026, 1, 5))  # in the cached body
    unlisted = listing(2, date(2026, 1, 5), date(2026, 1, 5))  # same file, not in it
    quarterly = listing(3, date(2025, 12, 1), date(2026, 1, 4))  # a Sunday: no daily file
    rows = [listed, unlisted, quarterly]
    provenance = ingest_module._IndexProvenance(configured, dry_run=False)
    with open_for_write(configured) as conn:
        init_schema(conn)
        conn.execute(
            "INSERT INTO edgar_index_files (path, last_modified, size, sha256, run_id) "
            "VALUES (?, ?, ?, ?, 'earlier')",
            ["daily-index/2026/QTR1/form.20260105.idx", now, len(body), digest],
        )
        provenance.mark(conn, rows)
        stored_index.insert_listings(conn, rows, now)
        provenance.finish(conn, rows, (), run_id="night", mode="session")
    assert provenance.unattributed == 2
    assert provenance.digest is not None
    manifest = parse_index_manifest(raw_archive.read_manifest(configured, provenance.digest))
    [entry] = manifest["entries"]
    assert (entry["file_date"], entry["raw_sha256"], entry["parsed"]) == (
        "2026-01-05",
        digest,
        False,
    )
    assert [row["key"][1] for row in entry["rows"]] == [listed.accession]


# --- #2927: per-CIK reads of a full list group it once ----------------------


class _CountingIndex(tuple[FilingIndexEntry, ...]):
    """A full filing index, counting each pass over it."""

    passes = 0

    def __iter__(self) -> Iterator[FilingIndexEntry]:
        type(self).passes += 1
        return super().__iter__()


class _NoCikQuery:
    """A source with only a full index (no `filing_index_for_cik`)."""

    def __init__(self, entries: Sequence[FilingIndexEntry]) -> None:
        self.entries = entries

    def filing_index(self, since: datetime | None = None) -> Sequence[FilingIndexEntry]:
        return self.entries


def _spread_index(ciks: int, per_cik: int) -> list[FilingIndexEntry]:
    entries = [
        FilingIndexEntry(
            f"{c + 1:010d}",
            f"Co {c}",
            ("10-K", "8-K", "4")[(c + n) % 3],
            f"{c + 1:010d}-{n:02d}-{c:06d}",
            _at(2010, 1, 4) + timedelta(minutes=n * ciks + (c * 7919) % ciks),
        )
        for c in range(ciks)
        for n in range(per_cik)
    ]
    return sorted(entries, key=lambda e: (e.accepted_at, e.accession, e.cik))


def test_recorded_per_cik_fallback_groups_the_index_once_in_order() -> None:
    """#2927: `_Recorded.filing_index_for_cik` over a source with no CIK query
    scanned the whole recorded index per CIK. It now groups it once; each
    CIK's answer is the old filter's, in order, and a caller's edit of one
    answer never reaches the next."""
    walked = _spread_index(ciks=2_000, per_cik=5)
    _CountingIndex.passes = 0
    recorded = _Recorded(_NoCikQuery(_CountingIndex(walked)))  # type: ignore[arg-type]
    ciks = sorted({e.cik for e in walked})
    for cik in ciks:
        assert recorded.filing_index_for_cik(cik) == [e for e in walked if e.cik == cik]
    assert recorded.filing_index_for_cik("0000999999") == []
    recorded.filing_index_for_cik(ciks[0]).clear()
    assert recorded.filing_index_for_cik(ciks[0]) == [e for e in walked if e.cik == ciks[0]]
    assert _CountingIndex.passes == 1  # was one per CIK asked


def _old_filename_form25_counts(master: Any, delistings: Any) -> tuple[int, int]:
    """The #1662 counts as written before #2927 (a walk per Form 25)."""
    unmatched = sum(
        1
        for row in delistings.unmatched
        if any(
            security_cik(listing["security_id"]) == row.cik
            and listing["provenance"] == "filing_name"
            and listing["known_at"] <= row.accepted_at
            for listing in master.listings
        )
        and not any(
            security_cik(listing["security_id"]) == row.cik
            and listing["provenance"] == "filing_name"
            and listing["known_at"] <= row.accepted_at
            and listing["exchange"] == row.exchange
            for listing in master.listings
        )
    )
    transfers = sum(
        1
        for row in delistings.delistings
        if row["filed_at"].year < 2019
        and any(
            listing["security_id"] == row["security_id"]
            and listing["exchange"] != row["exchange"]
            and listing["known_at"] > row["filed_at"]
            and listing["provenance"] == "filing_name"
            for listing in master.listings
        )
    )
    return unmatched, transfers


def test_filename_form25_counts_equal_the_walk_and_read_the_rows_once() -> None:
    """#2927: the #1662 Form 25 counts group the `filing_name` rows once
    (by CIK, by security) instead of walking every listing per Form 25,
    with the counts the walk gave."""

    class Rows(tuple[dict[str, Any], ...]):
        passes = 0

        def __iter__(self) -> Iterator[dict[str, Any]]:
            type(self).passes += 1
            return super().__iter__()

    exchanges = ("NYSE", "NASDAQ", "NYSE_AMERICAN")
    ciks = [f"{c + 1:010d}" for c in range(60)]
    listings = [
        {
            "security_id": cik if n % 2 else f"{cik}:w",
            "provenance": ("filing_name", "filing", "snapshot_static")[(c + n) % 3],
            "known_at": _at(2015 + n, 3, 1),
            "exchange": exchanges[(c * n) % 3],
        }
        for c, cik in enumerate(ciks)
        for n in range(4)
    ]
    unmatched = tuple(
        SimpleNamespace(
            cik=cik,
            accession=f"U-{c}",
            accepted_at=_at(2016 + c % 4, 6, 1),
            exchange=exchanges[c % 3],
        )
        for c, cik in enumerate(ciks)
    )
    delisted = tuple(
        {
            "security_id": cik if c % 2 else f"{cik}:w",
            "exchange": exchanges[(c + 1) % 3],
            "filed_at": _at(2014 + c % 6, 9, 1),
        }
        for c, cik in enumerate(ciks)
    )
    master = SimpleNamespace(
        filename_enabled=True,
        filename_counts={},
        filename_form25_accessions=(),
        listings=Rows(listings),
    )
    delistings = SimpleNamespace(unmatched=unmatched, delistings=delisted)
    old_unmatched, old_transfers = _old_filename_form25_counts(
        SimpleNamespace(listings=listings), delistings
    )
    assert old_unmatched and old_transfers  # the fixture exercises both counts
    Rows.passes = 0
    text = ingest_module._filename_counts(master, delistings, SimpleNamespace())  # type: ignore[arg-type]
    assert f"; filename_form25_unmatched: {old_unmatched};" in f"{text};"
    assert f"; filename_transfers_delisted: {old_transfers};" in f"{text};"
    assert Rows.passes == 1  # was 2 per unmatched Form 25 plus 1 per pre-2019 delisting


# --- T351 (#2987): Form 4 rule 5 comparison in the ingest driver -----------------------


def _rule5_settings(settings: Settings, tmp_path: Path, threshold: str | None) -> Settings:
    enabled = _archive_settings(settings, tmp_path)
    update = {"form4_compare_threshold": None if threshold is None else Decimal(threshold)}
    return enabled.model_copy(update={"events": enabled.events.model_copy(update=update)})


def _disagreeing(case: _Form4Xml, accession: str, *, agree: bool = False) -> BulkAccession:
    """A bulk record that routes to XML (a 4/A header against the submissions 4) and,
    unless `agree`, holds a different share count than the XML."""
    record = case.bulk_record(accession)
    rows = record.transactions
    if not agree:
        rows = (replace(rows[0], shares=rows[0].shares + 1), *rows[1:])
    return replace(record, document_type="4/A", transactions=rows)


def _manifests(root: Path) -> list[dict[str, Any]]:
    from tradepartner.adapters.form4_archive import parse_manifest

    return [parse_manifest(p.read_bytes()) for p in sorted((root / "manifests").iterdir())]


def _markers(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for e in manifest["entries"] if e["row_source"] == "form4_compare_marker"]


_RULE5_OTHER = "0000320193-26-000124"


def _rule5_case(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, threshold: str | None
) -> _Form4Xml:
    enabled = _rule5_settings(settings, tmp_path, threshold)
    case = _Form4Xml(enabled, monkeypatch, accession="0000320193-26-000123", extra=(_RULE5_OTHER,))
    case.bulk = InsiderBulk(
        {
            case.accession: _disagreeing(case, case.accession),
            _RULE5_OTHER: _disagreeing(case, _RULE5_OTHER, agree=True),
        }
    )
    return case


def test_form4_rule5_below_threshold_stores_the_xml_row_and_a_marker(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One disagreeing accession of two (0.5) is below a 0.6 threshold: the run stores
    both XML rows, reports 1 of 2 in the existing message format and writes one
    unresolved marker (both values, trusted choice, checked zip) in the manifest."""
    case = _rule5_case(settings, tmp_path, monkeypatch, "0.6")
    added, message, _p = case.run(fixture_store, case.now)
    assert added > 0
    assert "form4_compare_disagree=1; form4_compare_compared=2; form4_compare_threshold=0.6" in (
        message
    )
    assert "form4_compare_markers=1" in message
    manifest = _manifests(tmp_path / "archive")[-1]
    (marker,) = _markers(manifest)
    zip_sha = hashlib.sha256(b"insider zip v1").hexdigest()
    assert marker["status"] == "unresolved" and marker["accession"] == case.accession
    assert marker["field"] == "shares" and marker["trusted"] == "xml"
    assert marker["zip_sha256"] == zip_sha and marker["bulk"] != marker["xml"]
    stored = fixture_store.execute(
        "SELECT shares FROM sec_form4_transactions WHERE accession = ? ORDER BY line_no",
        [case.accession],
    ).fetchall()
    assert Decimal(str(stored[0][0])) == case.parsed.transactions[0].shares  # the XML row


def test_form4_rule5_at_or_above_threshold_fails_the_run_naming_the_accession(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tradepartner.adapters.form4_bulk_route import Form4CompareThresholdError

    case = _rule5_case(settings, tmp_path, monkeypatch, "0.5")  # 1 of 2 is at the line
    with pytest.raises(Form4CompareThresholdError, match=case.accession) as raised:
        case.run(fixture_store, case.now)
    (digest_file,) = (tmp_path / "archive" / "manifests").iterdir()
    assert f"provenance_sha256={digest_file.name}" in str(raised.value)
    assert "form4_compare_markers=1" in str(raised.value)
    (manifest,) = _manifests(tmp_path / "archive")  # the offending accession is recorded
    assert [m["accession"] for m in _markers(manifest)] == [case.accession]


def test_form4_rule5_unset_threshold_reports_only(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _rule5_case(settings, tmp_path, monkeypatch, None)
    _added, message, _p = case.run(fixture_store, case.now)
    assert "form4_compare_disagree=1; form4_compare_compared=2; form4_compare_threshold=unset" in (
        message
    )
    assert "form4_compare_markers=0" in message
    assert all(_markers(m) == [] for m in _manifests(tmp_path / "archive"))


def test_form4_rule5_zero_eligible_is_unchecked(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enabled = _rule5_settings(settings, tmp_path, "0.01")
    case = _Form4Xml(enabled, monkeypatch, accession="0000320193-26-000123")  # no bulk record
    _added, message, _p = case.run(fixture_store, case.now)
    assert "form4_compare_disagree=0; form4_compare_compared=0" in message


def test_form4_rule5_marker_is_carried_without_a_request_or_rewrite(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unchanged zip keeps the marker with no request and no row rewritten; the
    offline nightly reads only the latest manifest, so the older one may be absent."""
    case = _rule5_case(settings, tmp_path, monkeypatch, "0.6")
    case.run(fixture_store, case.now)
    rows = fixture_store.execute("SELECT * FROM sec_form4_transactions ORDER BY 1, 2, 3").fetchall()
    case.fetches.clear()
    case.run(fixture_store, case.now + timedelta(days=1), "writer-2")
    assert case.fetches == []
    first, second = _manifests(tmp_path / "archive")[:2]
    assert len(_markers(first) + _markers(second)) == 2  # carried, not dropped
    root = tmp_path / "archive" / "manifests"
    older = [p for p in root.iterdir() if parse_manifest_run(p) == "writer-1"]
    assert len(older) == 1
    older[0].unlink()  # the offline nightly: only the latest manifest is local
    case.run(fixture_store, case.now + timedelta(days=2), "writer-3")
    assert case.fetches == []
    latest = [m for m in _manifests(tmp_path / "archive") if m["writer"]["run_id"] == "writer-3"]
    assert [m["accession"] for m in _markers(latest[0])] == [case.accession]
    assert (
        fixture_store.execute("SELECT * FROM sec_form4_transactions ORDER BY 1, 2, 3").fetchall()
        == rows
    )


def parse_manifest_run(path: Path) -> str:
    from tradepartner.adapters.form4_archive import parse_manifest

    return str(parse_manifest(path.read_bytes())["writer"]["run_id"])


@pytest.mark.parametrize("still_disagrees", [True, False])
def test_form4_rule5_changed_zip_rechecks_the_marker(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    still_disagrees: bool,
) -> None:
    """A changed bulk zip refetches and recompares the marked accession: the new
    manifest holds an updated marker (new zip, both values) or a resolved one, and the
    held fact is never rewritten."""
    case = _rule5_case(settings, tmp_path, monkeypatch, "0.6")
    case.run(fixture_store, case.now)
    rows = fixture_store.execute("SELECT * FROM sec_form4_transactions ORDER BY 1, 2, 3").fetchall()
    case.zip = b"insider zip v2"
    case.bulk = InsiderBulk(
        {
            case.accession: _disagreeing(case, case.accession, agree=not still_disagrees),
            _RULE5_OTHER: _disagreeing(case, _RULE5_OTHER, agree=True),
        }
    )
    case.fetches.clear()
    case.run(fixture_store, case.now + timedelta(days=1), "writer-2")
    assert sorted(case.fetches) == sorted([case.accession, _RULE5_OTHER])
    latest = next(
        m for m in _manifests(tmp_path / "archive") if m["writer"]["run_id"] == "writer-2"
    )
    marks = _markers(latest)
    if still_disagrees:
        (mark,) = [m for m in marks if m["status"] == "unresolved"]
        assert mark["accession"] == case.accession
        assert mark["zip_sha256"] == hashlib.sha256(b"insider zip v2").hexdigest()
    else:
        assert {(m["accession"], m["status"]) for m in marks} == {
            (case.accession, "resolved"),
            (_RULE5_OTHER, "resolved"),
        }
    assert (
        fixture_store.execute("SELECT * FROM sec_form4_transactions ORDER BY 1, 2, 3").fetchall()
        == rows
    )


def test_form4_rule5_threshold_needs_the_raw_archive(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enabled = _archive_settings(settings, tmp_path, on=False)
    enabled = enabled.model_copy(
        update={
            "events": enabled.events.model_copy(update={"form4_compare_threshold": Decimal("0.5")})
        }
    )
    case = _Form4Xml(enabled, monkeypatch, accession="0000320193-26-000123")
    with pytest.raises(ValueError, match="raw archive"):
        ingest_module._write_form4_bulk(
            fixture_store, enabled, case.source, frozenset({case.issuer}), case.now
        )


def test_form4_rule5_markers_survive_a_run_that_skips_the_form4_step(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later writer that does not run the Form 4 step (or has the threshold unset)
    still copies the unresolved markers into its manifest."""
    case = _rule5_case(settings, tmp_path, monkeypatch, "0.6")
    case.run(fixture_store, case.now)
    unset = case.settings.model_copy(
        update={"events": case.settings.events.model_copy(update={"form4_compare_threshold": None})}
    )
    provenance = ingest_module._Form4Provenance.start(unset, run_id="writer-2", writer="sec_forms")
    ingest_module._write_sec_forms(
        fixture_store, unset, case.source, lambda: [], frozenset(), case.now,
        form4=False, provenance=provenance,
    )  # fmt: skip
    digest = provenance.finish()
    from tradepartner.adapters.form4_archive import parse_manifest

    manifest = parse_manifest((tmp_path / "archive" / "manifests" / digest).read_bytes())
    assert [m["accession"] for m in _markers(manifest)] == [case.accession]


@pytest.mark.parametrize("threshold", ["0.6", None])
def test_form4_rule5_unreadable_latest_manifest_with_markers_fails_the_run(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    threshold: str | None,
) -> None:
    """The prior run recorded markers (`form4_compare_markers=1`), so an unreadable
    latest manifest could lose them: the run fails, with the threshold set or unset."""
    case = _rule5_case(settings, tmp_path, monkeypatch, "0.6")
    case.run(fixture_store, case.now)
    fixture_store.execute(
        "UPDATE ingestion_runs SET message = message || '; form4_compare_markers=2' "
        "WHERE source = 'sec_forms'"
    )
    for path in (tmp_path / "archive" / "manifests").iterdir():
        path.unlink()
    case.settings = _rule5_settings(settings, tmp_path, threshold)
    with pytest.raises(RuntimeError, match="unreadable"):
        case.run(fixture_store, case.now + timedelta(days=1), "writer-2")


def test_form4_rule5_unreadable_latest_manifest_without_markers_proceeds_and_counts(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The prior run recorded none (an offline manifest on a normal night): nothing can
    be lost, so the run succeeds and counts the unread manifest."""
    case = _rule5_case(settings, tmp_path, monkeypatch, None)
    case.run(fixture_store, case.now)  # threshold unset: markers=0
    for path in (tmp_path / "archive" / "manifests").iterdir():
        path.unlink()
    counts: Counter[str] = Counter()
    provenance = ingest_module._Form4Provenance.start(
        case.settings, run_id="writer-2", writer="sec_forms"
    )
    ingest_module._carry_markers(fixture_store, case.settings, provenance, counts)
    assert counts["sec_forms_provenance_manifest_unread"] == 1
    assert provenance is not None and provenance.markers == []
    _added, message, _p = case.run(fixture_store, case.now + timedelta(days=1), "writer-3")
    assert "sec_forms_provenance_manifest_unread: 1" in message


def test_form4_rule5_a_failed_runs_manifest_is_not_the_marker_chain_head(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _rule5_case(settings, tmp_path, monkeypatch, "0.6")
    case.run(fixture_store, case.now)
    later = case.now + timedelta(days=1)
    fixture_store.execute(
        "INSERT INTO ingestion_runs (run_id, source, mode, status, started_at, finished_at, "
        "rows_added, chunk_cursor, message) VALUES ('bad', 'sec_forms', 'backfill', 'failed', "
        "?, ?, 0, 'x', ?)",
        [later, later, "provenance_sha256=" + "0" * 64],
    )
    counts: Counter[str] = Counter()
    assert ingest_module._latest_form4_manifest(fixture_store, case.settings, counts) is not None
    assert counts["sec_forms_provenance_manifest_unread"] == 0


def test_form4_rule5_marker_count_rides_with_the_digest_on_every_writer_message(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A writer that skips the Form 4 step still carries markers into its manifest, and
    its message names them next to the digest, so a later unreadable manifest fails."""
    case = _rule5_case(settings, tmp_path, monkeypatch, "0.6")
    case.run(fixture_store, case.now)
    provenance = ingest_module._Form4Provenance.start(
        case.settings, run_id="writer-2", writer="sec_forms"
    )
    ingest_module._write_sec_forms(
        fixture_store, case.settings, case.source, lambda: [], frozenset(), case.now,
        form4=False, provenance=provenance,
    )  # fmt: skip
    clause = ingest_module._provenance_clause(provenance)
    assert clause.endswith("; form4_compare_markers=1")
    ingest_module.write_run(
        fixture_store, "writer-2", case.now + timedelta(days=1), case.now + timedelta(days=1),
        SourceRun("sec_forms", "ok", 0, "since=x", f"0 subjects{clause}"), mode="backfill",
    )  # fmt: skip
    for path in (tmp_path / "archive" / "manifests").iterdir():
        path.unlink()
    with pytest.raises(RuntimeError, match="unreadable"):
        case.run(fixture_store, case.now + timedelta(days=2), "writer-3")


# --- #2994: a marked accession re-fetched as XML ------------------------------------


def _marked_unstored(
    case: _Form4Xml, conn: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run 1: the disagreeing accession is in the order sample (two bulk rows), so its
    XML is fetched, compared and marked, but the route's stamp has no submissions
    filing date, so it is never stored."""
    record = _disagreeing(case, case.accession)
    sampled = replace(record, rows=(object(), object()))  # type: ignore[arg-type]
    case.bulk = InsiderBulk(
        {case.accession: sampled, _RULE5_OTHER: _disagreeing(case, _RULE5_OTHER, agree=True)}
    )
    fetch = case.source._fetch_submissions

    def undated(*args: Any) -> Any:
        records = dict(fetch(*args).records)
        if case.accession in records:
            records[case.accession] = replace(records[case.accession], filing_date=None)
        return SimpleNamespace(records=records)

    monkeypatch.setattr(case.source, "_fetch_submissions", undated)
    _added, message, _p = case.run(conn, case.now)
    monkeypatch.setattr(case.source, "_fetch_submissions", fetch)
    assert "form4_compare_markers=1" in message
    held = conn.execute(
        "SELECT count(*) FROM sec_form4_transactions WHERE accession = ?", [case.accession]
    ).fetchone()
    assert held is not None and held[0] == 0  # marked, never stored


@pytest.mark.parametrize("still_disagrees", [True, False])
def test_form4_rule5_marked_accession_refetched_as_xml_updates_its_marker(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    still_disagrees: bool,
) -> None:
    """Run 1 marks a sampled accession it cannot store (no stamp). Run 2 routes it to XML
    as a marked accession and compares it again: agreeing sources leave a resolved
    marker and no unresolved count; a disagreement stays unresolved."""
    case = _rule5_case(settings, tmp_path, monkeypatch, "0.6")
    _marked_unstored(case, fixture_store, monkeypatch)
    case.bulk = InsiderBulk(
        {
            case.accession: _disagreeing(case, case.accession, agree=not still_disagrees),
            _RULE5_OTHER: _disagreeing(case, _RULE5_OTHER, agree=True),
        }
    )
    from tradepartner.adapters.form4_bulk_route import Form4CompareThresholdError

    later = case.now + timedelta(days=1)
    if still_disagrees:  # the run's only comparison disagrees: 1 of 1 fails the run
        with pytest.raises(Form4CompareThresholdError, match="form4_compare_markers=1"):
            case.run(fixture_store, later, "writer-2")
    else:
        _added, message, _p = case.run(fixture_store, later, "writer-2")
        assert "form4_compare_markers=0" in message
        assert "sec_forms_compare_marker_resolved: 1" in message
    latest = next(
        m for m in _manifests(tmp_path / "archive") if m["writer"]["run_id"] == "writer-2"
    )
    statuses = {m["status"] for m in _markers(latest) if m["accession"] == case.accession}
    assert statuses == ({"unresolved"} if still_disagrees else {"resolved"})


def test_form4_rule5_marked_accession_refetched_uncompared_stays_marked_and_counts(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A marked accession whose bulk record is no longer a fair comparison side (here
    its identity check now fails) is stored from XML but not compared: the marker stays
    unresolved and the run counts it."""
    case = _rule5_case(settings, tmp_path, monkeypatch, "0.6")
    _marked_unstored(case, fixture_store, monkeypatch)
    case.bulk = InsiderBulk(
        {
            case.accession: replace(_disagreeing(case, case.accession), identity_bad=True),
            _RULE5_OTHER: _disagreeing(case, _RULE5_OTHER, agree=True),
        }
    )
    _added, message, _p = case.run(fixture_store, case.now + timedelta(days=1), "writer-2")
    assert "form4_compare_markers=1" in message
    assert "sec_forms_compare_marker_uncompared: 1" in message


def test_form4_rule5_threshold_refuses_a_field_trusted_to_bulk(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A field trusted to the bulk set would be stored as `sec_form4_xml` under the XML
    body's hash, a row no re-derive from the kept XML reproduces: with the threshold
    set (the only case the declaration changes a stored row) the writer refuses it."""
    case = _rule5_case(settings, tmp_path, monkeypatch, "0.6")
    events = case.settings.events.model_copy(update={"form4_compare_trusted": {"shares": "bulk"}})
    case.settings = case.settings.model_copy(update={"events": events})
    with pytest.raises(ValueError, match="trusted to the bulk set"):
        case.run(fixture_store, case.now)
    assert not (tmp_path / "archive" / "manifests").exists() or not any(
        (tmp_path / "archive" / "manifests").iterdir()
    )


def test_a_transient_5xx_failure_never_marks_the_cik_quarantined_in_the_touch_cursor(
    settings: Settings,
) -> None:
    """#3814: a `transient` entry past `max_filing_failures` stays touchable
    (like a collision); a plain fetch failure at the same count does not."""
    limit = settings.edgar.max_filing_failures

    class Source:
        def _failure_store(self) -> dict[str, dict[str, Any]]:
            return {
                f"{ACME}-19-000001": {"kind": "transient", "count": limit + 5},
                f"{ACME}-19-000002": {"kind": "fetch", "count": limit},
            }

    out = ingest_module._touch_after_build(settings, Source(), {}, [])
    assert out["failures"][f"{ACME}-19-000001"][1] is False
    assert out["failures"][f"{ACME}-19-000002"][1] is True


def _enabled_with_acme(settings: Settings) -> tuple[Settings, SecFormFiling]:
    assert _run(settings, source="edgar").ok
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    filing = SecFormFiling(
        "0000950123-19-000014",
        "SC 13D",
        NOW - timedelta(hours=1),
        SESSION,
        (ACME,),
        ("0000222222",),
    )
    return enabled, filing


def test_13d_chunk_runs_the_input_validation_gate(settings: Settings, tmp_path: Path) -> None:
    enabled, filing = _enabled_with_acme(settings)

    class Bad(FixtureFilingSource):
        validation_failures: ValidationFailures

        def sec_forms_13d(self, subjects: frozenset[str] | None = None) -> list[SecFormFiling]:
            self.validation_failures.record("submissions", f"CIK{ACME}.json", ValueError("bad"))
            return [filing]

    def make(**kwargs: Any) -> Bad:
        source = Bad(**kwargs)
        source.validation_failures = ValidationFailures(tmp_path / "validation", lambda: NOW)
        return source

    run = ingest_module._ingest_13d_chunk(
        enabled, _filings(cls=make), NOW, lambda: NOW, "c", dry_run=False, fenced=frozenset()
    )
    assert run.status == FAILED
    with duckdb.connect(enabled.store.path, read_only=True) as conn:
        assert conn.execute("SELECT count(*) FROM sec_filing_events").fetchone() == (0,)


def test_13d_chunk_writes_nothing_for_fenced_ciks(settings: Settings) -> None:
    enabled, filing = _enabled_with_acme(settings)
    source = _filings()
    source._sec_forms_13d = [filing]
    run = ingest_module._ingest_13d_chunk(
        enabled, source, NOW, lambda: NOW, "c", dry_run=False, fenced=frozenset({ACME})
    )
    assert run.status == OK
    with duckdb.connect(enabled.store.path, read_only=True) as conn:
        assert conn.execute("SELECT count(*) FROM sec_filing_events").fetchone() == (0,)


def test_13d_chunk_gets_the_fence_from_session_and_backfill(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Session, backfill and rebuild pass the CIKs fenced by EDGAR (#3550)."""
    from tradepartner import backfill as backfill_module

    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    seen: list[frozenset[str]] = []
    real = ingest_module._ingest_13d_chunk

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs["fenced"])
        return real(*args, **kwargs)

    real_prefetch = ingest_module._prefetch

    def prefetch(recorded: Any, settings: Settings, *, dry_run: bool, **kwargs: Any) -> None:
        real_prefetch(recorded, settings, dry_run=dry_run, **kwargs)
        recorded.fenced = frozenset({ACME})

    monkeypatch.setattr(ingest_module, "_ingest_13d_chunk", spy)
    monkeypatch.setattr(backfill_module, "_ingest_13d_chunk", spy)
    monkeypatch.setattr(ingest_module, "_prefetch", prefetch)
    monkeypatch.setattr(backfill_module, "_prefetch", prefetch)
    assert _run(enabled, source="all").ok
    backfill_module.backfill(
        enabled,
        prices=_Prices(),
        filings=_filings(),
        since=date(2019, 6, 28),
        source="edgar",
        clock=lambda: NOW,
    )
    real_rebuild = ingest_module._rebuild_index_session

    def rebuild(*args: Any, **kwargs: Any) -> Any:
        result = real_rebuild(*args, **kwargs)
        kwargs["fenced_out"].add(ACME)
        return result

    monkeypatch.setattr(ingest_module, "_rebuild_index_session", rebuild)
    rebuilt = enabled.model_copy(
        update={"edgar": enabled.edgar.model_copy(update={"index_first_year": 2018})}
    )
    rebuild_result = _run(rebuilt, source="edgar", rebuild_index=True)
    assert rebuild_result.ok, rebuild_result.runs
    assert seen == [frozenset({ACME}), frozenset({ACME}), frozenset({ACME})]


@pytest.mark.parametrize("backfill", [False, True])
def test_13d_fetch_and_write_use_only_priced_subjects(settings: Settings, backfill: bool) -> None:
    assert _run(settings, source="all").ok
    with open_for_write(settings) as conn:
        conn.execute("DELETE FROM prices_daily WHERE security_id IN (?, ?)", [DUAL, DUAL_B])
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    source = _filings()
    seen: list[frozenset[str]] = []
    filing = SecFormFiling(
        "0000950123-19-000099",
        "SC 13D",
        NOW - timedelta(hours=1),
        SESSION,
        (ACME, DUAL),
        ("0000222222",),
    )

    def fetch(
        subjects: frozenset[str] | None = None, _window: object = None
    ) -> list[SecFormFiling]:
        assert subjects is not None
        seen.append(subjects)
        return [filing]

    source.sec_forms_13d = fetch  # type: ignore[method-assign]
    if backfill:
        result = ingest_module.ingest_sec_forms(
            enabled, cast(EdgarFilingSource, source), clock=lambda: NOW
        )
    else:
        result = _run(enabled, filings=source, source="edgar")
    assert result.runs[-1].status == OK
    assert seen == [frozenset({ACME, SPY_TRUST})]
    assert "2 subjects" in result.runs[-1].message
    with duckdb.connect(enabled.store.path, read_only=True) as conn:
        assert conn.execute("SELECT subject_cik FROM sec_filing_events").fetchall() == [(ACME,)]


def test_sec_forms_lock_open_error_records_failure_and_work_raise_releases_lock(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    enabled = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )
    real_open = os.open

    def broken_open(path: str | Path, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
        if str(path).endswith((".sec_forms.lock", ".sec_forms_current.lock")):
            raise OSError("lock file denied")
        return cast(int, real_open(path, flags, mode, **kwargs))

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", broken_open)
        result = _run(enabled, source="all")
    assert result.runs[-1].source == "sec_forms"
    assert result.runs[-1].status == FAILED
    assert "OSError: lock file denied" in result.runs[-1].message
    with duckdb.connect(enabled.store.path, read_only=True) as conn:
        assert conn.execute(
            "SELECT status FROM ingestion_runs WHERE source = 'sec_forms'"
        ).fetchall() == [(FAILED,)]

    def raises() -> SourceRun:
        raise RuntimeError("work failed")

    with pytest.raises(RuntimeError, match="work failed"):
        ingest_module._with_sec_forms_lock(enabled, "c", raises)
    run = SourceRun("sec_forms", OK, 0, "c", "acquired")
    assert ingest_module._with_sec_forms_lock(enabled, "c", lambda: run) == run


class _PhaseLog:
    """A fake `Progress`: the phases and ticks `_build_filings` reports (#4016)."""

    def __init__(self) -> None:
        self.events: list[tuple[str, int, int | None]] = []
        self._phase = ""

    def phase(self, name: str, done: int = 0, total: int | None = None) -> None:
        self._phase = name
        self.events.append((name, done, total))

    def tick(self, done: int, total: int | None = None) -> None:
        self.events.append((self._phase, done, total))


def test_build_filings_ticks_every_cik_loop_under_its_own_phase(settings: Settings) -> None:
    """Each per-CIK loop has its own phase and a last tick at the total, so the
    label is never stale and the final partial batch is reported (#4016)."""
    on = settings.model_copy(
        update={
            "edgar": settings.edgar.model_copy(
                update={"statement_facts_enabled": True, "filing_events_enabled": True}
            ),
            "progress": settings.progress.model_copy(update={"fetch_companies_per_tick": 2}),
        }
    )
    log = _PhaseLog()
    _build_filings(_filings(), on, NOW, fetch=True, progress=cast(Progress, log))
    phases = list(dict.fromkeys(name for name, _, _ in log.events))
    assert phases == [
        "build master",
        "build delistings",
        "build classifications",
        "fetch companies",
        "fetch statement facts",
        "fetch filing events",
        "build facts",
    ]
    for loop in ("fetch companies", "fetch statement facts", "fetch filing events"):
        ticks = [(d, t) for name, d, t in log.events if name == loop and t is not None]
        assert ticks[-1][0] == ticks[-1][1] > 0  # the last tick reaches the total
    plain = _build_filings(_filings(), on, NOW)  # progress=None: unchanged
    assert plain[0] is not None
