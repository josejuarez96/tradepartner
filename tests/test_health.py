"""Tests for `tradepartner.health` (spec req 11 and "Health and page"; plan T18).

Metrics run on the fixture store at the close of 2020-06-30, the fixture's
common end session, where every fixture row is known. Each integrity rule
is shown to fail on one injected violation and to name only itself. Rules
the schema's own constraints already block (NULL `known_at`, duplicates,
provenance outside the table's set) are injected into an unconstrained
copy of the fixture store, the shape a store built by other code, or a
future schema, could have.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import polars as pl
import pytest
from conftest import (
    PROBE_CHUNKS,
    assert_chunks_are_the_probe_set,
    failing_chunks,
    probe_chunk,
)
from lookahead.harness import PROBE_EPSILON, TruncatedStore, probe_timestamps
from pydantic import ValidationError

from tradepartner import health, ingest
from tradepartner.calendar import (
    all_sessions,
    last_completed_session,
    last_session_of_month,
    previous_session,
    session_close,
    sessions_in_month_window,
)
from tradepartner.config import Settings, parse_accepted_same_day_pair
from tradepartner.gap import survivorship_gap
from tradepartner.health import (
    BARS_ON_SESSIONS,
    BORROW_STATUS_UNIQUE,
    CHAIN_IDS_DISTINCT_CIKS,
    CHAIN_KNOWN_AT_GE_SUCCESSOR_ROWS,
    CHAIN_KNOWN_AT_LE_INGESTED_AT,
    CHAIN_NOT_REVIEWED,
    CHAIN_PREDECESSOR_NO_BAR_AFTER_HANDOVER,
    CHAIN_PRICE_BREAK,
    CHAIN_SUCCESSOR_LISTED_UNDER_PREDECESSOR_TICKER,
    COVERAGE_REFERENCE_NAMES,
    DUPLICATE_DIVIDENDS,
    FIGI_TYPES_DISAGREEMENTS,
    FILENAME_LISTING_VALID_FROM,
    FILING_EVENTS_FORM_ALLOWED,
    FILING_EVENTS_ITEMS_NOT_NULL,
    FILING_EVENTS_KNOWN_AT_IS_ACCEPTED_AT,
    FILING_EVENTS_UNIQUE,
    INDEX_MEMBERS_MISSING,
    INTEGRITY_RULES,
    KNOWN_AT_NOT_AFTER_INGESTED_AT,
    KNOWN_AT_NOT_NULL,
    LISTING_TICKER_CHARACTERS,
    NO_BARS_AFTER_DELISTING,
    NO_DUPLICATE_BARS,
    NON_OVERLAPPING_LISTINGS,
    OLD_ID_BARS_AFTER_SUCCESSOR,
    PROVENANCE_ALLOWED,
    RATE_KNOWN_AT,
    RATE_UNIQUE,
    RATE_VALUE_FINITE,
    SESSION_HOLES,
    SOURCE_NOT_NULL,
    STATEMENT_BASIS_ALLOWED,
    STATEMENT_DERIVED_MATCHES_COMPONENTS,
    STATEMENT_PERIOD_DAYS,
    STATIC,
    CoverageReference,
    HealthReport,
    IndexMembersCheck,
    IntegrityCheck,
    _bars_after_delisting,
    _overlapping_listings,
    bar_gaps,
    chain_candidates_from_message,
    clock_suspect,
    coverage,
    coverage_reference,
    delisted_names,
    figi_types,
    filing_event_counts,
    form4_compare_from_message,
    health_report,
    health_verdict,
    incremental_edgar_counts,
    integrity_checks,
    last_ingests,
    listed_without_bars,
    sample_sessions,
    stale_gap_expected,
    statement_counts,
    statement_coverage,
    static_reliance,
    unclassifiable,
)
from tradepartner.store.asof import prices_as_of
from tradepartner.store.db import configure_connection, insert_row
from tradepartner.store.delistings import listing_ends_as_of
from tradepartner.store.dividend_reviews import ReviewedGroup, reviewed_groups
from tradepartner.store.drift_check import DriftReport, drift_message
from tradepartner.store.index_members import IndexInterval, IndexMembers, IndexMembersError
from tradepartner.store.master import first_session
from tradepartner.store.schema import TABLE_NAMES, TABLE_PROVENANCE_VALUES

T_END = session_close(date(2020, 6, 30))


def test_listing_ticker_characters_counts_bad_stored_rows(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    row = {
        "security_id": "SEC_STATIC_PRE2019",
        "ticker": '"CNA"',
        "exchange": "NYSE",
        "class_title": None,
        "valid_from": date(2018, 9, 4),
        "known_at": datetime(2021, 1, 1, tzinfo=UTC),
        "ingested_at": datetime(2021, 1, 1, tzinfo=UTC),
        "source": "edgar",
        "provenance": "snapshot",
    }
    for ticker in ('"CNA"', '"""CDTX"""', "BAD SPACE", "BRK.B", "BF-B"):
        insert_row(fixture_store, "listings", row | {"ticker": ticker})
    check = next(
        check
        for check in integrity_checks(fixture_store, T_END, _settings())
        if check.rule == LISTING_TICKER_CHARACTERS
    )
    assert dict(zip(check.violations["ticker"], check.violations["rows"], strict=True)) == {
        '"CNA"': 1,
        '"""CDTX"""': 1,
        "BAD SPACE": 1,
    }
    assert LISTING_TICKER_CHARACTERS in health_report(fixture_store, T_END, _settings()).failures


def test_filename_health_counts_and_rejects_bad_10k_date(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    known = datetime(2018, 9, 4, 20, 0, tzinfo=UTC)
    row = {
        "security_id": "SEC_STATIC_PRE2019",
        "ticker": "FNAME",
        "exchange": "NYSE",
        "class_title": None,
        "valid_from": date(2018, 9, 4),
        "known_at": known,
        "ingested_at": T_END,
        "source": "edgar",
        "provenance": "filing_name",
    }
    insert_row(fixture_store, "listings", row)
    report = health_report(fixture_store, T_END, _settings())
    assert report.filename_listings.rows >= 1
    assert FILENAME_LISTING_VALID_FROM not in report.failures
    fixture_store.execute("DELETE FROM listings WHERE ticker = 'FNAME'")
    insert_row(fixture_store, "listings", row | {"valid_from": date(2018, 9, 5)})
    report = health_report(fixture_store, T_END, _settings())
    assert FILENAME_LISTING_VALID_FROM in report.failures


def test_filename_health_reports_untraded_form25_last_resort(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    settings = _settings()
    cik = "0000099998"
    known = datetime(2018, 6, 1, 20, 30, tzinfo=UTC)
    insert_row(
        fixture_store,
        "securities",
        {
            "security_id": cik,
            "cik": cik,
            "name": "Fallback",
            "benchmark": False,
            "known_at": known,
            "ingested_at": T_END,
            "source": "edgar",
            "provenance": "filing",
        },
    )
    insert_row(
        fixture_store,
        "listings",
        {
            "security_id": cik,
            "ticker": "FALL",
            "exchange": "NASDAQ",
            "class_title": None,
            "valid_from": first_session(settings),
            "known_at": known,
            "ingested_at": T_END,
            "source": "edgar",
            "provenance": "filing_name",
        },
    )
    report = health_report(fixture_store, T_END, settings)
    assert report.filename_listings.only_listing == 1
    assert cik in report.filename_listings.no_bars["security_id"].to_list()
    assert FILENAME_LISTING_VALID_FROM not in report.failures


def test_filename_only_listing_counts_the_listing_live_at_t_not_all_history(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # #1662: a security with a filed row earlier and a filing_name row as its
    # live listing relies on the filing name at T; one whose filing_name row
    # is the older one and a filed row the live one does not.
    settings = _settings()
    known = datetime(2018, 6, 1, 20, 30, tzinfo=UTC)
    for cik, first, second in (
        ("0000099991", "filing", "filing_name"),
        ("0000099992", "filing_name", "filing"),
    ):
        insert_row(
            fixture_store,
            "securities",
            {
                "security_id": cik,
                "cik": cik,
                "name": "Mixed",
                "benchmark": False,
                "known_at": known,
                "ingested_at": T_END,
                "source": "edgar",
                "provenance": "filing",
            },
        )
        for ticker, provenance, valid_from in (
            ("MIXA", first, date(2018, 6, 1)),
            ("MIXB", second, date(2019, 6, 3)),
        ):
            insert_row(
                fixture_store,
                "listings",
                {
                    "security_id": cik,
                    "ticker": ticker,
                    "exchange": "NASDAQ",
                    "class_title": None,
                    "valid_from": valid_from,
                    "known_at": datetime.combine(valid_from, datetime.min.time(), tzinfo=UTC),
                    "ingested_at": T_END,
                    "source": "edgar",
                    "provenance": provenance,
                },
            )
    report = health_report(fixture_store, T_END, settings)
    assert report.filename_listings.only_listing == 1


#: Close of 2018-10-25: after SEC_TRANSFER's Form 25, before its NASDAQ
#: listing is known (fixture README), so it counts as delisted there.
T_TRANSFER_PROBE = datetime(2018, 10, 25, 20, 0, tzinfo=UTC)
#: Close of 2018-12-17 (test_universe.py's `T_DUAL`): `universe_as_of` admits
#: SEC_DUAL_A and SEC_DUAL_B (CIK0001000006, cap summed over both classes)
#: among 5 members; neither statement fact below is known yet by any other
#: fixture row, so inserting one directly is the only way to put a fresh
#: fact under a real universe member without picking a T that also drags in
#: unrelated exclusions.
T_DUAL = datetime(2018, 12, 17, 21, 0, tzinfo=UTC)
DUAL_CIK = "CIK0001000006"
#: Reported `gross_profit` rows the fixture knows at T_END: the profitability
#: baseline (backtest plan T85c), one per issuer and fiscal year whose issuer
#: has a securities row by then (fixture README, "Statement facts").
REPORTED_GROSS_PROFIT_AT_END = 105

DELISTED_AT_END = (
    "SEC_25NSE",
    "SEC_BOUNDARY_DELIST",
    "SEC_CLEAN_MERGER",
    "SEC_DUAL_PFD",
    "SEC_REUSE_1",
    "SEC_TRUNC_DELIST",
    "SEC_WINDOW_DELIST",
)
LIVE_AT_END = (
    "SEC_DIV_CANCELLED",
    "SEC_DIV_REVISED",
    "SEC_DUAL_A",
    "SEC_DUAL_B",
    "SEC_FACTS_RESTATED",
    "SEC_FACTS_STALE",
    "SEC_MTUM",
    "SEC_REUSE_2",
    "SEC_SPLIT_BACKFILLED",
    "SEC_SPLIT_BETWEEN",
    "SEC_SPLIT_FUTURE",
    "SEC_SPLIT_PLAIN",
    "SEC_SPLIT_REDATED",
    "SEC_SPLIT_REDATED_NOID",
    "SEC_SPY",
    "SEC_STATIC_PRE2019",
    "SEC_TICKCHANGE",
    "SEC_TRANSFER",
)


def test_implausible_form4_dates_are_warning_only(fixture_store: duckdb.DuckDBPyConnection) -> None:
    """Count only filings known at T; keep every source row in the store."""
    accepted = datetime(2020, 6, 29, 14, tzinfo=UTC)
    later = datetime(2020, 7, 1, 14, tzinfo=UTC)
    for line, stamp, transaction_day in (
        (0, accepted, date(1999, 6, 29)),
        (1, later, date(1999, 7, 1)),
        (2, accepted, date(2016, 6, 29)),  # four years late: plausible
    ):
        fixture_store.execute(
            "INSERT INTO sec_form4_transactions VALUES (" + ", ".join(["?"] * 23) + ")",
            [
                "implausible",
                "issuer",
                "owner",
                line,
                False,
                True,
                False,
                False,
                transaction_day,
                None,
                "P",
                "A",
                10,
                2,
                10,
                "D",
                "Common",
                None,
                stamp,
                stamp,
                stamp,
                "edgar",
                "filing",
            ],
        )
    report = health.health_report(fixture_store, T_END, _settings())
    assert report.implausible_form4_dates == 1
    assert report.ok
    assert fixture_store.execute("SELECT count(*) FROM sec_form4_transactions").fetchone()[0] == 3


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)


@pytest.fixture
def settings() -> Settings:
    """Overrides conftest's `settings`: health reads no store path."""
    return _settings()


def _statement_fact(
    cik: str,
    fact_name: str,
    *,
    period_end: date,
    period_days: int = 364,
    value: float = 100.0,
    accession: str = "ACC",
    basis: str = "reported",
    known: datetime,
) -> dict[str, Any]:
    """A `statement_facts` row, the common test shape (period_start `None`
    exactly when `period_days = 0`, as the schema's own `CHECK` requires)."""
    period_start = None if period_days == 0 else period_end - timedelta(days=period_days)
    return {
        "cik": cik,
        "fact_name": fact_name,
        "xbrl_tag": f"us-gaap:{fact_name}",
        "period_start": period_start,
        "period_end": period_end,
        "period_days": period_days,
        "value": value,
        "unit": "USD",
        "form": "10-K",
        "filing_accession": accession,
        "basis": basis,
        "comparative": False,
        "known_at": known,
        "ingested_at": known,
        "source": "edgar",
        "provenance": "filing",
    }


def _bar(
    sid: str, session: date, *, close: float = 10.0, known: datetime | None = None
) -> dict[str, Any]:
    known = known if known is not None else session_close(session)
    return {
        "security_id": sid,
        "session": session,
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": 1_000_000,
        "known_at": known,
        "ingested_at": known,
        "source": "fixture",
        "provenance": "bar",
    }


def _unconstrained(source: duckdb.DuckDBPyConnection) -> duckdb.DuckDBPyConnection:
    """A copy of `source` whose tables have the same columns and rows but
    none of the schema's `NOT NULL`, `CHECK` or `UNIQUE` constraints."""
    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    for table in TABLE_NAMES:
        arrow_table = source.execute(f"SELECT * FROM {table}").to_arrow_table()
        conn.register("_copy_source", arrow_table)
        try:
            conn.execute(f"CREATE TABLE {table} AS SELECT * FROM _copy_source")
        finally:
            conn.unregister("_copy_source")
    return conn


@pytest.fixture
def loose_store(fixture_store: duckdb.DuckDBPyConnection) -> Iterator[duckdb.DuckDBPyConnection]:
    conn = _unconstrained(fixture_store)
    try:
        yield conn
    finally:
        conn.close()


def _failed(report_checks: Any) -> set[str]:
    return {check.rule for check in report_checks if not check.passed}


# --- The whole report on the fixture store ---------------------------------


def test_fixture_store_passes_every_integrity_rule(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    report = health_report(fixture_store, T_END, settings)
    assert isinstance(report, HealthReport)
    assert [check.rule for check in report.integrity] == list(INTEGRITY_RULES)
    assert report.ok, report.failures
    assert report.failures == ()
    for check in report.integrity:
        assert check.violations.is_empty(), check.rule


def test_health_report_on_a_version_8_store_does_not_crash_on_the_missing_table(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """A read-only connection never migrates (`store.schema.init_schema`), so
    the owner's store sits at version 8 -- no `statement_facts` table yet --
    from the moment this PR (#660/T76) merges until the next `tradepartner
    ingest` run. `health._count_per_table`/`_bad_provenance` loop over every
    `TABLE_PROVENANCE_VALUES` table, `statement_facts` now included; before
    the fix in this PR, that raised `duckdb.CatalogException` on exactly this
    shape instead of reporting normally (code-review of PR #729)."""
    fixture_store.execute("DELETE FROM schema_version WHERE version = 9")
    fixture_store.execute("DROP TABLE statement_facts")
    report = health_report(fixture_store, T_END, settings)
    assert isinstance(report, HealthReport)
    assert [check.rule for check in report.integrity] == list(INTEGRITY_RULES)
    assert report.ok, report.failures


def test_report_carries_every_metric(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    report = health_report(fixture_store, T_END, settings)
    assert report.t == T_END
    assert report.session == date(2020, 6, 30)
    assert report.coverage == coverage(fixture_store, T_END, settings)
    assert report.gaps.rows.equals(bar_gaps(fixture_store, T_END).rows)
    assert report.static_reliance == static_reliance(fixture_store, T_END, settings)
    assert report.delisted.frame.equals(delisted_names(fixture_store, T_END, settings).frame)
    assert report.unclassifiable == unclassifiable(fixture_store, T_END)
    assert report.ingests == last_ingests(fixture_store, T_END)
    expected_gap = survivorship_gap(fixture_store, T_END, settings)
    assert report.survivorship.listed == expected_gap.listed
    assert report.survivorship.missing.equals(expected_gap.missing)
    assert report.survivorship.count_share == expected_gap.count_share
    assert report.survivorship.size_share == expected_gap.size_share
    assert report.survivorship.unclassifiable == expected_gap.unclassifiable
    assert report.survivorship.truncated_history == expected_gap.truncated_history
    assert report.survivorship.stale_shares == expected_gap.stale_shares
    assert report.survivorship.stale_listings.equals(expected_gap.stale_listings)
    assert report.settings == {"liquidity_rule_enabled": True, "fill_price": "close"}


def test_report_shows_liquidity_and_fill_price_settings(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    settings = _settings(
        universe={"liquidity_rule_enabled": False}, execution={"fill_price": "open"}
    )
    report = health_report(fixture_store, T_END, settings)
    assert report.settings == {"liquidity_rule_enabled": False, "fill_price": "open"}


def test_bare_date_and_naive_datetime_are_refused(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    with pytest.raises(TypeError):
        health_report(fixture_store, date(2020, 6, 30), settings)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        health_report(fixture_store, datetime(2020, 6, 30, 20), settings)  # noqa: DTZ001


# --- Last successful ingest per source -------------------------------------


def _run(
    conn: duckdb.DuckDBPyConnection,
    run_id: str,
    source: str,
    status: str,
    started: datetime,
    *,
    cursor: str | None = None,
    message: str | None = None,
    mode: str = "session",
) -> None:
    insert_row(
        conn,
        "ingestion_runs",
        {
            "run_id": run_id,
            "started_at": started,
            "finished_at": started + timedelta(minutes=5),
            "status": status,
            "source": source,
            "mode": mode,
            "rows_added": 0,
            "chunk_cursor": cursor,
            "message": message,
        },
    )


def test_last_ingests_with_no_runs_lists_every_source_as_never(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    ingests = last_ingests(fixture_store, T_END)
    assert [i.source for i in ingests] == ["edgar", "alpaca", "fred"]
    for status in ingests:
        assert status.last_ok_finished_at is None
        assert status.latest_status is None


def test_last_ingests_reports_last_ok_and_latest_run_per_source(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    day1 = datetime(2020, 6, 29, 22, 0, tzinfo=UTC)
    day2 = datetime(2020, 6, 30, 22, 0, tzinfo=UTC)
    _run(fixture_store, "e1", "edgar", "ok", day1, cursor="2020-06-29")
    _run(fixture_store, "e2", "edgar", "ok", day2, cursor="2020-06-30")
    _run(fixture_store, "a1", "alpaca", "ok", day1, cursor="2020-06-29")
    _run(fixture_store, "a2", "alpaca", "stale", day2, message="SPY missing")
    # A run started after T is not part of the picture at T.
    _run(fixture_store, "a3", "alpaca", "ok", day2 + timedelta(days=1))

    at = day2 + timedelta(hours=1)
    ingests = last_ingests(fixture_store, at)
    assert [i.source for i in ingests] == ["edgar", "alpaca", "fred"]
    edgar, alpaca, _ = ingests
    assert edgar.source == "edgar"
    assert edgar.last_ok_finished_at == day2 + timedelta(minutes=5)
    assert edgar.last_ok_cursor == "2020-06-30"
    assert edgar.latest_status == "ok"
    assert alpaca.source == "alpaca"
    assert alpaca.last_ok_finished_at == day1 + timedelta(minutes=5)
    assert alpaca.last_ok_cursor == "2020-06-29"
    assert alpaca.latest_status == "stale"
    assert alpaca.latest_message == "SPY missing"


def test_last_ingests_shows_the_daily_alpaca_run_not_an_actions_backfill_month(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # #1676: an actions-backfill month (mode `actions`, status `filled`) run
    # after the latest daily run must not be the latest Alpaca run.
    day1 = datetime(2020, 6, 29, 22, 0, tzinfo=UTC)
    day2 = datetime(2020, 6, 30, 22, 0, tzinfo=UTC)
    _run(fixture_store, "a1", "alpaca", "ok", day1, cursor="2020-06-29")
    insert_row(
        fixture_store,
        "ingestion_runs",
        {
            "run_id": "a2",
            "started_at": day2,
            "finished_at": day2 + timedelta(minutes=5),
            "status": "filled",
            "source": "alpaca",
            "mode": "actions",
            "rows_added": 0,
            "chunk_cursor": "actions;since=2020-06-01;through=2020-06-30",
            "message": "month",
        },
    )
    alpaca = last_ingests(fixture_store, day2 + timedelta(hours=1))[1]
    assert alpaca.latest_status == "ok"
    assert alpaca.latest_started_at == day1
    assert alpaca.last_ok_cursor == "2020-06-29"


def test_last_ingests_shows_a_failed_ingest_not_a_later_repair_run(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # #2125: a `repair` row (mode `repair`, status `repaired`) after a failed
    # nightly ingest must not become the latest Alpaca run and hide the
    # failure.
    day1 = datetime(2020, 6, 29, 22, 0, tzinfo=UTC)
    day2 = datetime(2020, 6, 30, 22, 0, tzinfo=UTC)
    _run(fixture_store, "a1", "alpaca", "ok", day1, cursor="2020-06-29")
    _run(fixture_store, "a2", "alpaca", "failed", day2, message="boom")
    _run(
        fixture_store,
        "a3",
        "alpaca",
        "repaired",
        day2 + timedelta(minutes=10),
        message="deleted 1 duplicate dividend row",
        mode="repair",
    )
    alpaca = last_ingests(fixture_store, day2 + timedelta(hours=1))[1]
    assert alpaca.latest_status == "failed"
    assert alpaca.latest_started_at == day2
    assert alpaca.latest_message == "boom"
    assert alpaca.last_ok_cursor == "2020-06-29"


def test_last_ingests_leaves_out_an_action_retract_run(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # #2125: an `action-retract` row (mode `action_retract`, status
    # `repaired`; held PR #2121) is not an ingest either.
    day1 = datetime(2020, 6, 29, 22, 0, tzinfo=UTC)
    day2 = datetime(2020, 6, 30, 22, 0, tzinfo=UTC)
    _run(fixture_store, "a1", "alpaca", "ok", day1, cursor="2020-06-29")
    _run(
        fixture_store,
        "a2",
        "alpaca",
        "repaired",
        day2,
        message="withdrew a split",
        mode="action_retract",
    )
    alpaca = last_ingests(fixture_store, day2 + timedelta(hours=1))[1]
    assert alpaca.latest_status == "ok"
    assert alpaca.latest_started_at == day1


def test_last_ingests_leaves_out_a_hole_fill_run(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # A `--fill-holes` month (mode `holes`, status `filled`, never `ok`) is a
    # maintenance run, not a fresh ingest, so it is left out like an actions
    # month (#833, #1676, #2125).
    day1 = datetime(2020, 6, 29, 22, 0, tzinfo=UTC)
    day2 = datetime(2020, 6, 30, 22, 0, tzinfo=UTC)
    _run(fixture_store, "a1", "alpaca", "ok", day1, cursor="2020-06-29")
    _run(
        fixture_store,
        "a2",
        "alpaca",
        "filled",
        day2,
        cursor="holes;since=2020-06-01;through=2020-06-30",
        mode="holes",
    )
    alpaca = last_ingests(fixture_store, day2 + timedelta(hours=1))[1]
    assert alpaca.latest_status == "ok"
    assert alpaca.latest_started_at == day1


def test_last_ingests_counts_a_backfill_chunk(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # A `--backfill` chunk (mode `backfill`) is a real ingest: its `ok` run
    # and cursor are the source's last ok.
    day1 = datetime(2020, 6, 29, 22, 0, tzinfo=UTC)
    day2 = datetime(2020, 6, 30, 22, 0, tzinfo=UTC)
    _run(fixture_store, "a1", "alpaca", "failed", day1, message="boom")
    _run(fixture_store, "a2", "alpaca", "ok", day2, cursor="2020-06-29", mode="backfill")
    alpaca = last_ingests(fixture_store, day2 + timedelta(hours=1))[1]
    assert alpaca.latest_status == "ok"
    assert alpaca.latest_started_at == day2
    assert alpaca.last_ok_cursor == "2020-06-29"


def test_last_ingests_leaves_out_an_unknown_mode(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # The mode set is an allow-list, so a mode added later (here a made-up
    # one) is left out without a code change.
    day1 = datetime(2020, 6, 29, 22, 0, tzinfo=UTC)
    day2 = datetime(2020, 6, 30, 22, 0, tzinfo=UTC)
    _run(fixture_store, "a1", "alpaca", "ok", day1, cursor="2020-06-29")
    _run(fixture_store, "a2", "alpaca", "failed", day2, mode="future_maintenance")
    alpaca = last_ingests(fixture_store, day2 + timedelta(hours=1))[1]
    assert alpaca.latest_status == "ok"
    assert alpaca.latest_started_at == day1


def test_last_ingests_ignores_a_run_not_finished_at_t(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # A run row is written when the run ends, so it is known at finished_at.
    day1 = datetime(2020, 6, 29, 22, 0, tzinfo=UTC)
    day2 = datetime(2020, 6, 30, 22, 0, tzinfo=UTC)
    _run(fixture_store, "a1", "alpaca", "ok", day1, cursor="2020-06-29")
    _run(fixture_store, "a2", "alpaca", "failed", day2, message="boom")
    ingests = last_ingests(fixture_store, day2 + timedelta(minutes=2))
    assert [i.source for i in ingests] == ["edgar", "alpaca", "fred"]
    alpaca = ingests[1]
    assert alpaca.latest_status == "ok"
    assert alpaca.last_ok_cursor == "2020-06-29"
    ingests = last_ingests(fixture_store, day2 + timedelta(minutes=5))
    assert [i.source for i in ingests] == ["edgar", "alpaca", "fred"]
    alpaca = ingests[1]
    assert alpaca.latest_status == "failed"


def test_last_ingests_keeps_an_unknown_source_after_the_known_ones(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    _run(fixture_store, "x1", "vendor_x", "ok", datetime(2020, 6, 29, 22, tzinfo=UTC))
    sources = [i.source for i in last_ingests(fixture_store, T_END)]
    assert sources == ["edgar", "alpaca", "fred", "vendor_x"]


def test_last_ingests_summarises_one_run_written_as_several_rows(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#2728: a bulk run writes one row per quarter at one time; the latest line sums
    them up in cursor order instead of showing whichever row sorts last by run id."""
    day = datetime(2020, 6, 29, 22, 0, tzinfo=UTC)
    for run_id, cursor, status in (
        ("b3", "2020q1", "ok"),
        ("b1", "2020q3", "partial"),
        ("b2", "2020q2", "ok"),
    ):
        _run(fixture_store, run_id, "sec_insider_bulk", status, day, cursor=cursor, mode="backfill")
    bulk = next(i for i in last_ingests(fixture_store, T_END) if i.source == "sec_insider_bulk")
    assert bulk.latest_status == "partial"
    assert bulk.latest_message == "3 rows (2020q1 to 2020q3): 2 ok; not ok: 2020q3 partial"
    assert bulk.last_ok_cursor == "2020q2"
    fixture_store.execute("UPDATE ingestion_runs SET status = 'ok' WHERE run_id = 'b1'")
    bulk = next(i for i in last_ingests(fixture_store, T_END) if i.source == "sec_insider_bulk")
    assert bulk.latest_status == "ok"
    assert bulk.latest_message == "3 rows (2020q1 to 2020q3): 3 ok"
    assert bulk.last_ok_cursor == "2020q3"


# --- Coverage ---------------------------------------------------------------


def test_coverage_on_fixture_store_is_complete(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    cov = coverage(fixture_store, T_END, settings)
    assert cov.session == date(2020, 6, 30)
    assert cov.live == LIVE_AT_END
    assert cov.missing == ()
    assert cov.share == 1.0
    assert cov.first_bar == date(2017, 1, 3)
    assert cov.last_bar == date(2020, 6, 30)
    assert cov.names_with_bars == 26


def test_coverage_names_a_live_name_without_a_bar_at_the_session(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    fixture_store.execute(
        "DELETE FROM prices_daily WHERE security_id = 'SEC_DUAL_B' AND session = ?",
        [date(2020, 6, 30)],
    )
    cov = coverage(fixture_store, T_END, settings)
    assert cov.missing == ("SEC_DUAL_B",)
    assert cov.share == pytest.approx(17 / 18)


def test_coverage_counts_common_and_benchmark_names_only(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    # Same population as ingest's staleness check: a live unclassifiable
    # name with no bar is not a coverage miss.
    fixture_store.execute(
        "DELETE FROM prices_daily WHERE security_id = 'SEC_UNCLASSIFIABLE' AND session = ?",
        [date(2020, 6, 30)],
    )
    cov = coverage(fixture_store, T_END, settings)
    assert "SEC_UNCLASSIFIABLE" not in cov.live
    assert cov.missing == ()


def test_coverage_leaves_an_otc_common_name_out_and_reports_it(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """#4106: the denominator is the ingest's (`ingest.staleness_population`):
    an OTC common listing is never fetched, so it is not a coverage miss; it
    is reported in its own bucket, as are NONE and off-list exchanges."""
    for sid, exchange in (
        ("SEC_DUAL_B", "OTC"),
        ("SEC_DUAL_A", "NONE"),
        ("SEC_SPLIT_PLAIN", "CBOE_BZX"),
    ):
        fixture_store.execute(
            "UPDATE listings SET exchange = ? WHERE security_id = ?", [exchange, sid]
        )
        fixture_store.execute(
            "DELETE FROM prices_daily WHERE security_id = ? AND session = ?",
            [sid, date(2020, 6, 30)],
        )
    cov = coverage(fixture_store, T_END, settings)
    assert {"SEC_DUAL_B", "SEC_DUAL_A", "SEC_SPLIT_PLAIN"}.isdisjoint(cov.live)
    assert cov.missing == ()
    assert cov.excluded == {
        "OTC": ("SEC_DUAL_B",),
        "NONE": ("SEC_DUAL_A",),
        "other exchange": ("SEC_SPLIT_PLAIN",),
    }


def test_coverage_names_missing_names_with_no_alpaca_symbol(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """#4106: a counted name whose ticker is a note (`AXP/20`) stays a miss,
    and is named apart so the reader sees why it has no bar."""
    fixture_store.execute("UPDATE listings SET ticker = 'AXP/20' WHERE security_id = 'SEC_DUAL_B'")
    fixture_store.execute(
        "DELETE FROM prices_daily WHERE security_id = 'SEC_DUAL_B' AND session = ?",
        [date(2020, 6, 30)],
    )
    cov = coverage(fixture_store, T_END, settings)
    assert cov.missing == ("SEC_DUAL_B",)
    assert cov.no_symbol == ("SEC_DUAL_B",)
    assert cov.stale == ()


def test_coverage_live_names_are_the_ingest_staleness_population(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """#4106: one definition: health's live names are exactly the names the
    daily ingest's staleness check counts (`ingest._price_names`' `listed`)."""
    fixture_store.execute("UPDATE listings SET exchange = 'OTC' WHERE security_id = 'SEC_DUAL_B'")
    cov = coverage(fixture_store, T_END, settings)
    listed = ingest._price_names(fixture_store, T_END, cov.session, settings)[1]
    assert set(cov.live) == listed


def test_coverage_names_a_stale_listing_by_the_ingest_rule(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """#4106: a missing name dark longer than `gap.stale_listing_sessions`
    while the reference symbol trades is a stale listing, as the ingest reads it."""
    fixture_store.execute(
        "DELETE FROM prices_daily WHERE security_id = 'SEC_DUAL_B' AND session > ?",
        [date(2020, 1, 31)],
    )
    cov = coverage(fixture_store, T_END, settings)
    assert cov.missing == ("SEC_DUAL_B",)
    assert cov.stale == ("SEC_DUAL_B",)


def test_coverage_has_no_stale_listings_when_the_whole_store_lapsed(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """#4106: anchored on the reference symbol (`ingest.stale_listed`): when every
    name, SPY included, stopped at once, every live name is missing and none is
    a stale listing."""
    fixture_store.execute("DELETE FROM prices_daily WHERE session > ?", [date(2020, 1, 31)])
    cov = coverage(fixture_store, T_END, settings)
    assert cov.missing == cov.live
    assert cov.stale == ()


def test_coverage_ignores_bars_known_after_t(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    t = session_close(date(2020, 6, 29))
    cov = coverage(fixture_store, t, settings)
    assert cov.session == date(2020, 6, 29)
    assert cov.last_bar == date(2020, 6, 29)
    assert cov.missing == ()


# --- Gaps -------------------------------------------------------------------


def test_fixture_store_has_no_interior_bar_gaps(fixture_store: duckdb.DuckDBPyConnection) -> None:
    gaps = bar_gaps(fixture_store, T_END)
    assert gaps.rows.is_empty()
    assert gaps.names_with_gaps == 0
    assert gaps.missing_sessions == 0


def test_bar_gaps_count_interior_holes_and_the_longest_run(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # SPLT: three consecutive sessions; SPBT: one session. The holiday
    # 2018-11-22 inside SPFT's range is not a session, so not a gap.
    for sid, sessions in {
        "SEC_SPLIT_PLAIN": [date(2019, 3, 5), date(2019, 3, 6), date(2019, 3, 7)],
        "SEC_SPLIT_BETWEEN": [date(2019, 5, 1)],
    }.items():
        for session in sessions:
            fixture_store.execute(
                "DELETE FROM prices_daily WHERE security_id = ? AND session = ?", [sid, session]
            )
    gaps = bar_gaps(fixture_store, T_END)
    assert gaps.names_with_gaps == 2
    assert gaps.missing_sessions == 4
    rows = {r["security_id"]: r for r in gaps.rows.iter_rows(named=True)}
    assert rows["SEC_SPLIT_PLAIN"]["missing_sessions"] == 3
    assert rows["SEC_SPLIT_PLAIN"]["longest_run"] == 3
    assert rows["SEC_SPLIT_PLAIN"]["first_bar"] == date(2018, 9, 4)
    assert rows["SEC_SPLIT_PLAIN"]["last_bar"] == date(2020, 6, 30)
    assert rows["SEC_SPLIT_BETWEEN"]["missing_sessions"] == 1
    assert rows["SEC_SPLIT_BETWEEN"]["longest_run"] == 1


def test_bar_gaps_ignore_bars_after_t(fixture_store: duckdb.DuckDBPyConnection) -> None:
    # A hole whose later edge is only known after T is a trailing end, not a gap.
    fixture_store.execute(
        "DELETE FROM prices_daily WHERE security_id = 'SEC_SPLIT_PLAIN' AND session = ?",
        [date(2019, 3, 5)],
    )
    assert bar_gaps(fixture_store, session_close(date(2019, 3, 5))).rows.is_empty()
    assert bar_gaps(fixture_store, session_close(date(2019, 3, 6))).names_with_gaps == 1


# --- Unclassifiable ---------------------------------------------------------


def test_unclassifiable_count(fixture_store: duckdb.DuckDBPyConnection) -> None:
    result = unclassifiable(fixture_store, T_END)
    assert result.unclassifiable == ("SEC_UNCLASSIFIABLE",)
    assert result.unclassified == ()
    assert result.count == 1


def test_security_with_no_classification_counts_as_unclassified(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    fixture_store.execute("DELETE FROM classifications WHERE security_id = 'SEC_DUAL_B'")
    result = unclassifiable(fixture_store, T_END)
    assert result.unclassified == ("SEC_DUAL_B",)
    assert result.count == 2


# --- snapshot_static reliance -----------------------------------------------


def test_static_reliance_at_the_latest_t(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    reliance = static_reliance(fixture_store, T_END, settings)
    assert reliance.ids == ("SEC_MTUM", "SEC_SPY", "SEC_STATIC_PRE2019")
    assert reliance.count == 3
    assert reliance.by_table == {"securities": 2, "listings": 3, "classifications": 2}


def test_static_listing_counts_only_from_its_known_at(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    # PRE9's snapshot_static listing is known 2020-01-15 (#35): before
    # that, nothing about it rests on a static row.
    before = session_close(date(2019, 12, 31))
    assert "SEC_STATIC_PRE2019" not in static_reliance(fixture_store, before, settings).ids


# --- Delisted names -----------------------------------------------------------


def test_delisted_names_count_and_list(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    delisted = delisted_names(fixture_store, T_END, settings)
    assert delisted.count == len(DELISTED_AT_END)
    assert tuple(delisted.frame["security_id"]) == DELISTED_AT_END
    row = delisted.frame.filter(pl.col("security_id") == "SEC_25NSE").row(0, named=True)
    assert row["ticker"] == "NSEX"
    assert row["form"] == "25-NSE"
    assert row["end_session"] == date(2018, 8, 22)
    assert row["effective_on"] == date(2018, 9, 2)
    # A transfer is not a delisting once the new listing is known.
    assert "SEC_TRANSFER" not in delisted.frame["security_id"].to_list()


def test_transfer_counts_as_delisted_before_the_new_listing_is_known(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    ids = delisted_names(fixture_store, T_TRANSFER_PROBE, settings).frame["security_id"]
    assert "SEC_TRANSFER" in ids.to_list()


# --- Listed with no bars after a Form 25 (#1460, #828 item 5) ----------------

#: SEC_25NSE (NSEX, NYSE) is delisted by a 25-NSE effective 2018-09-02 and
#: has no bar after it (fixture README). A stale cover page reopens it.
REOPENED_ON = date(2019, 3, 1)


def _reopen(conn: duckdb.DuckDBPyConnection, exchange: str = "NYSE") -> None:
    insert_row(conn, "listings", _listing_row("SEC_25NSE", "NSEX", exchange, REOPENED_ON))


def test_fixture_store_has_no_listed_row_without_bars_after_a_form25(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    found = listed_without_bars(fixture_store, T_END, settings)
    assert found.count == 0
    assert found.frame.is_empty()


def test_stale_cover_page_after_a_form25_is_counted(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    _reopen(fixture_store)
    found = listed_without_bars(fixture_store, T_END, settings)
    assert found.count == 1
    row = found.frame.row(0, named=True)
    assert row["security_id"] == "SEC_25NSE"
    assert row["ticker"] == "NSEX"
    assert row["exchange"] == "NYSE"
    assert row["valid_from"] == REOPENED_ON
    assert row["delisting_form"] == "25-NSE"
    assert row["delisting_effective_on"] == date(2018, 9, 2)
    # Report-only: the full report carries it and still passes every rule.
    report = health_report(fixture_store, T_END, settings)
    assert report.listed_without_bars.count == 1
    assert report.ok, report.failures


def test_reopened_row_is_not_counted_before_it_is_known(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    _reopen(fixture_store)
    before = session_close(REOPENED_ON) - timedelta(seconds=1)
    assert listed_without_bars(fixture_store, before, settings).count == 0
    assert listed_without_bars(fixture_store, session_close(REOPENED_ON), settings).count == 1


def test_reopened_row_with_a_bar_since_is_not_counted(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    _reopen(fixture_store)
    bar_day = date(2019, 3, 4)
    # A late bar: known 12 hours after its session's close.
    known = session_close(bar_day) + timedelta(hours=12)
    insert_row(fixture_store, "prices_daily", _bar("SEC_25NSE", bar_day, known=known))
    assert listed_without_bars(fixture_store, T_END, settings).count == 0
    # The bar counts only from its own known_at, not from its session.
    early = session_close(bar_day) + timedelta(hours=1)
    assert last_completed_session(early) == bar_day
    assert listed_without_bars(fixture_store, early, settings).count == 1
    assert listed_without_bars(fixture_store, known, settings).count == 0


@pytest.mark.parametrize("exchange", ["NONE", "OTC"])
def test_off_exchange_row_after_a_form25_is_not_counted(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings, exchange: str
) -> None:
    # The normal suspension / OTC quote sequence: the feed has no OTC bars.
    _reopen(fixture_store, exchange)
    assert listed_without_bars(fixture_store, T_END, settings).count == 0


def test_listed_row_with_no_earlier_form25_is_not_counted(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    # A new listing with no bars and no prior delisting is coverage's
    # business, not this count's.
    insert_row(
        fixture_store, "listings", _listing_row("SEC_NEW_NOBARS", "NEWX", "NYSE", REOPENED_ON)
    )
    assert listed_without_bars(fixture_store, T_END, settings).count == 0


# --- Integrity rules, one injected violation each ----------------------------


def test_null_known_at_fails_its_rule(loose_store: duckdb.DuckDBPyConnection) -> None:
    loose_store.execute("UPDATE facts SET known_at = NULL WHERE security_id = 'SEC_FACTS_RESTATED'")
    checks = integrity_checks(loose_store, T_END, _settings())
    assert _failed(checks) == {KNOWN_AT_NOT_NULL}
    check = next(c for c in checks if c.rule == KNOWN_AT_NOT_NULL)
    assert check.violations.to_dicts() == [{"table": "facts", "rows": 2}]


def test_known_at_after_ingested_at_fails_its_rule(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    loose = _unconstrained(fixture_store)
    loose.execute(
        "UPDATE corporate_actions SET ingested_at = known_at - INTERVAL 1 DAY "
        "WHERE security_id = 'SEC_SPLIT_PLAIN' AND action_type = 'split'"
    )
    checks = integrity_checks(loose, T_END, _settings())
    assert _failed(checks) == {KNOWN_AT_NOT_AFTER_INGESTED_AT}
    check = next(c for c in checks if c.rule == KNOWN_AT_NOT_AFTER_INGESTED_AT)
    assert check.violations.to_dicts() == [{"table": "corporate_actions", "rows": 1}]


def test_null_source_fails_its_rule(loose_store: duckdb.DuckDBPyConnection) -> None:
    loose_store.execute("UPDATE listings SET source = NULL WHERE security_id = 'SEC_DUAL_A'")
    checks = integrity_checks(loose_store, T_END, _settings())
    assert _failed(checks) == {SOURCE_NOT_NULL}


def test_provenance_outside_the_tables_set_fails_its_rule(
    loose_store: duckdb.DuckDBPyConnection,
) -> None:
    loose_store.execute(
        "UPDATE prices_daily SET provenance = 'filing' "
        "WHERE security_id = 'SEC_DUAL_A' AND session = '2019-01-02'"
    )
    checks = integrity_checks(loose_store, T_END, _settings())
    assert _failed(checks) == {PROVENANCE_ALLOWED}
    check = next(c for c in checks if c.rule == PROVENANCE_ALLOWED)
    assert check.violations.to_dicts() == [
        {"table": "prices_daily", "provenance": "filing", "rows": 1}
    ]


@pytest.mark.parametrize("day", [date(2018, 11, 22), date(2019, 3, 9)], ids=["holiday", "weekend"])
def test_bar_on_a_non_session_fails_its_rule(
    fixture_store: duckdb.DuckDBPyConnection, day: date
) -> None:
    known = datetime(day.year, day.month, day.day, 21, 0, tzinfo=UTC)
    insert_row(fixture_store, "prices_daily", _bar("SEC_DUAL_A", day, known=known))
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == {BARS_ON_SESSIONS}
    check = next(c for c in checks if c.rule == BARS_ON_SESSIONS)
    assert check.violations.to_dicts() == [{"session": day, "rows": 1}]


def test_duplicate_bar_fails_its_rule(loose_store: duckdb.DuckDBPyConnection) -> None:
    loose_store.execute(
        "INSERT INTO prices_daily SELECT * FROM prices_daily "
        "WHERE security_id = 'SEC_DUAL_A' AND session = '2019-01-02'"
    )
    checks = integrity_checks(loose_store, T_END, _settings())
    assert _failed(checks) == {NO_DUPLICATE_BARS}
    check = next(c for c in checks if c.rule == NO_DUPLICATE_BARS)
    [row] = check.violations.to_dicts()
    assert (row["security_id"], row["session"], row["rows"]) == ("SEC_DUAL_A", date(2019, 1, 2), 2)


# --- session holes (#1575, #1550 part c) ------------------------------------

#: A mid-window XNYS session with the fixture's full bar count (19 names are
#: live then), the one the 2026-10-08 outage stood for: no bars at all.
HOLE_SESSION = date(2020, 2, 14)
BEFORE_HOLE_SESSION = date(2020, 2, 13)
BARS_PER_SESSION = 19


def _rows_on(conn: duckdb.DuckDBPyConnection, session: date) -> int:
    """How many `prices_daily` rows the fixture store holds for `session`."""
    return int(
        conn.execute("SELECT count(*) FROM prices_daily WHERE session = ?", [session]).fetchone()[0]
    )


def _holes(report: HealthReport) -> Any:
    """The `session_holes` check of a report; `StopIteration` when the rule is
    not reported at all, so a test that asks for it cannot pass silently on a
    build without it."""
    return next(c for c in report.integrity if c.rule == SESSION_HOLES)


def test_a_mid_window_session_with_no_bars_fails_session_holes(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """#1575's failing test: the 2026-10-08 outage (one session, no bars at
    all) empties the universe through rule 6, so `health` names the session
    and its row count and `--check` fails on it."""
    fixture_store.execute("DELETE FROM prices_daily WHERE session = ?", [HOLE_SESSION])
    report = health_report(fixture_store, T_END, settings)
    assert report.failures == (SESSION_HOLES,)
    check = next(c for c in report.integrity if c.rule == SESSION_HOLES)
    assert check.violations.to_dicts() == [
        {
            "session": HOLE_SESSION,
            "rows": 0,
            "previous_session": BEFORE_HOLE_SESSION,
            "previous_rows": BARS_PER_SESSION,
        }
    ]


def test_session_holes_passes_on_a_full_store(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """Every session of the window holds its bars, and the bar count moves
    with listings and delistings, so the rule passes on the untouched fixture
    store at the default share and at a share well above the moves it makes."""
    for share in (0.0, 0.75):
        tightened = _settings(health={"min_session_rows_share": share})
        report = health_report(fixture_store, T_END, tightened)
        assert report.failures == (), share
        assert report.ok
        assert _holes(report).passed, share
    assert BARS_PER_SESSION > 0


def test_a_half_filled_session_below_the_share_fails_session_holes(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """A session that holds fewer rows than the configured share of the
    previous session's is a hole at that share and not at the default, which
    reports an empty session only."""
    kept = BARS_PER_SESSION // 2
    fixture_store.execute(
        "DELETE FROM prices_daily WHERE session = ? AND security_id NOT IN "
        "(SELECT security_id FROM prices_daily WHERE session = ? ORDER BY security_id LIMIT ?)",
        [HOLE_SESSION, HOLE_SESSION, kept],
    )
    assert _rows_on(fixture_store, HOLE_SESSION) == kept
    report = health_report(fixture_store, T_END, settings)
    assert SESSION_HOLES not in report.failures
    tightened = _settings(health={"min_session_rows_share": 0.75})
    report = health_report(fixture_store, T_END, tightened)
    assert report.failures == (SESSION_HOLES,)
    assert next(c for c in report.integrity if c.rule == SESSION_HOLES).violations.to_dicts() == [
        {
            "session": HOLE_SESSION,
            "rows": kept,
            "previous_session": BEFORE_HOLE_SESSION,
            "previous_rows": BARS_PER_SESSION,
        }
    ]


def test_a_session_after_the_latest_stored_one_is_staleness_not_a_hole(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """A store whose ingest stopped two sessions early is stale, which
    coverage and the ingest checks report; the sessions after the latest
    stored one are not session holes."""
    fixture_store.execute("DELETE FROM prices_daily WHERE session > ?", [date(2020, 6, 26)])
    report = health_report(fixture_store, T_END, settings)
    assert SESSION_HOLES not in report.failures
    assert _holes(report).passed
    assert report.coverage.missing, "coverage, not the hole rule, reports the tail"


def test_an_empty_first_session_of_the_window_is_a_hole_when_older_bars_exist(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """The window's own first session and the one before it both empty, with
    older bars in the store: the first session is a hole (universe rule 6
    over the same window fails every name), not "before the store's first
    bar"."""
    window = sessions_in_month_window(
        last_completed_session(T_END), settings.universe.min_history_months
    )
    first, before = window[0], previous_session(window[0])
    assert _rows_on(fixture_store, first) > 0 and _rows_on(fixture_store, before) > 0
    fixture_store.execute("DELETE FROM prices_daily WHERE session IN (?, ?)", [first, before])
    report = health_report(fixture_store, T_END, settings)
    assert report.failures == (SESSION_HOLES,)
    assert _holes(report).violations.to_dicts() == [
        {"session": first, "rows": 0, "previous_session": before, "previous_rows": 0}
    ]


def test_bars_known_after_t_do_not_fill_a_hole_at_t(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """No look-ahead: a session whose bars a later backfill stored after `t`
    was a hole at `t`, so `health` at `t` reports it."""
    later = T_END + timedelta(days=30)
    fixture_store.execute(
        "UPDATE prices_daily SET known_at = ?, ingested_at = ? WHERE session = ?",
        [later, later, HOLE_SESSION],
    )
    assert _rows_on(fixture_store, HOLE_SESSION) == BARS_PER_SESSION
    report = health_report(fixture_store, T_END, settings)
    assert report.failures == (SESSION_HOLES,)
    assert _holes(report).violations.to_dicts() == [
        {
            "session": HOLE_SESSION,
            "rows": 0,
            "previous_session": BEFORE_HOLE_SESSION,
            "previous_rows": BARS_PER_SESSION,
        }
    ]
    assert health_report(fixture_store, later, settings).failures == ()


def test_the_hole_window_comes_from_universe_min_history_months(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """The window is `universe.min_history_months` from config: a hole far
    outside a one-month window is not reported, and one inside it is."""
    fixture_store.execute("DELETE FROM prices_daily WHERE session = ?", [date(2019, 8, 1)])
    assert _rows_on(fixture_store, date(2019, 8, 1)) == 0
    narrow = _settings(universe={"min_history_months": 1})
    assert SESSION_HOLES not in health_report(fixture_store, T_END, narrow).failures
    assert health_report(fixture_store, T_END, settings).failures == (SESSION_HOLES,)


def test_session_holes_passes_on_a_store_with_no_bars_at_all(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """A store with no bar has no session to compare: nothing is a hole
    (every other rule and coverage report the empty store)."""
    fixture_store.execute("DELETE FROM prices_daily")
    report = health_report(fixture_store, T_END, settings)
    assert _holes(report).passed


def test_overlapping_listing_fails_its_rule(fixture_store: duckdb.DuckDBPyConnection) -> None:
    # A second SEC_DUAL_A listing from the same session on another exchange
    # under another ticker: two lines, not one line tagged twice (#822).
    known = datetime(2017, 1, 3, 21, 0, tzinfo=UTC)
    insert_row(
        fixture_store,
        "listings",
        {
            "security_id": "SEC_DUAL_A",
            "ticker": "DUALX",
            "exchange": "NASDAQ",
            "class_title": "Class A Common Stock",
            "valid_from": date(2017, 1, 3),
            "known_at": known,
            "ingested_at": known,
            "source": "fixture",
            "provenance": "filing",
        },
    )
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == {NON_OVERLAPPING_LISTINGS}
    check = next(c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS)
    assert check.violations["security_id"].to_list() == ["SEC_DUAL_A"]


def test_same_day_typo_pair_beside_the_held_ticker_is_not_an_overlap(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # #846: a cover-page typo beside the ticker the security already held
    # (#819, #830) is filer noise, not a genuine overlap. SEC_DUAL_A
    # already holds DUALA (fixture listing from 2017-01-03); a later
    # cover page naming DUALX beside it, the same day, is the typo and
    # DUALA is kept -- `health` must apply the resolver's own rule
    # (`is_same_day_typo`, shared, never copied) so the two can't drift.
    known = datetime(2019, 6, 3, 21, 0, tzinfo=UTC)
    for ticker in ("DUALA", "DUALX"):
        insert_row(
            fixture_store,
            "listings",
            {
                "security_id": "SEC_DUAL_A",
                "ticker": ticker,
                "exchange": "NYSE",
                "class_title": "Class A Common Stock",
                "valid_from": date(2019, 6, 3),
                "known_at": known,
                "ingested_at": known,
                "source": "fixture",
                "provenance": "filing",
            },
        )
    checks = integrity_checks(fixture_store, T_END, _settings())
    check = next(c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS)
    assert check.passed, check.violations


def test_same_day_pair_with_no_held_ticker_match_still_fails_its_rule(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # Control for the tolerance above: a same-start pair where neither
    # ticker is the one the security held before, and the two are not one
    # Alpaca symbol under different spellings, is still a genuine overlap
    # (spec req 11, amendment #822: "Same-start rows of different tickers
    # still fail").
    known = datetime(2019, 6, 3, 21, 0, tzinfo=UTC)
    for ticker in ("DUALY", "DUALZ"):
        insert_row(
            fixture_store,
            "listings",
            {
                "security_id": "SEC_DUAL_A",
                "ticker": ticker,
                "exchange": "NYSE",
                "class_title": "Class A Common Stock",
                "valid_from": date(2019, 6, 3),
                "known_at": known,
                "ingested_at": known,
                "source": "fixture",
                "provenance": "filing",
            },
        )
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == {NON_OVERLAPPING_LISTINGS}


def test_a_held_ticker_from_a_non_equity_row_does_not_excuse_an_equity_pair(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # Regression (code-review on #846): the resolver's own rule reads the
    # held ticker off the row just before only when that row is itself an
    # equity row (`ListingResolver._drop_same_day_typos`); a warrant row
    # naming XYZ does not excuse a later XYZ/XYZQ equity pair the way an
    # equity row would -- health must not disagree with the resolver here.
    for ticker, class_title, valid_from in (
        ("XYZ", "Warrants to purchase Common Stock", date(2018, 1, 2)),
        ("XYZ", "Common Stock", date(2019, 6, 3)),
        ("XYZQ", "Common Stock", date(2019, 6, 3)),
    ):
        known = session_close(valid_from)
        insert_row(
            fixture_store,
            "listings",
            {
                "security_id": "SEC_MIXED_KIND",
                "ticker": ticker,
                "exchange": "NASDAQ",
                "class_title": class_title,
                "valid_from": valid_from,
                "known_at": known,
                "ingested_at": known,
                "source": "fixture",
                "provenance": "filing",
            },
        )
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == {NON_OVERLAPPING_LISTINGS}
    check = next(c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS)
    assert "SEC_MIXED_KIND" in check.violations["security_id"].to_list()


def test_a_held_non_equity_ticker_does_not_excuse_a_mixed_kind_pair(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # Regression (quant-auditor pass 2 on #846): the gate must trigger
    # when EITHER row of a same-start pair is equity, not only the one
    # that happens to sort first alphabetically. WARR (warrant) continues
    # its own non-equity ticker from before; ZNEW is a brand-new equity
    # ticker the same day. WARR sorts before ZNEW, so gating on "current"
    # alone (the pre-fix code) let WARR's non-equity history wrongly
    # excuse ZNEW, an equity row the resolver's EQUITY-only path would
    # never treat as a typo of a warrant's ticker.
    known_before = session_close(date(2018, 1, 2))
    insert_row(
        fixture_store,
        "listings",
        {
            "security_id": "SEC_MIXED_PAIR",
            "ticker": "WARR",
            "exchange": "NASDAQ",
            "class_title": "Warrants to purchase Common Stock",
            "valid_from": date(2018, 1, 2),
            "known_at": known_before,
            "ingested_at": known_before,
            "source": "fixture",
            "provenance": "filing",
        },
    )
    known_pair = session_close(date(2019, 6, 3))
    for ticker, class_title in (
        ("WARR", "Warrants to purchase Common Stock"),
        ("ZNEW", "Common Stock"),
    ):
        insert_row(
            fixture_store,
            "listings",
            {
                "security_id": "SEC_MIXED_PAIR",
                "ticker": ticker,
                "exchange": "NASDAQ",
                "class_title": class_title,
                "valid_from": date(2019, 6, 3),
                "known_at": known_pair,
                "ingested_at": known_pair,
                "source": "fixture",
                "provenance": "filing",
            },
        )
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == {NON_OVERLAPPING_LISTINGS}
    check = next(c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS)
    assert "SEC_MIXED_PAIR" in check.violations["security_id"].to_list()


def test_held_ticker_matches_through_a_class_suffix_spelling(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # Regression (code-review on #846): `ListingResolver` folds every
    # ticker through `alpaca_symbol` (BF-A -> BF.A) before comparing the
    # held ticker against a same-day pair; health must fold the same way,
    # not compare raw spellings, or a held `BF-A` would not excuse a
    # `BF.A`/`BF.B` pair the resolver already treats as the held ticker.
    known_before = session_close(date(2018, 1, 2))
    insert_row(
        fixture_store,
        "listings",
        {
            "security_id": "SEC_SUFFIX_FOLD",
            "ticker": "BF-A",
            "exchange": "NYSE",
            "class_title": "Class A Common Stock",
            "valid_from": date(2018, 1, 2),
            "known_at": known_before,
            "ingested_at": known_before,
            "source": "fixture",
            "provenance": "filing",
        },
    )
    known_pair = session_close(date(2019, 6, 3))
    for ticker in ("BF.A", "BF.B"):
        insert_row(
            fixture_store,
            "listings",
            {
                "security_id": "SEC_SUFFIX_FOLD",
                "ticker": ticker,
                "exchange": "NYSE",
                "class_title": "Class A Common Stock",
                "valid_from": date(2019, 6, 3),
                "known_at": known_pair,
                "ingested_at": known_pair,
                "source": "fixture",
                "provenance": "filing",
            },
        )
    checks = integrity_checks(fixture_store, T_END, _settings())
    check = next(c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS)
    assert "SEC_SUFFIX_FOLD" not in check.violations["security_id"].to_list()


def test_same_day_pair_is_one_alpaca_symbol_is_not_an_overlap(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # #846: MOTV U / MOTV.U is one Alpaca symbol under two filer spellings
    # for a unit's one-letter suffix; `alpaca_symbol` already folds `-`
    # and `/` the same way for a class suffix (CRD-A / CRD.A), so a space
    # is folded too (`same_alpaca_symbol`), without a resolver change.
    known = datetime(2021, 12, 15, 21, 0, tzinfo=UTC)
    for ticker in ("MOTV U", "MOTV.U"):
        insert_row(
            fixture_store,
            "listings",
            {
                "security_id": "SEC_NEW_UNITS",
                "ticker": ticker,
                "exchange": "NASDAQ",
                "class_title": "Units, each consisting of one share and one warrant",
                "valid_from": date(2021, 12, 15),
                "known_at": known,
                "ingested_at": known,
                "source": "fixture",
                "provenance": "filing",
            },
        )
    checks = integrity_checks(fixture_store, T_END, _settings())
    check = next(c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS)
    assert check.passed, check.violations


def test_finra_temporary_d_symbol_beside_its_base_is_not_an_overlap(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # #1720: JFIL/JFILD, one OTC security quoted from the same day under its
    # base symbol and its FINRA fifth-letter "D" temporary symbol (the mark
    # of a new quote after a reverse split: JFIL + D): one line, not two
    # listings. Neither `_same_line` (tickers differ) nor the held-ticker
    # typo rule nor `same_alpaca_symbol` excuses the pair today.
    for ticker in ("JFIL", "JFILD"):
        insert_row(
            fixture_store,
            "listings",
            _listing_row("SEC_FINRA_D", ticker, "OTC", date(2011, 4, 12)),
        )
    checks = integrity_checks(fixture_store, T_END, _settings())
    check = next(c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS)
    assert check.passed, check.violations


def test_same_day_pair_with_a_dot_space_spelling_is_one_line(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # #3243: `DSAQ. WS` / `DSAQ.WS` (one warrant line, a stray space after the
    # dot on one cover page) is one Alpaca symbol under two filer spellings.
    for ticker in ("DSAQ. WS", "DSAQ.WS"):
        insert_row(
            fixture_store,
            "listings",
            _listing_row(
                "SEC_DOT_SPACE",
                ticker,
                "NYSE",
                date(2019, 11, 15),
                "Redeemable warrants, each warrant exercisable for one share",
            ),
        )
    checks = integrity_checks(fixture_store, T_END, _settings())
    check = next(c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS)
    assert check.passed, check.violations


def test_same_day_warrant_suffix_pair_is_one_line_for_a_late_form25_too(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # #3243: TMPM held NASDAQ, then TMPM and TMPMW both start one day (the
    # warrant symbol on the common line's cover page). The pair is one line,
    # so the later Form 25 on TMPM is not tested against TMPMW as "the next
    # exchange line", which started before the filing.
    insert_row(
        fixture_store,
        "listings",
        _listing_row("SEC_WARRANT_SUFFIX", "TMPM", "NASDAQ", date(2018, 11, 30)),
    )
    for ticker in ("TMPM", "TMPMW"):
        insert_row(
            fixture_store,
            "listings",
            _listing_row("SEC_WARRANT_SUFFIX", ticker, "NASDAQ", date(2019, 3, 18)),
        )
    insert_row(
        fixture_store,
        "delistings",
        _form25_row("SEC_WARRANT_SUFFIX", "NASDAQ", date(2019, 10, 18), date(2019, 10, 28)),
    )
    checks = integrity_checks(fixture_store, T_END, _settings())
    check = next(c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS)
    assert "SEC_WARRANT_SUFFIX" not in check.violations["security_id"].to_list()


def test_same_day_warrant_suffix_pair_with_no_held_ticker_is_one_line(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    insert_row(
        fixture_store,
        "listings",
        _listing_row("SEC_WARRANT_FIRST", "TMPM", "NASDAQ", date(2019, 3, 18)),
    )
    insert_row(
        fixture_store,
        "listings",
        _listing_row(
            "SEC_WARRANT_FIRST",
            "TMPMW",
            "NASDAQ",
            date(2019, 3, 18),
            "Redeemable warrants, each exercisable for one share",
        ),
    )
    checks = integrity_checks(fixture_store, T_END, _settings())
    check = next(c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS)
    assert check.passed, check.violations


def test_same_day_equity_pair_with_a_suffix_and_no_held_ticker_still_fails(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # Control: both rows equity and no ticker held before: the resolver
    # assigns the security nothing, so health keeps failing it.
    for ticker in ("TMPM", "TMPMW"):
        insert_row(
            fixture_store,
            "listings",
            _listing_row("SEC_EQUITY_SUFFIX", ticker, "NASDAQ", date(2019, 3, 18)),
        )
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == {NON_OVERLAPPING_LISTINGS}


def test_same_day_pair_with_another_suffix_or_exchange_still_fails(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # Control: only the warrant, unit and right letters excuse a pair, and
    # only on one exchange.
    for ticker in ("EXCH", "EXCHX"):
        insert_row(
            fixture_store,
            "listings",
            _listing_row("SEC_SUFFIX_X", ticker, "NASDAQ", date(2019, 6, 3)),
        )
    for ticker, exchange in (("OTHR", "NASDAQ"), ("OTHRW", "NYSE")):
        insert_row(
            fixture_store,
            "listings",
            _listing_row("SEC_SUFFIX_EXCHANGES", ticker, exchange, date(2019, 6, 3)),
        )
    checks = integrity_checks(fixture_store, T_END, _settings())
    check = next(c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS)
    assert set(check.violations["security_id"].to_list()) == {
        "SEC_SUFFIX_X",
        "SEC_SUFFIX_EXCHANGES",
    }


def test_finra_d_suffix_on_an_exchange_is_still_a_second_listing(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # Control: the tolerance is the OTC quote's own temporary symbol, not any
    # "+D" ticker. Two exchange lines starting the same day still fail.
    for ticker in ("EXCH", "EXCHD"):
        insert_row(
            fixture_store,
            "listings",
            _listing_row("SEC_FINRA_D_EXCH", ticker, "NASDAQ", date(2019, 6, 3)),
        )
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == {NON_OVERLAPPING_LISTINGS}


def test_an_otc_same_day_pair_not_ending_in_d_still_fails(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # Control: an OTC same-day pair whose tickers are not one-plus-"D" is
    # still a genuine overlap.
    for ticker in ("JFIL", "JFILX"):
        insert_row(
            fixture_store,
            "listings",
            _listing_row("SEC_FINRA_D_NO", ticker, "OTC", date(2011, 4, 12)),
        )
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == {NON_OVERLAPPING_LISTINGS}


def test_an_otc_pair_on_a_base_longer_than_four_letters_is_not_temporary(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # Control: the FINRA temporary symbol is the base's *fifth* character, so
    # a longer base with a trailing `D` (`ABCDE`/`ABCDED`) is two lines.
    for ticker in ("ABCDE", "ABCDED"):
        insert_row(
            fixture_store,
            "listings",
            _listing_row("SEC_FINRA_D_LONG", ticker, "OTC", date(2011, 4, 12)),
        )
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == {NON_OVERLAPPING_LISTINGS}


def _stopped_after(conn: duckdb.DuckDBPyConnection, security_id: str, day: date) -> None:
    """The security's bars end on `day`: a Form 25 effective then is a real stop.
    With bars after its effective day a Form 25 is a transfer (#3242) and the
    late-Form-25 test is not run."""
    conn.execute(
        "DELETE FROM prices_daily WHERE security_id = ? AND session > ?", [security_id, day]
    )


def test_listing_live_after_the_next_one_started_fails_its_rule(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # BKFL lists on NASDAQ from 2018-06-01 while its NYSE line runs on
    # until a Form 25 filed 2019-01-10: seven months of two live listings,
    # far outside `master.transfer_window_sessions`. The derived end of
    # the NYSE line stops before the NASDAQ start, so only the filing
    # session shows the overlap.
    listed = datetime(2018, 6, 1, 21, 0, tzinfo=UTC)
    insert_row(
        fixture_store,
        "listings",
        {
            "security_id": "SEC_SPLIT_BACKFILLED",
            "ticker": "BKFN",
            "exchange": "NASDAQ",
            "class_title": "Common Stock",
            "valid_from": date(2018, 6, 1),
            "known_at": listed,
            "ingested_at": listed,
            "source": "fixture",
            "provenance": "filing",
        },
    )
    filed = datetime(2019, 1, 10, 21, 0, tzinfo=UTC)
    insert_row(
        fixture_store,
        "delistings",
        {
            "security_id": "SEC_SPLIT_BACKFILLED",
            "form": "25",
            "class_title": "Common Stock",
            "exchange": "NYSE",
            "filed_at": filed,
            "effective_on": date(2019, 1, 20),
            "known_at": filed,
            "ingested_at": filed,
            "source": "fixture",
            "provenance": "filing",
        },
    )
    _stopped_after(fixture_store, "SEC_SPLIT_BACKFILLED", date(2019, 1, 20))
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == {NON_OVERLAPPING_LISTINGS}
    check = next(c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS)
    [row] = check.violations.to_dicts()
    assert row["security_id"] == "SEC_SPLIT_BACKFILLED"
    assert (row["exchange"], row["next_exchange"]) == ("NYSE", "NASDAQ")
    assert row["filing_session"] == date(2019, 1, 10)
    assert row["next_valid_from"] == date(2018, 6, 1)


def test_ticker_change_and_transfer_are_not_overlaps(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    checks = integrity_checks(fixture_store, T_END, _settings())
    check = next(c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS)
    assert check.passed


def _listing_row(
    sid: str, ticker: str, exchange: str, valid_from: date, class_title: str = "Common Stock"
) -> dict[str, Any]:
    known = session_close(valid_from)
    return {
        "security_id": sid,
        "ticker": ticker,
        "exchange": exchange,
        "class_title": class_title,
        "valid_from": valid_from,
        "known_at": known,
        "ingested_at": known,
        "source": "fixture",
        "provenance": "filing",
    }


def _form25_row(sid: str, exchange: str, filed_on: date, effective_on: date) -> dict[str, Any]:
    filed = session_close(filed_on)
    return {
        "security_id": sid,
        "form": "25",
        "class_title": "Common Stock",
        "exchange": exchange,
        "filed_at": filed,
        "effective_on": effective_on,
        "known_at": filed,
        "ingested_at": filed,
        "source": "fixture",
        "provenance": "filing",
    }


@pytest.mark.parametrize("successor_exchange", ["NONE", "OTC"])
def test_late_form25_after_a_move_off_exchange_is_not_an_overlap(
    fixture_store: duckdb.DuckDBPyConnection, successor_exchange: str
) -> None:
    # SCON/BPTH (#822): suspended, quoted OTC (a NONE or OTC row) from
    # 2018-06-01, Form 25 filed months later. No second exchange line.
    insert_row(
        fixture_store,
        "listings",
        _listing_row("SEC_SPLIT_BACKFILLED", "BKFL", successor_exchange, date(2018, 6, 1)),
    )
    insert_row(
        fixture_store,
        "delistings",
        _form25_row("SEC_SPLIT_BACKFILLED", "NYSE", date(2019, 1, 10), date(2019, 1, 20)),
    )
    checks = integrity_checks(fixture_store, T_END, _settings())
    check = next(c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS)
    assert check.passed, check.violations


def test_late_form25_is_checked_against_the_next_exchange_line_past_an_otc_row(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # An OTC row between the NYSE line and a NASDAQ line does not hide the
    # NYSE line still being live seven months into the NASDAQ one.
    insert_row(
        fixture_store,
        "listings",
        _listing_row("SEC_SPLIT_BACKFILLED", "BKFL", "OTC", date(2018, 3, 1)),
    )
    insert_row(
        fixture_store,
        "listings",
        _listing_row("SEC_SPLIT_BACKFILLED", "BKFN", "NASDAQ", date(2018, 6, 1)),
    )
    insert_row(
        fixture_store,
        "delistings",
        _form25_row("SEC_SPLIT_BACKFILLED", "NYSE", date(2019, 1, 10), date(2019, 1, 20)),
    )
    _stopped_after(fixture_store, "SEC_SPLIT_BACKFILLED", date(2019, 1, 20))
    checks = integrity_checks(fixture_store, T_END, _settings())
    check = next(c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS)
    [row] = check.violations.to_dicts()
    assert (row["exchange"], row["next_exchange"]) == ("NYSE", "NASDAQ")
    assert row["next_valid_from"] == date(2018, 6, 1)


@pytest.mark.parametrize("late_form25", [False, True])
@pytest.mark.parametrize("class_title", ["Class A Common Stock", "CLASS A COMMON STOCK, $0.01 PAR"])
def test_same_day_rows_differing_only_in_exchange_tag_or_title_wording_are_tolerated(
    fixture_store: duckdb.DuckDBPyConnection, late_form25: bool, class_title: str
) -> None:
    # INTT/PLAG/PRPB.U/CEI (#822): the same ticker filed on the same day
    # under two exchange tags (and in CEI's case two wordings of the class
    # title) is one line tagged twice, also when a Form 25 later ends one of
    # the two rows.
    insert_row(
        fixture_store,
        "listings",
        _listing_row("SEC_DUAL_A", "DUALA", "NASDAQ", date(2017, 1, 3), class_title),
    )
    if late_form25:
        insert_row(
            fixture_store,
            "delistings",
            _form25_row("SEC_DUAL_A", "NYSE", date(2020, 6, 30), date(2020, 7, 10)),
        )
    checks = integrity_checks(fixture_store, T_END, _settings())
    check = next(c for c in checks if c.rule == NON_OVERLAPPING_LISTINGS)
    assert check.passed, check.violations


def test_bar_after_a_delisting_takes_effect_fails_its_rule(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # TRHX: Form 25 filed 2018-06-14, effective 2018-06-24.
    insert_row(fixture_store, "prices_daily", _bar("SEC_TRUNC_DELIST", date(2018, 7, 2)))
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == {NO_BARS_AFTER_DELISTING}
    check = next(c for c in checks if c.rule == NO_BARS_AFTER_DELISTING)
    [row] = check.violations.to_dicts()
    assert row["security_id"] == "SEC_TRUNC_DELIST"
    assert row["session"] == date(2018, 7, 2)
    assert row["effective_on"] == date(2018, 6, 24)


def test_bar_between_filing_and_effective_date_is_allowed(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    insert_row(fixture_store, "prices_daily", _bar("SEC_TRUNC_DELIST", date(2018, 6, 20)))
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == set()


def test_bar_on_a_later_listing_of_the_same_security_is_allowed(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # TRHX relists on NASDAQ in 2019; its bars there are not after its
    # 2018 delisting's end.
    known = datetime(2019, 3, 1, 21, 0, tzinfo=UTC)
    insert_row(
        fixture_store,
        "listings",
        {
            "security_id": "SEC_TRUNC_DELIST",
            "ticker": "TRHX",
            "exchange": "NASDAQ",
            "class_title": "Common Stock",
            "valid_from": date(2019, 3, 1),
            "known_at": known,
            "ingested_at": known,
            "source": "fixture",
            "provenance": "filing",
        },
    )
    insert_row(fixture_store, "prices_daily", _bar("SEC_TRUNC_DELIST", date(2019, 3, 4)))
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == set()


def test_bar_before_a_later_same_ticker_listing_is_allowed(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # #829: TRHX's next listing (2019-03-01) is the same ticker (resolver
    # rule 7, #819): the span runs on through the 2018-06-24 delisting, so
    # a bar between the effective date and that later row is the security's
    # own, not a resumption to flag.
    known = datetime(2019, 3, 1, 21, 0, tzinfo=UTC)
    insert_row(
        fixture_store,
        "listings",
        {
            "security_id": "SEC_TRUNC_DELIST",
            "ticker": "TRHX",
            "exchange": "NASDAQ",
            "class_title": "Common Stock",
            "valid_from": date(2019, 3, 1),
            "known_at": known,
            "ingested_at": known,
            "source": "fixture",
            "provenance": "filing",
        },
    )
    insert_row(fixture_store, "prices_daily", _bar("SEC_TRUNC_DELIST", date(2018, 7, 2)))
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == set()


def test_bar_before_a_later_different_ticker_listing_still_fails(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # Same shape as above, but the later row is a different ticker: a
    # genuine reused-ticker or unrelated-security resumption, still flagged.
    known = datetime(2019, 3, 1, 21, 0, tzinfo=UTC)
    insert_row(
        fixture_store,
        "listings",
        {
            "security_id": "SEC_TRUNC_DELIST",
            "ticker": "TRHY",
            "exchange": "NASDAQ",
            "class_title": "Common Stock",
            "valid_from": date(2019, 3, 1),
            "known_at": known,
            "ingested_at": known,
            "source": "fixture",
            "provenance": "filing",
        },
    )
    insert_row(fixture_store, "prices_daily", _bar("SEC_TRUNC_DELIST", date(2018, 7, 2)))
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == {NO_BARS_AFTER_DELISTING}
    check = next(c for c in checks if c.rule == NO_BARS_AFTER_DELISTING)
    [row] = check.violations.to_dicts()
    assert row["security_id"] == "SEC_TRUNC_DELIST"
    assert row["session"] == date(2018, 7, 2)


def test_bar_before_a_later_same_ticker_non_equity_row_still_fails(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # The resolver's rule 7 only runs a span on when both rows are EQUITY
    # (spec data-foundation.md): a later row of the same ticker that is a
    # non-equity class (a right, here) never does, so this is still a
    # genuine resumption.
    known = datetime(2019, 3, 1, 21, 0, tzinfo=UTC)
    insert_row(
        fixture_store,
        "listings",
        {
            "security_id": "SEC_TRUNC_DELIST",
            "ticker": "TRHX",
            "exchange": "NASDAQ",
            "class_title": "Rights",
            "valid_from": date(2019, 3, 1),
            "known_at": known,
            "ingested_at": known,
            "source": "fixture",
            "provenance": "filing",
        },
    )
    insert_row(fixture_store, "prices_daily", _bar("SEC_TRUNC_DELIST", date(2018, 7, 2)))
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == {NO_BARS_AFTER_DELISTING}
    check = next(c for c in checks if c.rule == NO_BARS_AFTER_DELISTING)
    [row] = check.violations.to_dicts()
    assert row["security_id"] == "SEC_TRUNC_DELIST"
    assert row["session"] == date(2018, 7, 2)


def test_bar_before_a_same_day_typo_pairs_real_continuation_is_allowed(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # #829 (code-review): the next listing after a delisting can itself be
    # a same-day filer-typo pair (#846) -- the resolver follows the ticker
    # the security held just before that day, not whichever row a sort
    # happens to put first. Here the real continuation (NYSE/TRHX) sorts
    # after the typo row (NASDAQ/TRHZ) by (exchange, ticker); both must be
    # checked.
    known = datetime(2019, 3, 1, 21, 0, tzinfo=UTC)
    insert_row(
        fixture_store,
        "listings",
        {
            "security_id": "SEC_TRUNC_DELIST",
            "ticker": "TRHZ",
            "exchange": "NASDAQ",
            "class_title": "Common Stock",
            "valid_from": date(2019, 3, 1),
            "known_at": known,
            "ingested_at": known,
            "source": "fixture",
            "provenance": "filing",
        },
    )
    insert_row(
        fixture_store,
        "listings",
        {
            "security_id": "SEC_TRUNC_DELIST",
            "ticker": "TRHX",
            "exchange": "NYSE",
            "class_title": "Common Stock",
            "valid_from": date(2019, 3, 1),
            "known_at": known,
            "ingested_at": known,
            "source": "fixture",
            "provenance": "filing",
        },
    )
    insert_row(fixture_store, "prices_daily", _bar("SEC_TRUNC_DELIST", date(2018, 7, 2)))
    checks = integrity_checks(fixture_store, T_END, _settings())
    assert _failed(checks) == set()


_TRHX = "SEC_TRUNC_DELIST"
#: TRHX's Form 25 takes effect on this Sunday; its last fixture bar is
#: 2018-05-25 (fixture README).
_TRHX_EFFECTIVE = date(2018, 6, 24)


def _sessions(first: date, last: date) -> list[date]:
    return [s for s in all_sessions() if first <= s <= last]


def _violating_sessions(conn: duckdb.DuckDBPyConnection, settings: Settings) -> list[date]:
    checks = integrity_checks(conn, T_END, settings)
    check = next(c for c in checks if c.rule == NO_BARS_AFTER_DELISTING)
    return list(check.violations["session"])


def test_trading_that_continues_past_the_effective_date_is_allowed(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # CMPR (#822): the old shares' Form 25 takes effect and the same line
    # keeps trading without a break. The listing's end is its last bar.
    for session in _sessions(date(2018, 5, 29), date(2018, 9, 28)):
        insert_row(fixture_store, "prices_daily", _bar(_TRHX, session))
    assert _violating_sessions(fixture_store, _settings()) == []


def test_bars_resuming_after_a_gap_past_the_effective_date_fail(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # EGLE (#822): the line trades on to 2018-06-29, stops, and bars come
    # back months later: every resumed bar fails, the tail before does not.
    for session in _sessions(date(2018, 5, 29), date(2018, 6, 29)):
        insert_row(fixture_store, "prices_daily", _bar(_TRHX, session))
    resumed = _sessions(date(2018, 10, 1), date(2018, 10, 5))
    for session in resumed:
        insert_row(fixture_store, "prices_daily", _bar(_TRHX, session))
    assert _violating_sessions(fixture_store, _settings()) == resumed


@pytest.mark.parametrize("off_exchange", ["NONE", "OTC"])
def test_an_otc_row_before_the_effective_date_does_not_end_the_check(
    fixture_store: duckdb.DuckDBPyConnection, off_exchange: str
) -> None:
    # Suspension sequence: TRHX quoted OTC from 2018-06-01, before its Form
    # 25 takes effect. Bars resuming months later still fail.
    insert_row(
        fixture_store, "listings", _listing_row(_TRHX, "TRHX", off_exchange, date(2018, 6, 1))
    )
    resumed = _sessions(date(2018, 10, 1), date(2018, 10, 5))
    for session in resumed:
        insert_row(fixture_store, "prices_daily", _bar(_TRHX, session))
    assert _violating_sessions(fixture_store, _settings()) == resumed


@pytest.mark.parametrize("window", [1, 5])
def test_a_gap_up_to_the_transfer_window_continues_the_tail(
    fixture_store: duckdb.DuckDBPyConnection, window: int
) -> None:
    settings = _settings(master={"transfer_window_sessions": window})
    tail = _sessions(date(2018, 5, 29), date(2018, 6, 29))
    after = _sessions(date(2018, 7, 2), date(2018, 8, 31))
    for session in tail:
        insert_row(fixture_store, "prices_daily", _bar(_TRHX, session))
    # `window` missing sessions, then trading again: still the tail.
    for session in after[window : window + 3]:
        insert_row(fixture_store, "prices_daily", _bar(_TRHX, session))
    assert _violating_sessions(fixture_store, settings) == []
    # One more missing session: the bars after it resume, and fail.
    late = after[window + 3 + window + 1 :]
    for session in late:
        insert_row(fixture_store, "prices_daily", _bar(_TRHX, session))
    assert _violating_sessions(fixture_store, settings) == late


@pytest.mark.parametrize(
    ("first_bar", "fails"), [(date(2018, 6, 25), False), (date(2018, 7, 9), True)]
)
def test_with_no_earlier_bar_the_gap_counts_from_the_effective_date(
    fixture_store: duckdb.DuckDBPyConnection, first_bar: date, fails: bool
) -> None:
    fixture_store.execute("DELETE FROM prices_daily WHERE security_id = ?", [_TRHX])
    bars = _sessions(first_bar, first_bar + timedelta(days=14))
    for session in bars:
        insert_row(fixture_store, "prices_daily", _bar(_TRHX, session))
    assert _violating_sessions(fixture_store, _settings()) == (bars if fails else [])


def test_no_rule_reads_the_universe_sic_key(fixture_store: duckdb.DuckDBPyConnection) -> None:
    """ADR 0006 amendment 2026-10-11 (#1540), property 8: the `guarded_sic_default`
    rule is gone and a store read under a named range still passes."""
    settings = _settings()
    named = settings.model_copy(
        update={
            "universe": settings.universe.model_copy(update={"exclude_sic_ranges": ((4900, 4999),)})
        }
    )
    assert "guarded_sic_default" not in INTEGRITY_RULES
    assert health_report(fixture_store, T_END, named).ok


def test_report_fails_naming_each_injected_rule(fixture_store: duckdb.DuckDBPyConnection) -> None:
    insert_row(fixture_store, "prices_daily", _bar("SEC_TRUNC_DELIST", date(2018, 7, 2)))
    report = health_report(fixture_store, T_END, _settings())
    assert not report.ok
    assert report.failures == (NO_BARS_AFTER_DELISTING,)


# --- No look-ahead ------------------------------------------------------------


@pytest.fixture
def truncated(fixture_store: duckdb.DuckDBPyConnection) -> Iterator[TruncatedStore]:
    store = TruncatedStore(fixture_store)
    try:
        yield store
    finally:
        store.close()


def _probes(conn: duckdb.DuckDBPyConnection) -> list[datetime]:
    """Probes around every `known_at` outside `prices_daily`, and around the
    bar `known_at`s that matter to these metrics: month-end closes and
    revisions (a bar known later than its session's close). The other
    1,700-odd bar closes differ from their neighbours by one ordinary bar."""
    tables = [table for table in TABLE_PROVENANCE_VALUES if table != "prices_daily"]
    probes = set(probe_timestamps(conn, tables))
    bars = conn.execute("SELECT DISTINCT session, known_at FROM prices_daily").fetchall()
    for session, known_at in bars:
        month_end = session == last_session_of_month(session.year, session.month)
        if month_end or known_at != session_close(session):
            probes.update((known_at - PROBE_EPSILON, known_at + PROBE_EPSILON))
    return sorted(probes)


def _assert_as_of_metrics_invariant_at(
    fixture_store: duckdb.DuckDBPyConnection,
    truncated: TruncatedStore,
    settings: Settings,
    t: datetime,
) -> None:
    cut = truncated.at(t)
    assert coverage(fixture_store, t, settings) == coverage(cut, t, settings), t
    assert bar_gaps(fixture_store, t).rows.equals(bar_gaps(cut, t).rows), t
    assert static_reliance(fixture_store, t, settings) == static_reliance(cut, t, settings), t
    full_delisted = delisted_names(fixture_store, t, settings).frame
    assert full_delisted.equals(delisted_names(cut, t, settings).frame), t
    assert unclassifiable(fixture_store, t) == unclassifiable(cut, t), t
    # The two integrity rules derived at `t` as the listings are read
    # (module docstring), not merely read off stored rows (#827).
    # Only these two are computed (via the same helpers `integrity_checks`
    # uses): the rest of `integrity_checks` is not asserted here, and
    # its rate rules cost seconds per call at ~1,900 probes (#1669).
    window = settings.master.transfer_window_sessions
    full_listings = listing_ends_as_of(fixture_store, t, settings)
    cut_listings = listing_ends_as_of(cut, t, settings)
    full_overlaps, _ = _overlapping_listings(full_listings, settings)
    cut_overlaps, _ = _overlapping_listings(cut_listings, settings)
    assert full_overlaps.equals(cut_overlaps), (NON_OVERLAPPING_LISTINGS, t)
    full_after = _bars_after_delisting(fixture_store, t, full_listings, window)
    cut_after = _bars_after_delisting(cut, t, cut_listings, window)
    assert full_after.equals(cut_after), (NO_BARS_AFTER_DELISTING, t)


#: `_probes` on the fixture store, pinned (T216): the chunked test below walks exactly these.
PROBE_COUNT = 1936
PROBE_DIGEST = "01a1b6bb43d91d9f55b490c27c2176da46a823a86918b00c8bfa26f9f1a10ded"


def test_as_of_metrics_chunks_are_the_pinned_probe_set(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """No probe dropped: the chunks' union is today's probe set, by count and hash."""
    assert_chunks_are_the_probe_set(_probes(fixture_store), PROBE_COUNT, PROBE_DIGEST)


def test_a_planted_lookahead_fails_exactly_one_metrics_chunk(
    fixture_store: duckdb.DuckDBPyConnection,
    truncated: TruncatedStore,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `coverage` that reads 400 days past T on the full store at one probe fails the
    chunk holding that probe and no other."""
    probes = _probes(fixture_store)
    planted = probes[900]
    real = coverage

    def leaky(conn: duckdb.DuckDBPyConnection, t: datetime, s: Settings) -> Any:
        read_at = t + timedelta(days=400) if conn is fixture_store and t == planted else t
        return real(conn, read_at, s)

    monkeypatch.setitem(globals(), "coverage", leaky)
    failed = failing_chunks(
        probes[880:920],
        lambda t: _assert_as_of_metrics_invariant_at(fixture_store, truncated, settings, t),
    )
    assert failed == [(900 - 880) % PROBE_CHUNKS]


@pytest.mark.parametrize("chunk", range(PROBE_CHUNKS))
def test_as_of_metrics_invariant_under_truncation(
    fixture_store: duckdb.DuckDBPyConnection,
    truncated: TruncatedStore,
    settings: Settings,
    chunk: int,
) -> None:
    """Every metric read as of T equals the same metric on the store cut
    to `known_at <= T`, at the probes of `_probes` (the survivorship gap
    has its own suite over every probe in `tests/lookahead/`). The probes are
    split into `PROBE_CHUNKS` strided chunks, one test each, so xdist spreads them."""
    for t in probe_chunk(_probes(fixture_store), chunk):
        _assert_as_of_metrics_invariant_at(fixture_store, truncated, settings, t)


# --- Owner-accepted same-day pairs (#855) -----------------------------------

#: #855's shape: a security's first-ever listing is a same-day pair of two
#: tickers differing by a letter transposition (HACAR/HCACR, 2026-09-23 on the
#: owner's store): no held ticker anchors the typo rule, and they are not one
#: Alpaca symbol under two spellings.
FIRST_PAIR_SID = "0002079013:share-rights"
FIRST_PAIR_DAY = date(2019, 6, 3)
FIRST_PAIR_ENTRY = f"{FIRST_PAIR_SID}@{FIRST_PAIR_DAY.isoformat()}"


def _insert_first_listing_pair(conn: duckdb.DuckDBPyConnection) -> None:
    for ticker in ("HACAR", "HCACR"):
        insert_row(
            conn,
            "listings",
            _listing_row(FIRST_PAIR_SID, ticker, "NASDAQ", FIRST_PAIR_DAY, "Rights"),
        )


def _accepting(*entries: str) -> Settings:
    return _settings(universe={"accepted_same_day_pairs": list(entries)})


def test_a_first_listing_same_day_pair_fails_until_the_owner_accepts_it(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    _insert_first_listing_pair(fixture_store)
    unaccepted = health_report(fixture_store, T_END, _settings())
    assert unaccepted.failures == (NON_OVERLAPPING_LISTINGS,)
    assert unaccepted.accepted_same_day_pairs.frame.is_empty()

    report = health_report(fixture_store, T_END, _accepting(FIRST_PAIR_ENTRY))
    assert report.ok, report.failures
    # Never silently hidden: the accepted pair is listed in the report.
    [row] = report.accepted_same_day_pairs.frame.to_dicts()
    assert (row["security_id"], row["ticker"], row["next_ticker"]) == (
        FIRST_PAIR_SID,
        "HACAR",
        "HCACR",
    )
    assert row["valid_from"] == row["next_valid_from"] == FIRST_PAIR_DAY
    # `integrity_checks` on its own reads the same list.
    assert _failed(integrity_checks(fixture_store, T_END, _accepting(FIRST_PAIR_ENTRY))) == set()


@pytest.mark.parametrize(
    "entry",
    [
        f"{FIRST_PAIR_SID}@2019-06-04",  # another day
        f"{FIRST_PAIR_SID}-x@{FIRST_PAIR_DAY.isoformat()}",  # another security
        f"SEC_DUAL_A@{FIRST_PAIR_DAY.isoformat()}",  # another security, same day
    ],
)
def test_an_accepted_pair_entry_excuses_only_its_own_security_and_day(
    fixture_store: duckdb.DuckDBPyConnection, entry: str
) -> None:
    _insert_first_listing_pair(fixture_store)
    report = health_report(fixture_store, T_END, _accepting(entry))
    assert report.failures == (NON_OVERLAPPING_LISTINGS,)
    check = next(c for c in report.integrity if c.rule == NON_OVERLAPPING_LISTINGS)
    assert check.violations["security_id"].to_list() == [FIRST_PAIR_SID]
    assert report.accepted_same_day_pairs.frame.is_empty()


def test_an_accepted_pair_does_not_excuse_a_late_form25_on_its_row(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # The entry tolerates the same-start test only: a Form 25 on the pair's
    # line filed months after the next exchange line started still fails.
    _insert_first_listing_pair(fixture_store)
    insert_row(
        fixture_store,
        "listings",
        _listing_row(FIRST_PAIR_SID, "HCACR", "NYSE", date(2019, 7, 1), "Rights"),
    )
    insert_row(
        fixture_store,
        "delistings",
        _form25_row(FIRST_PAIR_SID, "NASDAQ", date(2020, 1, 10), date(2020, 1, 20)),
    )
    _stopped_after(fixture_store, FIRST_PAIR_SID, date(2020, 1, 20))
    report = health_report(fixture_store, T_END, _accepting(FIRST_PAIR_ENTRY))
    check = next(c for c in report.integrity if c.rule == NON_OVERLAPPING_LISTINGS)
    assert not check.passed
    assert set(check.violations["next_valid_from"].to_list()) == {date(2019, 7, 1)}
    # The Form 25 ended both rows of the pair, so they are one line without the
    # owner's entry (#3242); the late filing still fails against the NYSE line.
    assert report.accepted_same_day_pairs.frame.height == 0


@pytest.mark.parametrize("bad", ["SEC_A", "@2019-06-03", "SEC_A@2019-13-01", "SEC_A@"])
def test_accepted_same_day_pair_entries_are_validated(bad: str) -> None:
    assert parse_accepted_same_day_pair(FIRST_PAIR_ENTRY) == (FIRST_PAIR_SID, FIRST_PAIR_DAY)
    with pytest.raises(ValueError):
        parse_accepted_same_day_pair(bad)
    with pytest.raises(ValidationError):
        _accepting(bad)


def test_accepted_same_day_pairs_default_empty() -> None:
    assert _settings().universe.accepted_same_day_pairs == []


def test_an_accepted_day_is_one_line_for_every_row_of_that_day(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # Code-review on #917: HACAR tagged on two exchanges that day (one line,
    # #822) sorts HACAR@NASDAQ, HACAR@NYSE, HCACR@NYSE. HACAR@NASDAQ's own
    # Form 25, filed later, must not find the accepted partner HCACR as its
    # "next exchange line": the accepted day is one line for all its rows.
    for ticker, exchange in (("HACAR", "NASDAQ"), ("HACAR", "NYSE"), ("HCACR", "NYSE")):
        insert_row(
            fixture_store,
            "listings",
            _listing_row(FIRST_PAIR_SID, ticker, exchange, FIRST_PAIR_DAY, "Rights"),
        )
    insert_row(
        fixture_store,
        "delistings",
        _form25_row(FIRST_PAIR_SID, "NASDAQ", date(2020, 1, 10), date(2020, 1, 20)),
    )
    assert health_report(fixture_store, T_END, _settings()).failures == (NON_OVERLAPPING_LISTINGS,)
    report = health_report(fixture_store, T_END, _accepting(FIRST_PAIR_ENTRY))
    assert report.ok, report.integrity
    assert report.accepted_same_day_pairs.frame["next_ticker"].to_list() == ["HCACR"]


# --- Statement facts (#660, T77c) -------------------------------------------


def test_statement_counts_parses_every_statement_underscore_figure() -> None:
    message = (
        "5 securities; statement_held: 3, statement_unstampable: 0, "
        "statement_vintage_late: 2, statement_conflicts: 1, statement_restated: 4, "
        "statement_non_usd: 0, statement_malformed: 0, statement_derived: 7, "
        "statement_none: 1; missing benchmarks: none"
    )
    assert statement_counts(message) == {
        "held": 3,
        "unstampable": 0,
        "vintage_late": 2,
        "conflicts": 1,
        "restated": 4,
        "non_usd": 0,
        "malformed": 0,
        "derived": 7,
        "none": 1,
    }


def test_statement_counts_empty_on_none_or_no_figures() -> None:
    assert statement_counts(None) == {}
    assert statement_counts("5 securities; missing benchmarks: none") == {}


def test_statement_facts_switched_off_reports_no_coverage(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    off = _settings(edgar={"statement_facts_enabled": False})  # on by default since T78
    report = health_report(fixture_store, T_END, off)
    assert report.statement.enabled is False
    assert report.statement.coverage is None
    assert report.statement.counts == {}
    assert report.statement.vintage_late == 0


def test_statement_facts_report_reads_the_latest_edgar_run_message(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    insert_row(
        fixture_store,
        "ingestion_runs",
        {
            "run_id": "edgar-1",
            "started_at": T_END - timedelta(minutes=5),
            "finished_at": T_END - timedelta(minutes=1),
            "status": "ok",
            "source": "edgar",
            "mode": "session",
            "rows_added": 0,
            "chunk_cursor": None,
            "message": "0 securities; statement_vintage_late: 2, statement_derived: 1",
        },
    )
    report = health_report(fixture_store, T_END, settings)
    assert report.statement.counts == {"vintage_late": 2, "derived": 1}
    assert report.statement.vintage_late == 2


def test_statement_coverage_counts_a_fresh_member_with_both_facts(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # SEC_DUAL_A/SEC_DUAL_B (CIK0001000006) are both universe members at
    # T_DUAL; inserting one fresh revenue and total_assets row under their
    # cik makes both classes count, since the fact belongs to the issuer.
    known = datetime(2018, 6, 8, 20, 30, tzinfo=UTC)
    for name, days in (("revenue", 181), ("total_assets", 0)):
        insert_row(
            fixture_store,
            "statement_facts",
            _statement_fact(
                DUAL_CIK, name, period_end=date(2018, 6, 30), period_days=days, known=known
            ),
        )
    cov = statement_coverage(fixture_store, T_DUAL, _settings())
    assert cov.fresh == 2
    assert cov.total == 5
    assert cov.share == pytest.approx(2 / 5)


def test_statement_coverage_excludes_a_member_missing_one_fact(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    known = datetime(2018, 6, 8, 20, 30, tzinfo=UTC)
    insert_row(
        fixture_store,
        "statement_facts",
        _statement_fact(DUAL_CIK, "revenue", period_end=date(2018, 6, 30), known=known),
    )
    cov = statement_coverage(fixture_store, T_DUAL, _settings())
    assert cov.fresh == 0
    assert cov.total == 5


def test_statement_coverage_excludes_a_stale_fact(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    known = datetime(2016, 1, 10, 20, 30, tzinfo=UTC)
    for name, days in (("revenue", 181), ("total_assets", 0)):
        insert_row(
            fixture_store,
            "statement_facts",
            # More than universe.max_shares_age_days (400) before T_DUAL.
            _statement_fact(
                DUAL_CIK, name, period_end=date(2016, 1, 1), period_days=days, known=known
            ),
        )
    cov = statement_coverage(fixture_store, T_DUAL, _settings())
    assert cov.fresh == 0
    assert cov.total == 5


def test_statement_coverage_ignores_a_fact_not_yet_known_at_t(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    before = datetime(2020, 2, 19, 20, 0, tzinfo=UTC)  # before CIK0001000003's known_at
    after = datetime(2020, 2, 21, 20, 0, tzinfo=UTC)  # after it
    assert statement_coverage(fixture_store, before, _settings()).derived == 0
    assert statement_coverage(fixture_store, after, _settings()).derived == 1


def test_statement_coverage_derived_share_is_not_scoped_to_the_universe(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # SEC_CLEAN_MERGER (CIK0001000003) is delisted long before T_END and is
    # never a universe member, yet its derived gross_profit row still
    # counts: the derived share is a parse-quality count, not a portfolio
    # one (module docstring).
    cov = statement_coverage(fixture_store, T_END, _settings())
    assert cov.derived == 1
    assert cov.reported == REPORTED_GROSS_PROFIT_AT_END
    assert cov.derived_share == pytest.approx(1 / (1 + REPORTED_GROSS_PROFIT_AT_END))


def test_statement_coverage_derived_share_counts_a_dual_class_row_once(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # DUAL_CIK (CIK0001000006) joins through securities_as_of once per
    # class (SEC_DUAL_A, SEC_DUAL_B, SEC_DUAL_PFD): one derived gross_profit
    # row for the issuer must count once, not three times.
    known = datetime(2020, 1, 1, tzinfo=UTC)
    insert_row(
        fixture_store,
        "statement_facts",
        _statement_fact(
            DUAL_CIK,
            "gross_profit",
            period_end=date(2019, 12, 31),
            basis="derived",
            accession="DUALGP",
            known=known,
        ),
    )
    cov = statement_coverage(fixture_store, T_END, _settings())
    assert cov.derived == 2  # CIK0001000003's existing fixture row, plus this one
    assert cov.reported == REPORTED_GROSS_PROFIT_AT_END


def test_statement_coverage_on_a_version_8_store_does_not_crash(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    fixture_store.execute("DELETE FROM schema_version WHERE version = 9")
    fixture_store.execute("DROP TABLE statement_facts")
    cov = statement_coverage(fixture_store, T_END, _settings())
    assert cov.fresh == 0 and cov.total == 0 and cov.derived == 0 and cov.reported == 0


def test_statement_period_days_rule_fails_on_an_injected_mismatch(
    loose_store: duckdb.DuckDBPyConnection,
) -> None:
    known = datetime(2020, 1, 1, tzinfo=UTC)
    bad = _statement_fact("CIK9999999", "revenue", period_end=date(2019, 12, 31), known=known)
    bad["period_days"] = 999  # does not equal period_end - period_start
    insert_row(loose_store, "statement_facts", bad)
    report = health_report(loose_store, T_END, _settings())
    check = next(c for c in report.integrity if c.rule == STATEMENT_PERIOD_DAYS)
    assert not check.passed
    assert check.violations.height == 1
    for other in report.integrity:
        if other.rule != STATEMENT_PERIOD_DAYS:
            assert other.passed, other.rule


def test_statement_basis_rule_fails_on_an_injected_bad_basis(
    loose_store: duckdb.DuckDBPyConnection,
) -> None:
    known = datetime(2020, 1, 1, tzinfo=UTC)
    bad = _statement_fact("CIK9999999", "revenue", period_end=date(2019, 12, 31), known=known)
    bad["basis"] = "guessed"
    insert_row(loose_store, "statement_facts", bad)
    report = health_report(loose_store, T_END, _settings())
    check = next(c for c in report.integrity if c.rule == STATEMENT_BASIS_ALLOWED)
    assert not check.passed
    assert check.violations.to_dicts() == [{"basis": "guessed", "rows": 1}]
    for other in report.integrity:
        if other.rule != STATEMENT_BASIS_ALLOWED:
            assert other.passed, other.rule


def test_statement_derived_matches_components_fails_on_a_wrong_value(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    known = datetime(2020, 1, 1, tzinfo=UTC)
    cik = "CIK7777777"
    for name, value in (("revenue", 1000.0), ("cost_of_revenue", 600.0)):
        insert_row(
            fixture_store,
            "statement_facts",
            _statement_fact(
                cik, name, period_end=date(2019, 12, 31), value=value, accession="ACC3", known=known
            ),
        )
    insert_row(
        fixture_store,
        "statement_facts",
        _statement_fact(
            cik,
            "gross_profit",
            period_end=date(2019, 12, 31),
            value=123.0,  # wrong: should be 1000.0 - 600.0 = 400.0
            accession="ACC3",
            basis="derived",
            known=known,
        ),
    )
    report = health_report(fixture_store, T_END, _settings())
    check = next(c for c in report.integrity if c.rule == STATEMENT_DERIVED_MATCHES_COMPONENTS)
    assert not check.passed
    assert check.violations.to_dicts()[0]["fact_name"] == "gross_profit"
    assert check.violations.to_dicts()[0]["left_value"] == 1000.0
    assert check.violations.to_dicts()[0]["right_value"] == 600.0


def test_statement_derived_matches_components_fails_on_a_wrong_derived_revenue(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#1556: a derived `revenue_financial` row is checked against its own components."""
    known = datetime(2020, 1, 1, tzinfo=UTC)
    cik = "CIK4444444"
    for name, value in (("net_interest_income", 100.0), ("noninterest_income", 60.0)):
        insert_row(
            fixture_store,
            "statement_facts",
            _statement_fact(
                cik, name, period_end=date(2019, 12, 31), value=value, accession="ACC6", known=known
            ),
        )
    insert_row(
        fixture_store,
        "statement_facts",
        _statement_fact(
            cik,
            "revenue_financial",
            period_end=date(2019, 12, 31),
            value=200.0,  # wrong: should be 100.0 + 60.0 = 160.0
            accession="ACC6",
            basis="derived",
            known=known,
        ),
    )
    report = health_report(fixture_store, T_END, _settings())
    check = next(c for c in report.integrity if c.rule == STATEMENT_DERIVED_MATCHES_COMPONENTS)
    assert not check.passed
    row = check.violations.to_dicts()[0]
    assert row["fact_name"] == "revenue_financial"
    assert row["left_value"] == 100.0
    assert row["right_value"] == 60.0


def test_statement_derived_matches_components_rejects_an_unknown_operator(
    fixture_store: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1556 (safety nit): the operator is pasted into the SQL, so health
    accepts only `+` or `-`, the two the ingest computes."""
    monkeypatch.setattr(
        "tradepartner.health.DERIVED_FACTS",
        (("gross_profit", "revenue", "cost_of_revenue", "*"),),
    )
    with pytest.raises(ValueError, match="operator"):
        health_report(fixture_store, T_END, _settings())


def test_statement_derived_matches_components_fails_on_a_missing_component(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    known = datetime(2020, 1, 1, tzinfo=UTC)
    cik = "CIK6666666"
    insert_row(
        fixture_store,
        "statement_facts",
        _statement_fact(
            cik, "revenue", period_end=date(2019, 12, 31), accession="ACC4", known=known
        ),
    )
    insert_row(
        fixture_store,
        "statement_facts",
        _statement_fact(
            cik,
            "gross_profit",
            period_end=date(2019, 12, 31),
            value=1.0,
            accession="ACC4",
            basis="derived",
            known=known,
        ),
    )
    report = health_report(fixture_store, T_END, _settings())
    check = next(c for c in report.integrity if c.rule == STATEMENT_DERIVED_MATCHES_COMPONENTS)
    assert not check.passed
    assert check.violations.height == 1
    row = check.violations.to_dicts()[0]
    assert row["left_value"] == 100.0  # the inserted revenue value
    assert row["right_value"] is None


def test_statement_derived_matches_components_passes_on_a_correct_value(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    known = datetime(2020, 1, 1, tzinfo=UTC)
    cik = "CIK5555555"
    for name, value in (("revenue", 1000.0), ("cost_of_revenue", 600.0)):
        insert_row(
            fixture_store,
            "statement_facts",
            _statement_fact(
                cik, name, period_end=date(2019, 12, 31), value=value, accession="ACC5", known=known
            ),
        )
    insert_row(
        fixture_store,
        "statement_facts",
        _statement_fact(
            cik,
            "gross_profit",
            period_end=date(2019, 12, 31),
            value=400.0,
            accession="ACC5",
            basis="derived",
            known=known,
        ),
    )
    report = health_report(fixture_store, T_END, _settings())
    check = next(c for c in report.integrity if c.rule == STATEMENT_DERIVED_MATCHES_COMPONENTS)
    assert check.passed


def test_statement_integrity_rules_pass_on_a_version_8_store(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    fixture_store.execute("DELETE FROM schema_version WHERE version = 9")
    fixture_store.execute("DROP TABLE statement_facts")
    report = health_report(fixture_store, T_END, settings)
    for rule in (
        STATEMENT_PERIOD_DAYS,
        STATEMENT_DERIVED_MATCHES_COMPONENTS,
        STATEMENT_BASIS_ALLOWED,
    ):
        check = next(c for c in report.integrity if c.rule == rule)
        assert check.passed, rule


# --- Filing events (#1358, T164e) -------------------------------------------

_EVENT_RULES = (
    FILING_EVENTS_KNOWN_AT_IS_ACCEPTED_AT,
    FILING_EVENTS_FORM_ALLOWED,
    FILING_EVENTS_ITEMS_NOT_NULL,
    FILING_EVENTS_UNIQUE,
)


def _event(accession: str, *, form: str = "8-K", items: str | None = "2.02") -> dict[str, Any]:
    known = datetime(2020, 3, 2, 21, 0, tzinfo=UTC)
    return {
        "cik": "CIK0001000011",
        "accession": accession,
        "form": form,
        "items": items,
        "accepted_at": known,
        "known_at": known,
        "ingested_at": known,
        "source": "edgar",
        "provenance": "filing",
    }


def _only_failure(conn: duckdb.DuckDBPyConnection, rule: str, settings: Settings) -> Any:
    report = health_report(conn, T_END, settings)
    check = next(c for c in report.integrity if c.rule == rule)
    assert not check.passed
    for other in report.integrity:
        if other.rule != rule:
            assert other.passed, other.rule
    return check.violations


def test_filing_events_report_counts_per_form_and_the_switch(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """The fixture's three 8-K rows; the switch's state; no counts while no
    run names any."""
    report = health_report(fixture_store, T_END, _settings(edgar={"filing_events_enabled": True}))
    events = report.filing_events
    assert events.enabled is True
    assert events.per_form.to_dicts() == [
        {
            "form": "8-K",
            "rows": 3,
            "latest_accepted_at": datetime(2020, 5, 12, 13, 0, tzinfo=UTC),
        }
    ]
    assert events.counts == {}
    assert events.warnings == ()
    assert health_report(fixture_store, T_END, _settings()).filing_events.enabled is False


def test_filing_events_report_reads_the_last_runs_counts_with_the_two_warnings(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    message = (
        "10 securities; filing_events_added: 3, filing_events_not_yet_known: 1, "
        "filing_events_unstamped: 2, filing_events_items_missing: 4, "
        "filing_events_clock_suspect: 5; missing benchmarks: none"
    )
    _run(fixture_store, "r-events", "edgar", "ok", T_END - timedelta(hours=1), message=message)
    report = health_report(fixture_store, T_END, _settings())
    assert report.filing_events.counts == {
        "added": 3,
        "not_yet_known": 1,
        "unstamped": 2,
        "items_missing": 4,
        "clock_suspect": 5,
    }
    assert report.filing_events.warnings == (
        "filing_events_items_missing: 4",
        "filing_events_clock_suspect: 5",
    )
    assert filing_event_counts(None) == {}
    assert filing_event_counts("statement_added: 3") == {}


def test_filing_events_rules_pass_on_the_fixture_store(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    report = health_report(fixture_store, T_END, settings)
    for rule in _EVENT_RULES:
        assert next(c for c in report.integrity if c.rule == rule).passed, rule


def test_filing_events_rules_pass_on_a_store_without_the_table(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    fixture_store.execute("DROP TABLE filing_events")
    report = health_report(fixture_store, T_END, settings)
    for rule in _EVENT_RULES:
        assert next(c for c in report.integrity if c.rule == rule).passed, rule
    assert report.filing_events.per_form.is_empty()


def test_known_at_not_the_acceptance_fails_its_rule(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    row = _event("ACC-E1")
    row["known_at"] = row["accepted_at"] - timedelta(days=1)  # the `filed`-date trap
    insert_row(loose_store, "filing_events", row)
    violations = _only_failure(loose_store, FILING_EVENTS_KNOWN_AT_IS_ACCEPTED_AT, settings)
    assert violations.to_dicts() == [{"cik": "CIK0001000011", "accession": "ACC-E1", "rows": 1}]


def test_a_form_outside_event_forms_fails_its_rule(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    insert_row(fixture_store, "filing_events", _event("ACC-E2", form="8-K/A"))
    narrowed = _settings(edgar={"event_forms": ["8-K"]})
    violations = _only_failure(fixture_store, FILING_EVENTS_FORM_ALLOWED, narrowed)
    assert violations.to_dicts() == [{"form": "8-K/A", "rows": 1}]
    report = health_report(fixture_store, T_END, _settings())
    assert next(c for c in report.integrity if c.rule == FILING_EVENTS_FORM_ALLOWED).passed


def test_null_items_fails_its_rule(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    insert_row(loose_store, "filing_events", _event("ACC-E3", items=None))
    violations = _only_failure(loose_store, FILING_EVENTS_ITEMS_NOT_NULL, settings)
    assert violations["accession"].to_list() == ["ACC-E3"]


def test_a_duplicate_accession_fails_its_rule(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    insert_row(loose_store, "filing_events", _event("ACC-E4"))
    insert_row(loose_store, "filing_events", _event("ACC-E4", items="5.02"))
    violations = _only_failure(loose_store, FILING_EVENTS_UNIQUE, settings)
    assert violations.to_dicts() == [{"cik": "CIK0001000011", "accession": "ACC-E4", "rows": 2}]


@pytest.mark.parametrize(
    ("accepted_at", "filed"),
    [
        # The fixture's three rows (T164b): the 16:05 New York trap filed the
        # same session, the 20:30 one filed the next day, the 09:00 `5.02`.
        (datetime(2020, 4, 30, 20, 5, tzinfo=UTC), date(2020, 4, 30)),
        (datetime(2020, 5, 6, 0, 30, tzinfo=UTC), date(2020, 5, 6)),
        (datetime(2020, 5, 12, 13, 0, tzinfo=UTC), date(2020, 5, 12)),
        # A Saturday filing is dated the next business day: not a moved clock.
        (datetime(2020, 5, 2, 14, 0, tzinfo=UTC), date(2020, 5, 4)),
    ],
)
def test_the_clock_detector_flags_nothing_on_true_stamps(
    accepted_at: datetime, filed: date
) -> None:
    assert clock_suspect(accepted_at, filed) is False


@pytest.mark.parametrize(
    ("accepted_at", "filed"),
    [
        # Early: 13:40 New York on session 2021-11-03, dated 11-04 (the
        # amendment's CIK 0000077877 example).
        (datetime(2021, 11, 3, 17, 40, tzinfo=UTC), date(2021, 11, 4)),
        # Late: stamped 20:30 New York on 04-30, a day after its 04-29 filing date.
        (datetime(2020, 5, 1, 0, 30, tzinfo=UTC), date(2020, 4, 29)),
    ],
)
def test_the_clock_detector_flags_a_moved_stamp(accepted_at: datetime, filed: date) -> None:
    assert clock_suspect(accepted_at, filed) is True


# --- The coverage check against a named reference (#1541, T180) --------------

#: SEC_STATIC_PRE2019's only listing is `snapshot_static`, known 2020-01-15:
#: after the 2019-12-31 sample, before the 2020-06-30 one (fixture README).
PRE9 = "CIK0001000019:PRE9"
#: SEC_FACTS_RESTATED: the one member of `universe_as_of(close(2019-12-31))`.
FRST_CIK = "CIK0001000016"
S_2019 = date(2019, 12, 31)
S_2020 = date(2020, 6, 30)


def _coverage_settings(*names: str, check_enabled: bool = False, **extra: Any) -> Settings:
    """`coverage` with `names` as the reference list (the default list when none)."""
    listed = {"reference_names": list(names)} if names else {}
    return _settings(coverage={**listed, "check_enabled": check_enabled, **extra})


def _missing_at(block: CoverageReference, session: date) -> list[dict[str, Any]]:
    return block.reference_missing.filter(pl.col("session") == session).to_dicts()


def _late_at(block: CoverageReference, session: date) -> list[str]:
    return block.late_known.filter(pl.col("session") == session)["security_id"].to_list()


def test_sample_sessions_are_month_ends_from_sample_from_and_a_weekend_samples_the_friday() -> None:
    settings = _coverage_settings(sample_months=[5, 12])
    # 2020-05-31 is a Sunday: the month's last session is Friday 2020-05-29.
    assert sample_sessions(T_END, settings) == (S_2019, date(2020, 5, 29))
    assert sample_sessions(T_END, _coverage_settings()) == (S_2019, S_2020)
    # Only sessions completed at `t`: the close of 2020-06-30 itself counts, the
    # instant before it does not.
    before = T_END - timedelta(microseconds=1)
    assert sample_sessions(before, _coverage_settings()) == (S_2019,)
    later = _coverage_settings(sample_from=date(2020, 1, 1))
    assert sample_sessions(T_END, later) == (S_2020,)


def test_a_static_only_name_known_after_s_is_missing_with_its_exclusion_and_late_known(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    block = coverage_reference(fixture_store, T_END, _coverage_settings(PRE9))
    [row] = _missing_at(block, S_2019)
    assert row["security_id"] == "SEC_STATIC_PRE2019"
    assert (row["rule"], row["rule_name"], row["reason"]) == (2, "exchange", "not_listed")
    assert _late_at(block, S_2019) == ["SEC_STATIC_PRE2019"]
    [late] = block.late_known.to_dicts()
    assert late["provenance"] == STATIC
    assert late["first_known_at"] == datetime(2020, 1, 15, 14, 0, tzinfo=UTC)
    # Known by 2020-06-30: listed then, and missing only for its own shares rule.
    assert _late_at(block, S_2020) == []
    [later] = _missing_at(block, S_2020)
    assert (later["rule_name"], later["reason"]) == ("shares", "no_shares")
    samples = block.samples.to_dicts()
    assert [s["late_known"] for s in samples] == [1, 0]
    assert samples[0]["late_share"] == 1 / samples[0]["listed"]
    assert block.failed


def test_a_filing_row_known_before_s_beside_the_static_one_is_in_neither(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    known = datetime(2018, 12, 3, 20, 30, tzinfo=UTC)
    insert_row(
        fixture_store,
        "listings",
        {
            "security_id": "SEC_STATIC_PRE2019",
            "ticker": "PRE9",
            "exchange": "NYSE",
            "class_title": "Common Stock",
            "valid_from": date(2019, 1, 2),
            "known_at": known,
            "ingested_at": known,
            "source": "edgar",
            "provenance": "filing",
        },
    )
    shares_known = datetime(2019, 11, 1, 20, 30, tzinfo=UTC)
    insert_row(
        fixture_store,
        "facts",
        {
            "security_id": "SEC_STATIC_PRE2019",
            "fact_name": "shares_outstanding",
            "as_of_date": date(2019, 10, 31),
            "class_member": "",
            "value": 10_000_000,
            "filing_accession": "0001000019-19-000001",
            "known_at": shares_known,
            "ingested_at": shares_known,
            "source": "edgar",
            "provenance": "filing",
        },
    )
    block = coverage_reference(fixture_store, T_END, _coverage_settings(PRE9))
    assert _missing_at(block, S_2019) == []
    assert _late_at(block, S_2019) == []
    assert block.reference_missing.is_empty()
    assert not block.failed


def test_an_entrys_from_and_to_bound_the_sessions_it_is_checked_on(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # FRST is a member on 2019-12-31 and excluded (stale shares) on 2020-06-30.
    open_ended = coverage_reference(fixture_store, T_END, _coverage_settings(f"{FRST_CIK}:FRST"))
    assert [r["session"] for r in open_ended.reference_missing.to_dicts()] == [S_2020]
    to_2019 = coverage_reference(
        fixture_store, T_END, _coverage_settings(f"{FRST_CIK}:FRST::2019-12-31")
    )
    assert to_2019.reference_missing.is_empty()
    assert to_2019.samples["references"].to_list() == [1, 0]
    from_2020 = coverage_reference(
        fixture_store, T_END, _coverage_settings(f"{FRST_CIK}:FRST:2020-01-01")
    )
    assert from_2020.samples["references"].to_list() == [0, 1]
    [row] = from_2020.reference_missing.to_dicts()
    assert (row["session"], row["rule_name"], row["reason"]) == (S_2020, "shares", "stale_shares")
    only_2019 = coverage_reference(
        fixture_store, T_END, _coverage_settings(f"{FRST_CIK}:FRST:2019-12-31:2019-12-31")
    )
    assert only_2019.samples["references"].to_list() == [1, 0]
    assert only_2019.reference_missing.is_empty()


def test_a_missing_reference_names_a_member_under_another_ticker_or_no_security(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    settings = _coverage_settings(f"{FRST_CIK}:FRSX::2019-12-31", "CIK0009999999:NOPE::2019-12-31")
    block = coverage_reference(fixture_store, T_END, settings)
    reasons = {
        (r["ticker"], r["security_id"], r["rule"], r["reason"]) for r in _missing_at(block, S_2019)
    }
    assert reasons == {("FRSX", None, None, "ticker:FRST"), ("NOPE", None, None, "no_security")}


def test_the_latest_sample_is_cross_checked_against_the_snapshot_ciks(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    block = coverage_reference(fixture_store, T_END, _coverage_settings())
    # SEC_SPY, SEC_MTUM and SEC_STATIC_PRE2019: `snapshot_static` rows on NYSE.
    expected = fixture_store.execute(
        """
        SELECT count(DISTINCT s.cik) FROM listings l JOIN securities s USING (security_id)
        WHERE l.provenance IN ('snapshot', 'snapshot_static')
          AND l.exchange IN ('NYSE', 'NASDAQ', 'NYSE_AMERICAN')
        """
    ).fetchone()
    assert expected is not None
    assert block.snapshot_ciks == expected[0] == 3
    assert block.samples["members"].to_list() == [1, 0]
    assert block.member_ratio == 0 / 3
    empty = coverage_reference(fixture_store, T_END, _coverage_settings(sample_months=[7]))
    assert empty.samples.is_empty()
    assert empty.member_ratio is None


def test_coverage_reference_names_fails_only_with_check_enabled(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    report_only = health_report(
        fixture_store, T_END, _coverage_settings(PRE9), with_coverage_reference=True
    )
    assert report_only.coverage_reference is not None
    assert report_only.coverage_reference.failed
    assert COVERAGE_REFERENCE_NAMES not in report_only.failures
    assert report_only.ok
    enforced = health_report(fixture_store, T_END, _coverage_settings(PRE9, check_enabled=True))
    assert enforced.coverage_reference is not None
    assert enforced.failures == (COVERAGE_REFERENCE_NAMES,)
    assert not enforced.ok
    assert COVERAGE_REFERENCE_NAMES not in INTEGRITY_RULES
    assert [check.rule for check in enforced.integrity] == list(INTEGRITY_RULES)


def test_check_enabled_passes_on_the_fixture_with_names_the_fixture_lists(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    settings = _coverage_settings(f"{FRST_CIK}:FRST::2019-12-31", check_enabled=True)
    report = health_report(fixture_store, T_END, settings)
    assert report.coverage_reference is not None
    assert report.coverage_reference.reference_missing.is_empty()
    assert report.ok, report.failures


def test_without_the_flag_and_with_the_default_off_nothing_is_computed(
    fixture_store: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the coverage block was computed")

    monkeypatch.setattr(health, "_coverage_reference", refuse)
    settings = _settings()
    assert settings.coverage.check_enabled is False
    report = health_report(fixture_store, T_END, settings)
    assert report.coverage_reference is None
    assert report.ok
    # Asked never, even while the switch is on (the page's plain refresh).
    enforced = _coverage_settings(PRE9, check_enabled=True)
    assert (
        health_report(
            fixture_store, T_END, enforced, with_coverage_reference=False
        ).coverage_reference
        is None
    )
    with pytest.raises(AssertionError, match="computed"):
        health_report(fixture_store, T_END, settings, with_coverage_reference=True)


def test_coverage_reference_reads_only_rows_known_at_t(
    fixture_store: duckdb.DuckDBPyConnection, truncated: TruncatedStore
) -> None:
    """Truncation invariance: at `t`, the block on the full store equals the
    block on a store holding only the rows known at `t` (spec "Look-ahead")."""
    settings = _coverage_settings(PRE9, f"{FRST_CIK}:FRST")
    for t in (T_END, datetime(2020, 1, 15, 14, 0, tzinfo=UTC), session_close(S_2019)):
        full = coverage_reference(fixture_store, t, settings)
        cut = coverage_reference(truncated.at(t), t, settings)
        assert full.samples.equals(cut.samples), t
        assert full.reference_missing.equals(cut.reference_missing), t
        assert full.late_known.equals(cut.late_known), t
        assert full.snapshot_ciks == cut.snapshot_ciks, t


def test_a_row_retracted_before_s_and_restated_after_it_is_late_known(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """A read at close(S) sees the key's latest revision then; a retraction
    in force at S hides it, whatever an earlier or later revision says."""
    row = {
        "security_id": "SEC_STATIC_PRE2019",
        "ticker": "PRE9",
        "exchange": "NYSE",
        "class_title": "Common Stock",
        "valid_from": date(2019, 1, 2),
        "source": "edgar",
        "provenance": "filing",
    }
    for known, retracted in (
        (datetime(2018, 12, 3, 20, 30, tzinfo=UTC), False),
        (datetime(2019, 11, 1, 20, 30, tzinfo=UTC), True),
        (datetime(2020, 2, 3, 20, 30, tzinfo=UTC), False),
    ):
        insert_row(
            fixture_store,
            "listings",
            {**row, "known_at": known, "ingested_at": known, "retracted": retracted},
        )
    block = coverage_reference(fixture_store, T_END, _coverage_settings(PRE9))
    assert _late_at(block, S_2019) == ["SEC_STATIC_PRE2019"]
    assert _late_at(block, S_2020) == []


def test_a_block_that_checked_nothing_is_never_a_pass(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    no_sample = coverage_reference(
        fixture_store, T_END, _coverage_settings(PRE9, sample_months=[7])
    )
    assert not no_sample.failed
    assert not no_sample.checked
    assert no_sample.verdict == "nothing checked"
    out_of_window = coverage_reference(
        fixture_store, T_END, _coverage_settings("CIK0001000019:PRE9:2021-01-04")
    )
    assert out_of_window.verdict == "nothing checked"
    checked = coverage_reference(
        fixture_store, T_END, _coverage_settings(f"{FRST_CIK}:FRST::2019-12-31")
    )
    assert checked.verdict == "pass"
    assert (
        coverage_reference(fixture_store, T_END, _coverage_settings(PRE9)).verdict
        == "2 missing (report-only)"
    )
    enforced = coverage_reference(
        fixture_store, T_END, _coverage_settings(PRE9, check_enabled=True)
    )
    assert enforced.verdict == "fail (2)"


def test_a_sample_from_before_the_calendar_starts_at_the_calendars_first_session() -> None:
    settings = _coverage_settings(sample_from=date(1900, 1, 1))
    sessions = sample_sessions(T_END, settings)
    assert sessions[0] >= all_sessions()[0]
    assert sessions[-2:] == (S_2019, S_2020)


# --- Rates health (#1498, T169e) ---------------------------------------------


def test_rates_fixture_health_and_fred_last_ingest(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """The generated rate fixture passes every check and reports its revision."""
    report = health_report(fixture_store, T_END, _settings())
    assert report.ok
    rate = next(item for item in report.rates.series if item.series == "DTB3")
    expected = fixture_store.execute("SELECT count(*) FROM rates").fetchone()[0]
    assert rate.rows == expected
    assert rate.latest_observation_date == date(2020, 6, 26)
    assert rate.latest_known_at == T_END
    assert rate.revised_keys == 1
    assert rate.longest_gap_sessions >= 1
    assert any("revised keys" in warning for warning in rate.warnings)
    assert "fred" in [item.source for item in report.ingests]
    for rule in (RATE_KNOWN_AT, RATE_UNIQUE, RATE_VALUE_FINITE):
        assert next(check for check in report.integrity if check.rule == rule).passed


def test_rates_last_daily_late_count_and_plausible_warning_do_not_fail_check(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """Recent late rows and an implausible print warn, while --check passes."""
    insert_row(
        fixture_store,
        "ingestion_runs",
        {
            "run_id": 9999,
            "started_at": T_END - timedelta(hours=1),
            "finished_at": T_END - timedelta(hours=1),
            "status": "ok",
            "source": "fred",
            "mode": "session",
            "rows_added": 1,
            "chunk_cursor": "rates;series=DTB3;through=2020-06-26",
            "message": "series=DTB3; rates_revisions=0; rates_late_rows=1; "
            "rates_missing_values=2; stale_sessions=2",
        },
    )
    insert_row(
        fixture_store,
        "ingestion_runs",
        {
            "run_id": 10000,
            "started_at": T_END,
            "finished_at": T_END,
            "status": "ok",
            "source": "fred",
            "mode": "backfill",
            "rows_added": 0,
            "chunk_cursor": "rates;series=DTB3;through=2020-06-26",
            "message": "series=DTB3; rates_late_rows=0; stale_sessions=0",
        },
    )
    fixture_store.execute("UPDATE rates SET value = 26.0 WHERE observation_date = '2020-06-26'")
    report = health_report(fixture_store, T_END, _settings())
    rate = next(item for item in report.rates.series if item.series == "DTB3")
    # The last run overall is the backfill; the warning reads the last daily run.
    assert rate.run_counts["rows_added"] == 0
    assert rate.run_counts["late_rows"] == 0
    assert rate.stale_sessions == 2  # measured at report time (#3553)
    assert rate.last_daily_late_rows == 1
    assert rate.implausible_rows == 1
    assert any("last daily late rows" in warning for warning in rate.warnings)
    assert any("outside plausible range" in warning for warning in rate.warnings)
    assert report.ok


def test_rates_gap_warns_without_failing_check(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    settings = _settings(rates={"max_stale_sessions": 0})
    report = health_report(fixture_store, T_END, settings)
    rate = next(item for item in report.rates.series if item.series == "DTB3")
    assert rate.longest_gap_sessions > 0
    assert any("longest gap" in warning for warning in rate.warnings)
    assert report.ok


def test_rates_stamp_rule_fails_on_wrong_vintage_stamp(
    loose_store: duckdb.DuckDBPyConnection,
) -> None:
    loose_store.execute(
        "UPDATE rates SET known_at = known_at - INTERVAL '1 hour' "
        "WHERE observation_date = '2020-06-26'"
    )
    assert _only_failure(loose_store, RATE_KNOWN_AT, _settings()).height == 1


def test_rates_unique_rule_fails_on_duplicate_key(
    loose_store: duckdb.DuckDBPyConnection,
) -> None:
    loose_store.execute(
        "INSERT INTO rates SELECT * FROM rates WHERE observation_date = '2020-06-26'"
    )
    assert _only_failure(loose_store, RATE_UNIQUE, _settings()).height == 1


def test_rates_finite_rule_fails_on_nan(
    loose_store: duckdb.DuckDBPyConnection,
) -> None:
    loose_store.execute(
        "UPDATE rates SET value = CAST('NaN' AS DOUBLE) WHERE observation_date = '2020-06-26'"
    )
    assert _only_failure(loose_store, RATE_VALUE_FINITE, _settings()).height == 1


@pytest.mark.parametrize(
    ("assignment", "rule"),
    [
        ("known_at = NULL", KNOWN_AT_NOT_NULL),
        ("known_at = ingested_at + INTERVAL '1 hour'", KNOWN_AT_NOT_AFTER_INGESTED_AT),
        ("source = NULL", SOURCE_NOT_NULL),
        ("provenance = 'unknown'", PROVENANCE_ALLOWED),
    ],
)
def test_rates_are_covered_by_common_column_rules(
    loose_store: duckdb.DuckDBPyConnection, assignment: str, rule: str
) -> None:
    loose_store.execute(f"UPDATE rates SET {assignment} WHERE observation_date = '2020-06-26'")
    report = health_report(loose_store, T_END, _settings())
    assert rule in report.failures
    assert not report.ok


def test_rates_staleness_ignores_an_aborted_runs_message(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    insert_row(
        fixture_store,
        "ingestion_runs",
        {
            "run_id": 9998,
            "started_at": T_END,
            "finished_at": T_END,
            "status": "error",
            "source": "fred",
            "mode": "session",
            "rows_added": 0,
            "chunk_cursor": "rates;series=DTB3;through=",
            "message": "DTB3: latest observation 2020-06-01 is 17 sessions behind "
            "2020-06-26; maximum 3",
        },
    )
    report = health_report(fixture_store, T_END, _settings())
    rate = next(item for item in report.rates.series if item.series == "DTB3")
    # Measured at report time (#3553), not read from the run's frozen message.
    assert rate.stale_sessions == 2


# --- duplicate_dividends (#1613, T186b) ---------------------------------------

DIV_SID = "SEC_DUAL_A"
DIV_EX = date(2020, 3, 16)
DIV_KNOWN = session_close(date(2020, 3, 13))


def _cash(
    conn: duckdb.DuckDBPyConnection,
    action_id: str,
    *,
    sid: str = DIV_SID,
    ex_date: date = DIV_EX,
    amount: float = 0.37,
    known: datetime = DIV_KNOWN,
    cancelled: bool = False,
) -> None:
    insert_row(
        conn,
        "corporate_actions",
        {
            "security_id": sid,
            "action_type": "dividend",
            "ex_date": ex_date,
            "ratio_or_amount": amount,
            "announced_at": None,
            "source_action_id": action_id,
            "cancelled": cancelled,
            "known_at": known,
            "ingested_at": known,
            "source": "alpaca",
            "provenance": "action",
        },
    )


def _review(verdict: str, *, sid: str = DIV_SID, amount: float = 0.37) -> ReviewedGroup:
    return ReviewedGroup(
        security_id=sid,
        ex_date=DIV_EX,
        amount=amount,
        verdict=verdict,  # type: ignore[arg-type]
        retract_source_action_id="dd-b" if verdict == "duplicate" else "",
        ticker="DUAL",
        evidence="test",
    )


def _dividend_check(
    conn: duckdb.DuckDBPyConnection, reviewed: list[ReviewedGroup]
) -> tuple[set[str], pl.DataFrame, HealthReport]:
    report = health_report(conn, T_END, _settings(), reviewed=reviewed)
    check = next(c for c in report.integrity if c.rule == DUPLICATE_DIVIDENDS)
    return _failed(report.integrity), check.violations, report


def test_an_unlisted_equal_pair_fails_naming_the_key_ids_and_known_at(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    later = DIV_KNOWN + timedelta(days=3)
    _cash(fixture_store, "dd-a")
    _cash(fixture_store, "dd-b", known=later)  # another known_at: still one key
    failed, violations, report = _dividend_check(fixture_store, [])
    assert failed == {DUPLICATE_DIVIDENDS}
    assert not report.ok
    assert violations.to_dicts() == [
        {
            "security_id": DIV_SID,
            "ex_date": DIV_EX,
            "amount": 0.37,
            "source_action_id": "dd-a",
            "known_at": DIV_KNOWN,
            "verdict": None,
        },
        {
            "security_id": DIV_SID,
            "ex_date": DIV_EX,
            "amount": 0.37,
            "source_action_id": "dd-b",
            "known_at": later,
            "verdict": None,
        },
    ]


@pytest.mark.parametrize(
    ("verdict", "block"),
    [("distinct", "accepted"), ("unresolved", "unresolved"), ("duplicate", "pending")],
)
def test_a_listed_pair_passes_and_is_shown(
    fixture_store: duckdb.DuckDBPyConnection, verdict: str, block: str
) -> None:
    _cash(fixture_store, "dd-a")
    _cash(fixture_store, "dd-b")
    failed, violations, report = _dividend_check(fixture_store, [_review(verdict)])
    assert failed == set()
    assert violations.is_empty()
    assert report.ok  # the paper shakedown's E.7 reads `health_report(...).ok`
    dividends = report.duplicate_dividends
    shown = {name: getattr(dividends, name) for name in ("accepted", "unresolved", "pending")}
    assert [(g.security_id, g.ex_date) for g in shown.pop(block)] == [(DIV_SID, DIV_EX)]
    assert all(groups == () for groups in shown.values())


def test_a_third_id_on_a_listed_key_fails(fixture_store: duckdb.DuckDBPyConnection) -> None:
    for action_id in ("dd-a", "dd-b", "dd-c"):
        _cash(fixture_store, action_id)
    failed, violations, _ = _dividend_check(fixture_store, [_review("distinct")])
    assert failed == {DUPLICATE_DIVIDENDS}
    assert violations["source_action_id"].to_list() == ["dd-a", "dd-b", "dd-c"]
    assert set(violations["verdict"]) == {"distinct"}


def test_a_cancelled_or_superseded_revision_never_counts(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    later = DIV_KNOWN + timedelta(days=1)
    _cash(fixture_store, "dd-a")
    _cash(fixture_store, "dd-b")
    _cash(fixture_store, "dd-b", known=later, cancelled=True)  # withdrawn
    _cash(fixture_store, "dd-c", amount=0.40)
    _cash(fixture_store, "dd-c", known=later)  # re-stated to the pair's amount ...
    _cash(fixture_store, "dd-c", known=later + timedelta(days=1), amount=0.41)  # ... and away
    failed, _, report = _dividend_check(fixture_store, [])
    assert failed == set()
    assert report.duplicate_dividends.groups == ()
    # Before the withdrawal, at T, the pair is live: the rule reads as of T.
    early = health_report(fixture_store, DIV_KNOWN, _settings(), reviewed=[])
    assert DUPLICATE_DIVIDENDS in early.failures


def test_a_repaired_duplicate_is_neither_shown_nor_failed(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    _cash(fixture_store, "dd-a")  # the kept id; dd-b was deleted by the release
    failed, _, report = _dividend_check(fixture_store, [_review("duplicate")])
    assert failed == set()
    assert report.duplicate_dividends.groups == ()


def test_a_re_sent_retract_id_with_a_noisy_amount_fails(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#2980: dd-b, deleted by the release, comes back with a noisy amount;
    its exact key misses the reviewed one, but beside the kept dd-a it is one
    payment stored twice, so the rule fails on both ids."""
    later = DIV_KNOWN + timedelta(days=2)
    _cash(fixture_store, "dd-a")
    _cash(fixture_store, "dd-b", known=later, amount=0.37 + 1e-12)
    failed, violations, report = _dividend_check(fixture_store, [_review("duplicate")])
    assert failed == {DUPLICATE_DIVIDENDS}
    assert not report.ok
    assert violations.select("amount", "source_action_id", "verdict").to_dicts() == [
        {"amount": 0.37, "source_action_id": "dd-a", "verdict": "duplicate"},
        {"amount": 0.37 + 1e-12, "source_action_id": "dd-b", "verdict": "duplicate"},
    ]
    # Before the re-send is known the store is the repaired one: it passes.
    early = health_report(fixture_store, DIV_KNOWN, _settings(), reviewed=[_review("duplicate")])
    assert DUPLICATE_DIVIDENDS not in early.failures


def test_a_combined_row_beside_its_legs_fails_until_reviewed(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#4098 (RLI 2026-11-30's shape): a combined 3.18 stored beside its legs 3.00 and
    0.18 fails, each row with its own amount, and only from the combined row's
    `known_at`; a reviewed `duplicate` naming the combined id is pending, not a failure."""
    later = DIV_KNOWN + timedelta(days=3)
    _cash(fixture_store, "leg-a", amount=3.0)
    _cash(fixture_store, "leg-b", amount=0.18)
    _cash(fixture_store, "sum-c", amount=3.18, known=later)
    failed, violations, _ = _dividend_check(fixture_store, [])
    assert failed == {DUPLICATE_DIVIDENDS}
    assert violations.select("amount", "source_action_id", "known_at", "verdict").rows() == [
        (3.18, "sum-c", later, None),
        (3.0, "leg-a", DIV_KNOWN, None),
        (0.18, "leg-b", DIV_KNOWN, None),
    ]
    early = health_report(fixture_store, DIV_KNOWN, _settings(), reviewed=[])
    assert DUPLICATE_DIVIDENDS not in early.failures
    review = dataclasses.replace(
        _review("duplicate", amount=3.18), retract_source_action_id="sum-c"
    )
    failed, violations, report = _dividend_check(fixture_store, [review])
    assert failed == set()
    assert [(g.amount, g.group_class) for g in report.duplicate_dividends.pending] == [
        (3.18, "pending")
    ]


def test_the_fixture_store_passes_under_the_packaged_list(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """The default list's keys are absent from the fixture store: not a violation."""
    report = health_report(fixture_store, T_END, _settings())
    assert DUPLICATE_DIVIDENDS not in report.failures
    assert report.duplicate_dividends.groups == ()


def test_a_pending_packaged_key_keeps_health_ok(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """A listed duplicate still in the store (the eight rows `--to` defers)
    keeps `health_report(...).ok`, which the paper shakedown's E.7 reads."""
    [aiv] = [g for g in reviewed_groups() if g.ticker == "AIV" and g.ex_date == date(2020, 2, 13)]
    known = session_close(date(2020, 2, 12))
    _cash(
        fixture_store,
        "kept-id",
        sid=aiv.security_id,
        ex_date=aiv.ex_date,
        amount=aiv.amount,
        known=known,
    )
    _cash(
        fixture_store,
        aiv.retract_source_action_id,
        sid=aiv.security_id,
        ex_date=aiv.ex_date,
        amount=aiv.amount,
        known=known,
    )
    report = health_report(fixture_store, T_END, _settings())
    assert report.ok, report.failures
    assert [g.security_id for g in report.duplicate_dividends.pending] == [aiv.security_id]


def test_new_action_stamp_rules_fail_on_early_rows_and_pass_fixture(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    from tradepartner.health import SPINOFF_KNOWN_AT_FLOOR, SYMBOL_CHANGE_KNOWN_AT

    settings = _settings()
    report = health_report(fixture_store, T_END, settings)
    for rule in (SPINOFF_KNOWN_AT_FLOOR, SYMBOL_CHANGE_KNOWN_AT):
        assert next(check for check in report.integrity if check.rule == rule).passed

    fixture_store.execute(
        "UPDATE corporate_actions SET known_at = TIMESTAMPTZ '2018-12-10 21:00:00+00' "
        "WHERE action_type = 'spinoff'"
    )
    fixture_store.execute(
        "UPDATE symbol_changes SET known_at = TIMESTAMPTZ '2018-11-07 21:00:00+00'"
    )
    report = health_report(fixture_store, T_END, settings)
    for rule in (SPINOFF_KNOWN_AT_FLOOR, SYMBOL_CHANGE_KNOWN_AT):
        assert not next(check for check in report.integrity if check.rule == rule).passed


def test_symbol_change_revision_passes_and_a_mis_stamped_first_row_fails(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#1665 review: a revision is stamped at its `ingested_at`, after the
    identity's first row; only the first row carries the date-only stamp."""
    from tradepartner.health import SYMBOL_CHANGE_KNOWN_AT

    settings = _settings()
    revised = datetime(2018, 11, 13, 21, 5, tzinfo=UTC)
    fixture_store.execute(
        "INSERT INTO symbol_changes SELECT security_id, old_symbol, new_symbol, old_cusip, "
        "'SYNTH-REVISED', process_date, source_action_id, ?, ?, source, provenance "
        "FROM symbol_changes",
        [revised, revised],
    )
    report = health_report(fixture_store, T_END, settings)
    assert next(c for c in report.integrity if c.rule == SYMBOL_CHANGE_KNOWN_AT).passed
    fixture_store.execute(
        "UPDATE symbol_changes SET ingested_at = ingested_at + INTERVAL 1 HOUR WHERE known_at = ?",
        [revised],
    )
    report = health_report(fixture_store, T_END, settings)
    check = next(c for c in report.integrity if c.rule == SYMBOL_CHANGE_KNOWN_AT)
    assert check.violations.height == 1


# --- Borrow status (#1506, T171e) ---------------------------------------------

#: The fixture's three snapshots (`borrow_status.csv`), each a session's
#: 21:00Z, an hour after the close: the `ok` run rows the ingest would have
#: written for them, cursor = the fetch time.
BORROW_SNAPSHOTS = (
    datetime(2020, 6, 26, 21, 0, tzinfo=UTC),
    datetime(2020, 6, 29, 21, 0, tzinfo=UTC),
    datetime(2020, 6, 30, 21, 0, tzinfo=UTC),
)
#: After the third snapshot: every fixture borrow row is known.
T_BORROW = session_close(date(2020, 6, 30)) + timedelta(hours=3)


def _assets_run(
    conn: duckdb.DuckDBPyConnection,
    cursor: datetime,
    *,
    status: str = "ok",
    message: str = "borrow_assets=7; borrow_us_equity=6; borrow_new=1; borrow_changed=2; "
    "borrow_vanished=1; borrow_other_class=1",
    rows: int = 4,
) -> None:
    insert_row(
        conn,
        "ingestion_runs",
        {
            "run_id": f"assets-{cursor.isoformat()}-{status}",
            "started_at": cursor - timedelta(minutes=1),
            "finished_at": cursor + timedelta(minutes=1),
            "status": status,
            "source": "alpaca_assets",
            "mode": "session",
            "rows_added": rows,
            "chunk_cursor": cursor.isoformat(),
            "message": message,
        },
    )


@pytest.fixture
def observed_store(fixture_store: duckdb.DuckDBPyConnection) -> duckdb.DuckDBPyConnection:
    for cursor in BORROW_SNAPSHOTS:
        _assets_run(fixture_store, cursor)
    return fixture_store


def test_borrow_block_counts_on_the_fixture(observed_store: duckdb.DuckDBPyConnection) -> None:
    """Rows, assets, the latest observation and `known_at`, the last run's
    counts, and the shortable and ETB counts among active assets at the
    latest observation (SPLT went hard to borrow, DUALA vanished)."""
    borrow = health_report(observed_store, T_BORROW, _settings()).borrow
    assert (borrow.rows, borrow.assets) == (11, 6)
    assert borrow.latest_observation == BORROW_SNAPSHOTS[-1]
    assert borrow.latest_known_at == BORROW_SNAPSHOTS[-1]
    assert (borrow.shortable, borrow.easy_to_borrow) == (5, 4)
    assert borrow.last_run_status == "ok"
    assert borrow.run_counts == {
        "assets": 7,
        "us_equity": 6,
        "new": 1,
        "changed": 2,
        "vanished": 1,
        "other_class": 1,
        "rows_added": 4,
    }
    assert borrow.stale_sessions == 0


def test_borrow_block_reads_the_observation_from_the_run_cursor(
    observed_store: duckdb.DuckDBPyConnection,
) -> None:
    """A quiet day writes no row but an `ok` run: the latest observation is
    that run's cursor, later than the table's latest `known_at`; a failed run
    is never an observation, though it is the last run."""
    quiet = datetime(2020, 7, 1, 21, 0, tzinfo=UTC)
    _assets_run(observed_store, quiet, message="borrow_new=0", rows=0)
    _assets_run(
        observed_store,
        datetime(2020, 7, 2, 21, 0, tzinfo=UTC),
        status="failed",
        message="RuntimeError: assets 503",
        rows=0,
    )
    t = session_close(date(2020, 7, 2)) + timedelta(hours=3)
    borrow = health_report(observed_store, t, _settings()).borrow
    assert borrow.latest_observation == quiet
    assert borrow.latest_known_at == BORROW_SNAPSHOTS[-1]
    assert (borrow.shortable, borrow.easy_to_borrow) == (5, 4)
    assert borrow.last_run_status == "failed"
    assert borrow.run_counts == {"rows_added": 0}


def test_borrow_block_counts_only_rows_and_runs_known_at_t(
    observed_store: duckdb.DuckDBPyConnection,
) -> None:
    """At the close of 2020-06-29, before that day's snapshot, the block is
    the 06-26 snapshot's: five rows, all easy to borrow."""
    borrow = health_report(observed_store, session_close(date(2020, 6, 29)), _settings()).borrow
    assert (borrow.rows, borrow.assets) == (5, 5)
    assert borrow.latest_observation == BORROW_SNAPSHOTS[0]
    assert (borrow.shortable, borrow.easy_to_borrow) == (5, 5)


@pytest.mark.parametrize(
    ("last_session", "stale", "warned"),
    [
        (date(2020, 7, 2), 2, False),  # max_stale_sessions sessions after: no warning
        (date(2020, 7, 6), 3, True),  # one more (2020-07-03 was a holiday)
    ],
)
def test_borrow_stale_warning_after_max_stale_sessions(
    observed_store: duckdb.DuckDBPyConnection, last_session: date, stale: int, warned: bool
) -> None:
    settings = _settings(borrow={"enabled": True})
    assert settings.borrow.max_stale_sessions == 2
    t = session_close(last_session) + timedelta(hours=3)
    report = health_report(observed_store, t, settings)
    assert report.borrow.stale_sessions == stale
    assert any("sessions old; maximum 2" in w for w in report.borrow.warnings) is warned
    assert report.ok  # a warning, never a failure


def test_borrow_stale_threshold_comes_from_config(
    observed_store: duckdb.DuckDBPyConnection,
) -> None:
    t = session_close(date(2020, 7, 6)) + timedelta(hours=3)
    settings = _settings(borrow={"enabled": True, "max_stale_sessions": 3})
    assert health_report(observed_store, t, settings).borrow.warnings == ()


def test_borrow_switch_warning(
    fixture_store: duckdb.DuckDBPyConnection, observed_store: duckdb.DuckDBPyConnection
) -> None:
    off = health_report(observed_store, T_BORROW, _settings()).borrow
    assert off.enabled is False
    assert any("borrow.enabled is off" in w for w in off.warnings)
    on = health_report(observed_store, T_BORROW, _settings(borrow={"enabled": True})).borrow
    assert on.warnings == ()


def test_borrow_with_the_switch_on_and_no_observation_warns(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    borrow = health_report(fixture_store, T_BORROW, _settings(borrow={"enabled": True})).borrow
    assert borrow.latest_observation is None
    assert (borrow.shortable, borrow.easy_to_borrow, borrow.stale_sessions) == (None, None, None)
    assert borrow.warnings == ("no borrow snapshot observed",)


def test_borrow_check_passes_on_the_fixture(observed_store: duckdb.DuckDBPyConnection) -> None:
    report = health_report(observed_store, T_BORROW, _settings())
    assert report.ok, report.failures
    assert next(c for c in report.integrity if c.rule == BORROW_STATUS_UNIQUE).passed


def test_borrow_check_fails_on_a_bar_provenance_row(
    loose_store: duckdb.DuckDBPyConnection,
) -> None:
    """`provenance = snapshot` on every row: the common rule names the table."""
    loose_store.execute(
        "UPDATE borrow_status SET provenance = 'bar' "
        "WHERE symbol = 'BNDX' AND known_at = '2020-06-26 21:00:00+00'"
    )
    violations = _only_failure(loose_store, PROVENANCE_ALLOWED, _settings())
    assert violations.rows(named=True) == [
        {"table": "borrow_status", "provenance": "bar", "rows": 1}
    ]


def test_borrow_check_fails_on_a_duplicate_asset_and_known_at(
    loose_store: duckdb.DuckDBPyConnection,
) -> None:
    loose_store.execute(
        "INSERT INTO borrow_status SELECT * FROM borrow_status "
        "WHERE symbol = 'SPLT' AND NOT easy_to_borrow"
    )
    violations = _only_failure(loose_store, BORROW_STATUS_UNIQUE, _settings())
    assert violations.rows() == [
        ("b0rr0w00-0000-4b0d-8000-000000000002", datetime(2020, 6, 29, 21, 0, tzinfo=UTC), 2)
    ]


# --- the index answer key in the coverage block (#1682, T189b) -----------------------


def _key(*intervals: IndexInterval, through: date = date(2026, 8, 18)) -> IndexMembers:
    return IndexMembers(
        source="test",
        commit="f" * 40,
        through=through,
        derived=date(2026, 10, 14),
        intervals=intervals,
    )


#: FRST a member on 2019-12-31 and excluded (stale shares) on 2020-06-30; PRE9
#: excluded (not listed); NOPE carried by no listing row; LATE not in the
#: index on either sample session.
_KEY = _key(
    IndexInterval("FRST", date(2010, 1, 4), None),
    IndexInterval("PRE9", date(2010, 1, 4), None),
    IndexInterval("NOPE", date(2010, 1, 4), None),
    IndexInterval("LATE", date(2020, 7, 1), None),
)


def _index(block: CoverageReference) -> IndexMembersCheck:
    assert block.index_members is not None
    return block.index_members


def test_the_index_block_counts_hits_by_security_and_names_each_miss(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    index = _index(coverage_reference(fixture_store, T_END, _coverage_settings(), _KEY))
    assert (index.commit, index.through, index.error) == ("f" * 40, date(2026, 8, 18), None)
    assert index.samples.to_dicts() == [
        {
            "session": S_2019,
            "beyond_key": False,
            "members": 3,
            "hits": 1,
            "misses": 2,
            "unresolved": 1,
            "hit_share": 1 / 3,
        },
        {
            "session": S_2020,
            "beyond_key": False,
            "members": 3,
            "hits": 0,
            "misses": 3,
            "unresolved": 1,
            "hit_share": 0.0,
        },
    ]
    assert index.hits.to_dicts() == [
        {"session": S_2019, "ticker": "FRST", "security_id": "SEC_FACTS_RESTATED"}
    ]
    misses = {(r["session"], r["ticker"]): r for r in index.misses.to_dicts()}
    assert misses[(S_2019, "PRE9")]["security_id"] == "SEC_STATIC_PRE2019"
    assert misses[(S_2019, "PRE9")]["bucket"] == "exchange:not_listed"
    assert misses[(S_2019, "NOPE")]["bucket"] == "unresolved"
    assert misses[(S_2019, "NOPE")]["security_id"] is None
    assert misses[(S_2020, "FRST")]["bucket"] == "shares:stale_shares"
    assert (S_2019, "LATE") not in misses and (S_2020, "LATE") not in misses
    assert index.worst == 3
    assert index.verdict == "3 max missing per session (report-only)"


def test_sessions_after_the_keys_last_row_are_beyond_the_key_and_count_nothing(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    key = _key(*_KEY.intervals, through=date(2020, 1, 31))
    index = _index(coverage_reference(fixture_store, T_END, _coverage_settings(), key))
    rows = index.samples.to_dicts()
    assert [r["beyond_key"] for r in rows] == [False, True]
    assert rows[1] | {"session": None} == {
        "session": None,
        "beyond_key": True,
        "members": 0,
        "hits": 0,
        "misses": 0,
        "unresolved": 0,
        "hit_share": None,
    }
    assert set(index.misses["session"].to_list()) == {S_2019}
    assert index.worst == 2


def test_a_set_threshold_never_passes_a_key_that_checked_nothing(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    stale = _key(*_KEY.intervals, through=date(2019, 6, 28))
    report = health_report(
        fixture_store, T_END, _coverage_settings(index_max_missing=100), index_key=stale
    )
    assert report.coverage_reference is not None
    index = _index(report.coverage_reference)
    assert index.samples["beyond_key"].to_list() == [True, True]
    assert not index.checked
    assert index.verdict == "nothing checked: fail"
    assert report.failures == (INDEX_MEMBERS_MISSING,)
    unset = _index(coverage_reference(fixture_store, T_END, _coverage_settings(), stale))
    assert (unset.failed, unset.verdict) == (False, "nothing checked")


def test_index_members_missing_fails_only_while_the_threshold_is_set_and_exceeded(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    unset = health_report(
        fixture_store, T_END, _coverage_settings(), with_coverage_reference=True, index_key=_KEY
    )
    assert INDEX_MEMBERS_MISSING not in unset.failures
    assert unset.ok
    # Setting the threshold computes the block on every run, unasked.
    tight = health_report(
        fixture_store, T_END, _coverage_settings(index_max_missing=2), index_key=_KEY
    )
    assert tight.coverage_reference is not None
    assert tight.failures == (INDEX_MEMBERS_MISSING,)
    assert _index(tight.coverage_reference).verdict == "3 max missing per session: fail (max 2)"
    loose = health_report(
        fixture_store, T_END, _coverage_settings(index_max_missing=3), index_key=_KEY
    )
    assert loose.ok, loose.failures
    assert loose.coverage_reference is not None
    assert _index(loose.coverage_reference).verdict == "3 max missing per session: pass (max 3)"
    assert INDEX_MEMBERS_MISSING not in INTEGRITY_RULES


@pytest.mark.parametrize(
    ("error", "why"),
    [
        (FileNotFoundError("index_members"), "file absent"),
        (IndexMembersError("header None"), "IndexMembersError: header None"),
        (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"), "UnicodeDecodeError: "),
        (PermissionError("denied"), "PermissionError: denied"),
    ],
)
def test_an_unloadable_key_is_reported_and_fails_only_under_a_threshold(
    fixture_store: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    why: str,
) -> None:
    def broken() -> IndexMembers:
        raise error

    monkeypatch.setattr(health, "load_index_members", broken)
    report = health_report(fixture_store, T_END, _coverage_settings(), with_coverage_reference=True)
    assert report.coverage_reference is not None
    index = _index(report.coverage_reference)
    assert index.commit is None and index.error is not None
    assert index.error.startswith(why)
    assert index.samples.is_empty() and not index.checked
    assert index.verdict == f"key unavailable ({index.error}): report-only"
    assert report.ok
    gated = health_report(fixture_store, T_END, _coverage_settings(index_max_missing=0))
    assert gated.failures == (INDEX_MEMBERS_MISSING,)


def test_the_packaged_key_is_the_default(fixture_store: duckdb.DuckDBPyConnection) -> None:
    index = _index(coverage_reference(fixture_store, T_END, _coverage_settings()))
    assert index.commit == "a2430f2af0c79ddf0748e91de11bdeb1616ab5a7"
    assert index.through == date(2026, 8, 18)
    assert index.samples["members"].to_list() == [505, 505]


def test_with_index_members_off_the_key_is_not_read(
    fixture_store: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse() -> IndexMembers:
        raise AssertionError("the key was read")

    monkeypatch.setattr(health, "load_index_members", refuse)
    block = coverage_reference(fixture_store, T_END, _coverage_settings(index_members=False))
    assert block.index_members is None


def test_the_index_block_reads_only_rows_known_at_t(
    fixture_store: duckdb.DuckDBPyConnection, truncated: TruncatedStore
) -> None:
    settings = _coverage_settings()
    for t in (T_END, datetime(2020, 1, 15, 14, 0, tzinfo=UTC), session_close(S_2019)):
        full = _index(coverage_reference(fixture_store, t, settings, _KEY))
        cut = _index(coverage_reference(truncated.at(t), t, settings, _KEY))
        assert full.samples.equals(cut.samples), t
        assert full.hits.equals(cut.hits), t
        assert full.misses.equals(cut.misses), t


# --- OpenFIGI types in the health report (#1713, T189c) -----------------------------


def _figi(
    sid: str,
    ticker: str,
    security_type: str,
    *,
    security_type2: str | None = None,
    mapped: bool = True,
    known: datetime = datetime(2020, 6, 29, 21, 0, tzinfo=UTC),
) -> dict[str, Any]:
    """One `openfigi_types` row, the columns the block reads (a mapped row's
    FIGI fields set, an unmapped row's blank, as the ingest writes them)."""
    return {
        "security_id": sid,
        "ticker": ticker,
        "figi": "" if not mapped else "BBG1",
        "composite_figi": "" if not mapped else "BBG1",
        "share_class_figi": "" if not mapped else "BBG2",
        "security_type": security_type,
        "security_type2": security_type if security_type2 is None else security_type2,
        "market_sector": "" if not mapped else "Equity",
        "name": "" if not mapped else ticker,
        "exch_code": "" if not mapped else "US",
        "mapped": mapped,
        "known_at": known,
        "ingested_at": known,
        "provenance": "openfigi",
        "source": "openfigi",
    }


def _add_figi(conn: duckdb.DuckDBPyConnection, *rows: dict[str, Any]) -> None:
    for row in rows:
        insert_row(conn, "openfigi_types", row)


def test_figi_types_block_names_disagreements_both_ways_and_the_unmapped(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    _add_figi(
        fixture_store,
        _figi("SEC_FACTS_RESTATED", "FRST", "Medium Term Note"),
        _figi("SEC_UNCLASSIFIABLE", "UNCX", "Common Stock"),
        _figi("SEC_DUAL_A", "DUALA", "Common Stock"),
        _figi("SEC_MTUM", "MTUM", "Common Stock"),
        _figi("SEC_STATIC_PRE2019", "PRE9", "", mapped=False),
    )
    block = health_report(fixture_store, T_END, _settings()).figi_types
    assert (block.observations, block.disagreements, block.unmapped) == (5, 2, 1)
    rows = {row["security_id"]: row for row in block.rows.to_dicts()}
    ours_common = rows["SEC_FACTS_RESTATED"]
    assert (ours_common["ours"], ours_common["figi_type"]) == ("common", "Medium Term Note")
    assert (ours_common["ticker"], ours_common["class_title"]) == ("FRST", "Common Stock")
    figi_common = rows["SEC_UNCLASSIFIABLE"]
    assert (figi_common["ours"], figi_common["figi_type"]) == ("unclassifiable", "Common Stock")
    # A `common` name OpenFIGI also calls common, and an etf (outside the
    # spec's converse), agree.
    assert set(rows) == {"SEC_FACTS_RESTATED", "SEC_UNCLASSIFIABLE"}
    assert block.worst == 3
    assert block.verdict == "2 disagreements, 1 unmapped (report-only)"


def test_the_figi_block_names_a_depositary_class_openfigi_calls_common(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """The converse's other arm: ours `depositary` on a class OpenFIGI calls
    `Common Stock` (`SEC_DUAL_A` reclassified in a later row)."""
    insert_row(
        fixture_store,
        "classifications",
        {
            "security_id": "SEC_DUAL_A",
            "sic": 7372,
            "security_type": "depositary",
            "rule": "test",
            "known_at": datetime(2020, 1, 2, 21, 0, tzinfo=UTC),
            "ingested_at": datetime(2020, 1, 2, 21, 0, tzinfo=UTC),
            "source": "test",
            "provenance": "filing",
        },
    )
    _add_figi(fixture_store, _figi("SEC_DUAL_A", "DUALA", "Common Stock"))
    block = figi_types(fixture_store, T_END, _settings())
    assert block.rows.to_dicts() == [
        {
            "security_id": "SEC_DUAL_A",
            "ticker": "DUALA",
            "class_title": "Class A Common Stock",
            "ours": "depositary",
            "figi_type": "Common Stock",
            "known_at": datetime(2020, 6, 29, 21, 0, tzinfo=UTC),
        }
    ]


def test_the_figi_block_ignores_a_name_not_live_at_t(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """The ingest maps live names alone, so a delisted line's last row (here
    unmapped) never weighs on the block or the gate (`SEC_25NSE`, a Form 25
    close in 2018)."""
    _add_figi(
        fixture_store,
        _figi("SEC_25NSE", "NSEX", "Medium Term Note"),
        _figi(
            "SEC_25NSE",
            "NSEX",
            "",
            mapped=False,
            known=datetime(2020, 6, 1, 20, 0, tzinfo=UTC),
        ),
    )
    block = figi_types(fixture_store, T_END, _settings())
    assert (block.observations, block.disagreements, block.unmapped) == (0, 0, 0)
    assert block.rows.is_empty()


def test_figi_types_disagreements_fails_only_while_the_threshold_is_set(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    _add_figi(
        fixture_store,
        _figi("SEC_FACTS_RESTATED", "FRST", "Medium Term Note"),
        _figi("SEC_STATIC_PRE2019", "PRE9", "", mapped=False),
    )
    unset = health_report(fixture_store, T_END, _settings())
    assert FIGI_TYPES_DISAGREEMENTS not in unset.failures
    assert unset.ok
    tight = health_report(fixture_store, T_END, _settings(openfigi={"max_disagreements": 1}))
    assert tight.failures == (FIGI_TYPES_DISAGREEMENTS,)
    assert tight.figi_types.verdict == "1 disagreements, 1 unmapped: fail (max 1)"
    loose = health_report(fixture_store, T_END, _settings(openfigi={"max_disagreements": 2}))
    assert loose.ok, loose.failures
    assert loose.figi_types.verdict == "1 disagreements, 1 unmapped: pass (max 2)"
    assert FIGI_TYPES_DISAGREEMENTS not in INTEGRITY_RULES


def test_a_set_threshold_never_passes_a_figi_block_that_checked_nothing(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    report = health_report(fixture_store, T_END, _settings(openfigi={"max_disagreements": 0}))
    assert not report.figi_types.checked
    assert report.figi_types.verdict == "nothing checked: fail"
    assert report.failures == (FIGI_TYPES_DISAGREEMENTS,)
    unset = health_report(fixture_store, T_END, _settings())
    assert (unset.figi_types.failed, unset.figi_types.verdict) == (False, "nothing checked")


def test_the_figi_block_reads_the_latest_observation_known_at_t(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    _add_figi(
        fixture_store,
        _figi(
            "SEC_FACTS_RESTATED",
            "FRST",
            "Common Stock",
            known=datetime(2020, 1, 15, 14, 0, tzinfo=UTC),
        ),
        _figi(
            "SEC_FACTS_RESTATED",
            "FRST",
            "Medium Term Note",
            known=datetime(2020, 5, 1, 21, 0, tzinfo=UTC),
        ),
    )
    settings = _settings()
    store = TruncatedStore(fixture_store)
    try:
        for t in (T_END, datetime(2020, 3, 1, 15, 0, tzinfo=UTC)):
            full = figi_types(fixture_store, t, settings)
            cut = figi_types(store.at(t), t, settings)
            assert full.rows.equals(cut.rows), t
            assert (full.observations, full.unmapped) == (cut.observations, cut.unmapped), t
    finally:
        store.close()
    # Before the second row is known the two agree; after, the later type alone.
    early = datetime(2020, 3, 1, 15, 0, tzinfo=UTC)
    assert figi_types(fixture_store, early, settings).rows.is_empty()
    assert figi_types(fixture_store, T_END, settings).rows["figi_type"].to_list() == [
        "Medium Term Note"
    ]


# --- successor chains (#821, plan T187c) ------------------------------------


CHAIN_IDS = ("0001000010", "0001000011")


def test_empty_successor_chain_table_passes_review_rule(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    assert _chain_rule(fixture_store, CHAIN_NOT_REVIEWED) == []


def test_missing_successor_chain_table_fails_closed(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    fixture_store.execute("DROP TABLE successor_chains")
    assert "missing table" in _chain_rule(fixture_store, CHAIN_NOT_REVIEWED)[0]["predecessor_id"]


def test_unlisted_successor_chain_fails_and_names_row(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    report = health_report(chain_fixture_store, T_END, _settings())
    assert CHAIN_NOT_REVIEWED in report.failures
    rows = next(c.violations.to_dicts() for c in report.integrity if c.rule == CHAIN_NOT_REVIEWED)
    assert any(
        row["predecessor_id"] == CHAIN_IDS[0] and row["successor_id"] == CHAIN_IDS[1]
        for row in rows
    )


def test_listed_successor_chain_passes_review_rule(
    chain_fixture_store: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.store import successor_reviews

    rows = health.successor_chains(chain_fixture_store, T_END, _settings()).frame.to_dicts()
    reviewed = "predecessor_id,successor_id,effective_session,reason,issue\n" + "".join(
        f"{row['predecessor_id']},{row['successor_id']},{row['handover']},fixture,#3142\n"
        for row in rows
    )
    monkeypatch.setattr(
        health, "reviewed_chains", lambda: successor_reviews.parse_reviews(reviewed)
    )
    assert _chain_rule(chain_fixture_store, CHAIN_NOT_REVIEWED) == []


def test_malformed_successor_allowlist_fails_closed(
    fixture_store: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.store import successor_reviews

    monkeypatch.setattr(
        health, "reviewed_chains", lambda: successor_reviews.parse_reviews("wrong,header\n")
    )
    with pytest.raises(ValueError, match=r"successor_reviews\.csv"):
        health_report(fixture_store, T_END, _settings())


def _live_chain(
    predecessor: str,
    successor: str,
    *,
    known_at: datetime = T_END,
    ingested_at: datetime | None = None,
) -> dict[str, Any]:
    """A `successor_chains` row the way an ingest writes it: `edgar`/`filing`,
    unretracted, known at `known_at` and ingested at `ingested_at` (default
    `known_at`)."""
    return {
        "predecessor_id": predecessor,
        "successor_id": successor,
        "evidence_accession": f"{successor}-24-900001",
        "evidence_form": "8-K12B",
        "known_at": known_at,
        "ingested_at": ingested_at if ingested_at is not None else known_at,
        "source": "edgar",
        "provenance": "filing",
        "retracted": False,
    }


def _chain_rule(
    conn: duckdb.DuckDBPyConnection, rule: str, t: datetime = T_END
) -> list[dict[str, Any]]:
    report = health_report(conn, t, _settings())
    [check] = [c for c in report.integrity if c.rule == rule]
    return check.violations.to_dicts()


def test_the_fixture_chains_pass_the_five_rules(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#821, T187c: the three fixture chains pass every chain rule, and a
    price break is a warning, never a failure."""
    report = health_report(chain_fixture_store, T_END, _settings())
    failed = _failed(report.integrity)
    for rule in (
        CHAIN_IDS_DISTINCT_CIKS,
        CHAIN_KNOWN_AT_LE_INGESTED_AT,
        CHAIN_KNOWN_AT_GE_SUCCESSOR_ROWS,
        CHAIN_SUCCESSOR_LISTED_UNDER_PREDECESSOR_TICKER,
        CHAIN_PREDECESSOR_NO_BAR_AFTER_HANDOVER,
    ):
        assert rule not in failed
    assert CHAIN_PRICE_BREAK not in failed


def test_the_successor_chains_block_lists_each_chain_handover_and_ratio(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#821, T187c: each live chain carries its hand-over day (the successor's
    first listing row's `valid_from`) and the close ratio across it from the
    stored bars. Hand-computed from the fixture: 19.33/15.41 = 1.2544 for the
    1:1 pair (the only break), 19.65/20.52 = 0.9576 and 19.27/19.87 = 0.9698
    for the other two."""
    block = health_report(chain_fixture_store, T_END, _settings()).successor_chains
    rows = {r["successor_id"]: r for r in block.frame.iter_rows(named=True)}
    assert block.count == 3
    assert rows["0001000011"]["handover"] == date(2020, 2, 4)
    assert rows["0001000011"]["ratio"] == pytest.approx(19.33 / 15.41)
    assert rows["0001000013"]["ratio"] == pytest.approx(19.65 / 20.52)
    assert rows["0001000015"]["ratio"] == pytest.approx(19.27 / 19.87)
    assert block.breaks == ("0001000011",)


def test_the_chain_price_break_ratio_follows_the_threshold(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#821, T187c: the warning fires above `master.chain_max_price_ratio` or
    below its inverse. At 1.20 the 1:1 pair's 1.2544 breaks; at 1.30 none
    does; neither is ever a failure."""
    tight = health_report(
        chain_fixture_store, T_END, _settings(master={"chain_max_price_ratio": 1.20})
    )
    assert tight.successor_chains.breaks == ("0001000011",)
    assert CHAIN_PRICE_BREAK not in _failed(tight.integrity)
    loose = health_report(
        chain_fixture_store, T_END, _settings(master={"chain_max_price_ratio": 1.30})
    )
    assert loose.successor_chains.breaks == ()


def test_the_successor_chains_block_lists_predecessor_facts_after_the_handover(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#821, T187c: the subsidiary case -- a predecessor share fact dated after
    the successor's first listing row is listed under the chain."""
    insert_row(
        chain_fixture_store,
        "facts",
        {
            "security_id": "0001000010",
            "fact_name": "shares_outstanding",
            "as_of_date": date(2020, 3, 2),
            "value": 4.2e8,
            "known_at": session_close(date(2020, 3, 2)),
            "ingested_at": session_close(date(2020, 3, 2)),
            "source": "edgar",
            "provenance": "filing",
        },
    )
    block = health_report(chain_fixture_store, T_END, _settings()).successor_chains
    assert block.predecessor_facts.to_dicts() == [
        {
            "predecessor_id": "0001000010",
            "fact_name": "shares_outstanding",
            "as_of_date": date(2020, 3, 2),
            "value": 4.2e8,
        }
    ]


def test_chain_ids_distinct_ciks_fails_on_a_self_chain(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#821, T187c: the two ids naming one CIK fails the rule with both ids."""
    insert_row(chain_fixture_store, "successor_chains", _live_chain("0001000099", "0001000099"))
    violations = _chain_rule(chain_fixture_store, CHAIN_IDS_DISTINCT_CIKS)
    assert [(v["predecessor_id"], v["successor_id"]) for v in violations] == [
        ("0001000099", "0001000099")
    ]


def test_chain_known_at_le_ingested_at_fails_on_a_future_stamp(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#821, T187c: `known_at` after `ingested_at` fails the rule with the
    ids. The schema's own CHECK blocks it, so inject into an unconstrained
    copy (the shape a store built by other code could have)."""
    loose = _unconstrained(chain_fixture_store)
    try:
        insert_row(
            loose,
            "successor_chains",
            _live_chain(
                "0001000098", "0001000097", known_at=T_END, ingested_at=T_END - timedelta(days=1)
            ),
        )
        violations = _chain_rule(loose, CHAIN_KNOWN_AT_LE_INGESTED_AT)
    finally:
        loose.close()
    assert [(v["predecessor_id"], v["successor_id"]) for v in violations] == [
        ("0001000098", "0001000097")
    ]


def test_chain_known_at_ge_successor_rows_fails_on_a_lagging_stamp(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#821, T187c: a chain stamp before the successor's `securities` row and
    first listing row (both 2020-02-07) fails, naming the pair. The row is
    ingested at `T_END`, so it supersedes the fixture's live row."""
    insert_row(
        chain_fixture_store,
        "successor_chains",
        _live_chain(
            CHAIN_IDS[0],
            CHAIN_IDS[1],
            known_at=datetime(2020, 1, 1, 20, 30, tzinfo=UTC),
            ingested_at=T_END,
        ),
    )
    violations = _chain_rule(chain_fixture_store, CHAIN_KNOWN_AT_GE_SUCCESSOR_ROWS)
    assert {(v["predecessor_id"], v["successor_id"]) for v in violations} == {CHAIN_IDS}
    assert {v["detail"] for v in violations} == {
        "known_at 2020-01-01T20:30:00+00:00 < successor securities 2020-02-07T20:30:00+00:00",
        "known_at 2020-01-01T20:30:00+00:00 < successor listing 2020-02-07T20:30:00+00:00",
    }


def test_chain_successor_listed_under_predecessor_ticker_fails(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#821, T187c: a successor not listed under the predecessor's ticker and
    exchange fails, naming the pair. 0001000013 is listed CHNE, not CHNA."""
    insert_row(chain_fixture_store, "successor_chains", _live_chain(CHAIN_IDS[0], "0001000013"))
    violations = _chain_rule(chain_fixture_store, CHAIN_SUCCESSOR_LISTED_UNDER_PREDECESSOR_TICKER)
    assert {(v["predecessor_id"], v["successor_id"]) for v in violations} == {
        (CHAIN_IDS[0], "0001000013")
    }


def test_chain_predecessor_no_bar_after_handover_fails_on_a_later_bar(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#821, T187c: a predecessor bar on or after the successor's first bar
    (2020-02-04) fails, naming the pair."""
    insert_row(chain_fixture_store, "prices_daily", _bar("0001000010", date(2020, 2, 5)))
    violations = _chain_rule(chain_fixture_store, CHAIN_PREDECESSOR_NO_BAR_AFTER_HANDOVER)
    assert {(v["predecessor_id"], v["successor_id"]) for v in violations} == {CHAIN_IDS}


def test_chain_candidates_from_message_parses_the_run_row() -> None:
    """#821, T187c: the run-row clause `none` or `N: id, id` parses to the
    successor ids, and an absent clause parses to none."""
    assert chain_candidates_from_message("chains_written: 0; chain_candidates: none") == ()
    assert chain_candidates_from_message("x; chain_candidates: 2: 0001000011, 0001000013; y") == (
        "0001000011",
        "0001000013",
    )
    assert chain_candidates_from_message(None) == ()
    assert chain_candidates_from_message("chains_written: 0") == ()


def test_the_chain_block_and_rules_read_raw_rows(
    chain_fixture_store: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#821, T187c, quant audit of PR #1913: T187b re-keys `prices_as_of` and
    `facts_as_of` by chain, so the block and the rules must read the raw rows
    directly (never through those reads), or a predecessor's last close and
    its post-hand-over facts vanish. A predecessor bar and a fact dated after
    the hand-over stay visible even with the chained reads removed."""

    def chained(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the chain block must not read through the chained reads")

    monkeypatch.setattr(health, "prices_as_of", chained)
    monkeypatch.setattr(health, "facts_as_of", chained, raising=False)
    insert_row(
        chain_fixture_store,
        "facts",
        {
            "security_id": "0001000010",
            "fact_name": "shares_outstanding",
            "as_of_date": date(2020, 3, 2),
            "value": 4.2e8,
            "known_at": session_close(date(2020, 3, 2)),
            "ingested_at": session_close(date(2020, 3, 2)),
            "source": "edgar",
            "provenance": "filing",
        },
    )
    block = health.successor_chains(chain_fixture_store, T_END, _settings())
    rows = {row["successor_id"]: row for row in block.frame.iter_rows(named=True)}
    assert rows["0001000011"]["ratio"] == pytest.approx(19.33 / 15.41)
    assert block.predecessor_facts["value"].to_list() == [4.2e8]
    insert_row(chain_fixture_store, "prices_daily", _bar("0001000010", date(2020, 2, 5)))
    rules = health._chain_rule_rows(chain_fixture_store, T_END)
    [violation] = rules[CHAIN_PREDECESSOR_NO_BAR_AFTER_HANDOVER].to_dicts()
    assert (violation["predecessor_id"], violation["successor_id"]) == ("0001000010", "0001000011")


def test_chain_known_at_ge_successor_rows_uses_the_derived_listing_row(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#821, T187c, quant audit of PR #1913: the rule compares the row
    `build_chains` stamps from -- the successor's earliest-known listing row
    naming the predecessor's ticker -- not the earliest-`valid_from` row of any
    ticker. A CHNZ row dated earlier but known after the chain (2020-05-01)
    must not fail the rule for the 1:1 pair."""
    insert_row(
        chain_fixture_store,
        "listings",
        {
            "security_id": "0001000011",
            "ticker": "CHNZ",
            "exchange": "NYSE",
            "class_title": None,
            "valid_from": date(2020, 1, 2),
            "known_at": datetime(2020, 5, 1, 20, 30, tzinfo=UTC),
            "ingested_at": datetime(2020, 5, 1, 20, 30, tzinfo=UTC),
            "source": "edgar",
            "provenance": "filing",
        },
    )
    assert _chain_rule(chain_fixture_store, CHAIN_KNOWN_AT_GE_SUCCESSOR_ROWS) == []


def test_chain_known_at_ge_successor_rows_fails_when_the_derived_row_is_later(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#821, T187c, quant audit of PR #1913: a later revision of the matching
    CHNA/NYSE row (known 2020-03-01, after the chain's 2020-02-07) fails the
    rule, naming the pair."""
    insert_row(
        chain_fixture_store,
        "listings",
        {
            "security_id": "0001000011",
            "ticker": "CHNA",
            "exchange": "NYSE",
            "class_title": None,
            "valid_from": date(2020, 2, 4),
            "known_at": datetime(2020, 3, 1, 20, 30, tzinfo=UTC),
            "ingested_at": datetime(2020, 3, 1, 20, 30, tzinfo=UTC),
            "source": "edgar",
            "provenance": "filing",
        },
    )
    violations = _chain_rule(chain_fixture_store, CHAIN_KNOWN_AT_GE_SUCCESSOR_ROWS)
    assert {(v["predecessor_id"], v["successor_id"]) for v in violations} == {CHAIN_IDS}


# --- Mergers (#1762, T248e) ------------------------------------------------

_MERGER_RULES = (
    "mergers_known_at_from_process_date",
    "mergers_rates_match_kind",
    "mergers_acquirer",
    "mergers_unique",
)
CASH_MERGER = "fixture-merger-cash-1"
STOCK_MERGER = "fixture-merger-stock-1"


def _merger_copy(
    conn: duckdb.DuckDBPyConnection, action_id: str, replace: str, params: list[Any] | None = None
) -> None:
    """Insert a copy of the merger `action_id` with `replace` (a DuckDB
    `REPLACE` list) applied."""
    conn.execute(
        f"INSERT INTO mergers SELECT * REPLACE ({replace}) FROM mergers "
        "WHERE source_action_id = ? ORDER BY known_at LIMIT 1",
        [*(params or []), action_id],
    )


def _merger_failed(report: HealthReport) -> set[str]:
    return _failed(report.integrity) & set(_MERGER_RULES)


def test_merger_rules_are_integrity_rules_and_pass_on_the_fixture(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    assert set(_MERGER_RULES) <= set(INTEGRITY_RULES)
    report = health_report(fixture_store, T_END, settings)
    assert report.ok, report.failures
    assert _merger_failed(report) == set()


def test_a_merger_first_row_with_the_wrong_stamp_fails(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    loose_store.execute(
        "UPDATE mergers SET known_at = TIMESTAMPTZ '2018-07-25 20:00:00+00', "
        "ingested_at = TIMESTAMPTZ '2018-07-26 20:10:00+00' WHERE source_action_id = ?",
        [CASH_MERGER],
    )
    report = health_report(loose_store, T_END, settings)
    assert _merger_failed(report) == {"mergers_known_at_from_process_date"}
    assert not report.ok


def test_a_legitimate_merger_revision_passes_and_a_mis_stamped_one_fails(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    revised = datetime(2018, 8, 2, 21, 5, tzinfo=UTC)
    _merger_copy(
        fixture_store,
        CASH_MERGER,
        "? AS known_at, ? AS ingested_at, 63.0 AS cash_per_share",
        [revised, revised],
    )
    report = health_report(fixture_store, T_END, settings)
    assert report.ok, report.failures
    # A revision stamped before its own ingest, and one not after the row before.
    fixture_store.execute(
        "UPDATE mergers SET ingested_at = ingested_at + INTERVAL 1 HOUR WHERE known_at = ?",
        [revised],
    )
    report = health_report(fixture_store, T_END, settings)
    assert _merger_failed(report) == {"mergers_known_at_from_process_date"}


def test_a_merger_revision_stamped_before_the_first_row_fails(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    early = datetime(2018, 7, 26, 19, 0, tzinfo=UTC)
    _merger_copy(
        loose_store,
        CASH_MERGER,
        "? AS known_at, ? AS ingested_at, 63.0 AS cash_per_share",
        [early, early],
    )
    report = health_report(loose_store, T_END, settings)
    assert _merger_failed(report) == {"mergers_known_at_from_process_date"}


@pytest.mark.parametrize(
    "assignment",
    [
        "cash_per_share = NULL",  # cash kind without its rate
        "share_ratio = 0.5",  # cash kind with a share ratio
        "cash_per_share = -1",  # not positive
        "cash_per_share = 'NaN'",  # not finite
        "kind = 'stock'",  # stock kind with no ratio
        "kind = 'merger'",  # a kind outside the set
    ],
)
def test_merger_rates_that_do_not_match_the_kind_fail(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings, assignment: str
) -> None:
    loose_store.execute(
        f"UPDATE mergers SET {assignment} WHERE source_action_id = ?",
        [CASH_MERGER],
    )
    report = health_report(loose_store, T_END, settings)
    assert "mergers_rates_match_kind" in _merger_failed(report)


@pytest.mark.parametrize(
    "assignment",
    ["acquirer_security_id = NULL", "acquirer_security_id = security_id"],
)
def test_a_stock_merger_without_an_acquirer_or_with_itself_fails(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings, assignment: str
) -> None:
    loose_store.execute(
        f"UPDATE mergers SET {assignment} WHERE source_action_id = ?",
        [STOCK_MERGER],
    )
    report = health_report(loose_store, T_END, settings)
    assert _merger_failed(report) == {"mergers_acquirer"}


def test_a_cash_merger_may_have_no_acquirer(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    [(acquirer,)] = fixture_store.execute(
        "SELECT acquirer_security_id FROM mergers WHERE source_action_id = ?", [CASH_MERGER]
    ).fetchall()
    assert acquirer is None
    assert health_report(fixture_store, T_END, settings).ok


def test_two_merger_rows_with_one_identity_and_one_stamp_fail(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    _merger_copy(loose_store, CASH_MERGER, "63.0 AS cash_per_share")
    report = health_report(loose_store, T_END, settings)
    assert "mergers_unique" in _merger_failed(report)


def test_a_merger_with_a_provenance_other_than_action_fails_the_common_rule(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    loose_store.execute("UPDATE mergers SET provenance = 'bar'")
    report = health_report(loose_store, T_END, settings)
    assert PROVENANCE_ALLOWED in _failed(report.integrity)


def test_the_mergers_block_on_the_fixture(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    block = health_report(fixture_store, T_END, settings).mergers
    assert block.rows_by_kind == {"cash": 1, "stock": 1, "stock_and_cash": 0}
    assert block.latest_known_at == datetime(2020, 2, 18, 21, 0, tzinfo=UTC)
    assert block.run_counts == {}
    assert block.conflicts.is_empty()
    # The stock merger's acquiree keeps trading after its effective date; the
    # cash merger's does not.
    assert block.after_effective["security_id"].to_list() == ["SEC_DIV_CANCELLED"]
    [row] = block.after_effective.to_dicts()
    assert row["effective_date"] == date(2020, 2, 14)
    assert row["bars"] > 0
    assert row["last_bar"] > date(2020, 2, 14)


def test_the_mergers_block_reads_only_rows_known_at_t(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    before_stock = session_close(date(2020, 2, 14))
    block = health_report(fixture_store, before_stock, settings).mergers
    assert block.rows_by_kind == {"cash": 1, "stock": 0, "stock_and_cash": 0}
    assert block.latest_known_at == datetime(2018, 7, 26, 20, 0, tzinfo=UTC)
    assert block.after_effective.is_empty()


def test_the_mergers_block_counts_the_last_alpaca_run(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    start = datetime(2020, 6, 30, 22, 0, tzinfo=UTC)
    _run(
        fixture_store, "old", "alpaca", "ok", start - timedelta(days=1), message="mergers_stored=9"
    )
    _run(
        fixture_store,
        "last",
        "alpaca",
        "ok",
        start,
        message=(
            "x; actions_not_yet_known=4; actions_unresolved=3; merger_rows_refused=1; "
            "merger_self=2; mergers_stored=5"
        ),
    )
    block = health_report(fixture_store, T_END + timedelta(hours=3), settings).mergers
    assert block.run_counts == {
        "stored": 5,
        "refused": 1,
        "unresolved": 3,
        "merger_self": 2,
        "not_yet_known": 4,
    }


def test_a_run_message_without_merger_counts_reads_zeros(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    start = datetime(2020, 6, 30, 22, 0, tzinfo=UTC)
    _run(fixture_store, "last", "alpaca", "ok", start, message="nothing to say")
    block = health_report(fixture_store, T_END + timedelta(hours=3), settings).mergers
    assert block.run_counts == dict.fromkeys(
        ("stored", "refused", "unresolved", "merger_self", "not_yet_known"), 0
    )


def test_two_ids_for_one_deal_are_a_conflict_pair_and_do_not_fail_check(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    _merger_copy(fixture_store, STOCK_MERGER, "'fixture-merger-stock-2' AS source_action_id")
    report = health_report(fixture_store, T_END, settings)
    assert report.ok, report.failures
    [row] = report.mergers.conflicts.to_dicts()
    assert row["security_id"] == "SEC_DIV_CANCELLED"
    assert row["effective_date"] == date(2020, 2, 14)
    assert row["ids"] == ["fixture-merger-stock-1", "fixture-merger-stock-2"]
    assert report.mergers.rows_by_kind["stock"] == 2


def test_a_revision_that_moves_the_effective_date_ends_a_conflict(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    _merger_copy(fixture_store, STOCK_MERGER, "'fixture-merger-stock-2' AS source_action_id")
    revised = datetime(2020, 3, 2, 21, 5, tzinfo=UTC)
    _merger_copy(
        fixture_store,
        "fixture-merger-stock-2",
        "? AS known_at, ? AS ingested_at, DATE '2020-03-20' AS effective_date",
        [revised, revised],
    )
    report = health_report(fixture_store, T_END, settings)
    assert report.ok, report.failures
    assert report.mergers.conflicts.is_empty()


def test_a_store_without_the_mergers_table_reports_an_empty_block(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    fixture_store.execute("DELETE FROM schema_version WHERE version = 35")
    fixture_store.execute("DROP TABLE mergers")
    report = health_report(fixture_store, T_END, settings)
    assert report.ok, report.failures
    assert report.mergers.rows_by_kind == {"cash": 0, "stock": 0, "stock_and_cash": 0}
    assert report.mergers.latest_known_at is None
    assert report.mergers.conflicts.is_empty()
    assert report.mergers.after_effective.is_empty()


# --- Verdict line (#2202) ---------------------------------------------------

_PAPER = "Paper run readiness and halts: `tradepartner paper status`."


def _at(report: HealthReport, t: datetime, session: date, last_bar: date) -> HealthReport:
    return dataclasses.replace(
        report,
        t=t,
        session=session,
        coverage=dataclasses.replace(report.coverage, last_bar=last_bar),
    )


def test_verdict_describes_data_only_when_bars_are_current(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    for run_id, source in ((9001, "edgar"), (9002, "fred")):  # fresh sources (#3553)
        insert_row(
            fixture_store,
            "ingestion_runs",
            {
                "run_id": run_id,
                "started_at": T_END - timedelta(hours=1),
                "finished_at": T_END - timedelta(minutes=30),
                "status": "ok",
                "source": source,
                "mode": "session",
                "rows_added": 0,
                "chunk_cursor": None,
                "message": None,
            },
        )
    report = health_report(fixture_store, T_END, settings)
    verdict = health_verdict(report)
    assert verdict.startswith("Data: checks pass, bars current to 2020-06-30.")
    assert verdict.endswith(_PAPER)
    assert "next paper run" not in verdict
    assert "with 2 warning(s)" in health_verdict(report, 2)


def test_verdict_expects_the_gap_before_the_evening_ingest(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    t = session_close(date(2020, 7, 1)) + timedelta(hours=1)  # 17:00 ET, before 18:30
    report = health_report(fixture_store, t, settings)
    assert stale_gap_expected(report)
    assert "expected until tonight's 18:30 ET ingest" in health_verdict(report)


def test_verdict_after_the_ingest_time_says_it_should_be_running(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    t = session_close(date(2020, 7, 1)) + timedelta(hours=3)  # 19:00 ET
    report = health_report(fixture_store, t, settings)
    assert not stale_gap_expected(report)
    assert "tonight's ingest should be running or just finished" in health_verdict(report)


def test_verdict_names_a_stale_store_with_no_ingest_due(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    t = session_close(date(2020, 7, 7)) + timedelta(hours=3)
    verdict = health_verdict(health_report(fixture_store, t, settings))
    assert "4 sessions behind" in verdict
    assert "run `tradepartner ingest`" in verdict


def test_verdict_gap_is_expected_on_a_half_day(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    half_day = date(2020, 11, 27)  # 13:00 close, after Thanksgiving
    report = health_report(fixture_store, T_END, settings)
    early = _at(report, session_close(half_day) + timedelta(hours=1), half_day, date(2020, 11, 25))
    assert stale_gap_expected(early)  # 14:00 ET
    late = _at(report, session_close(half_day) + timedelta(hours=6), half_day, date(2020, 11, 25))
    assert not stale_gap_expected(late)  # 19:00 ET


def test_verdict_ingest_time_follows_the_dst_change(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    session = date(2026, 11, 2)  # first session after the 2026-11-01 change to EST
    report = health_report(fixture_store, T_END, settings)
    before = _at(report, datetime(2026, 11, 2, 23, 20, tzinfo=UTC), session, date(2026, 10, 30))
    after = _at(report, datetime(2026, 11, 2, 23, 40, tzinfo=UTC), session, date(2026, 10, 30))
    assert stale_gap_expected(before)  # 18:20 EST
    assert not stale_gap_expected(after)  # 18:40 EST


def test_verdict_names_integrity_failures(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    report = health_report(fixture_store, T_END, settings)
    failing = dataclasses.replace(
        report,
        integrity=(IntegrityCheck("some_rule", pl.DataFrame({"x": [1]})),),
    )
    verdict = health_verdict(failing)
    assert verdict.startswith("Data: 1 integrity check(s) fail (some_rule)")


def test_verdict_for_an_empty_store(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    report = health_report(fixture_store, T_END, settings)
    empty = dataclasses.replace(
        report, coverage=dataclasses.replace(report.coverage, last_bar=None)
    )
    assert "no price bars" in health_verdict(empty)


# --- SEC ownership forms (#2571, T307c) -------------------------------------

_SEC_TABLES = ("sec_filing_events", "sec_form4_transactions")
_SEC_IDENTITY = {
    "sec_filing_events": ("accession", "subject_cik", "filer_cik"),
    "sec_form4_transactions": ("accession", "filer_cik", "line_no"),
}


def _sec_row(table: str, accession: str = "ACC-SEC-1") -> dict[str, Any]:
    stamp = datetime(2020, 3, 2, 21, tzinfo=UTC)
    common = {
        "accession": accession,
        "accepted_at": stamp,
        "known_at": stamp,
        "ingested_at": stamp,
        "source": "edgar",
        "provenance": "filing",
    }
    if table == "sec_filing_events":
        return {
            **common,
            "form": "SC 13D",
            "filed_date": date(2020, 3, 2),
            "subject_cik": "CIK0001000011",
            "filer_cik": "CIK0001000022",
        }
    return {
        **common,
        "issuer_cik": "CIK0001000011",
        "filer_cik": "CIK0001000022",
        "line_no": 0,
        "is_director": False,
        "is_officer": True,
        "is_ten_percent_owner": False,
        "is_other": False,
        "transaction_date": date(2020, 3, 2),
        "deemed_execution_date": None,
        "transaction_code": "P",
        "acquired_disposed": "A",
        "shares": 10,
        "price": 2,
        "shares_owned_after": 10,
        "ownership_form": "D",
        "security_title": "Common Stock",
        "date_of_original_submission": None,
    }


@pytest.mark.parametrize("table", _SEC_TABLES)
def test_sec_form_rules_pass_on_clean_store(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings, table: str
) -> None:
    insert_row(fixture_store, table, _sec_row(table))
    checks = integrity_checks(fixture_store, T_END, settings)
    for suffix in ("known_at_is_accepted_at", "timestamps_aware", "unique", "identity_not_null"):
        assert next(c for c in checks if c.rule == f"{table}_{suffix}").passed


@pytest.mark.parametrize("table", _SEC_TABLES)
def test_sec_form_wrong_acceptance_fails(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings, table: str
) -> None:
    row = _sec_row(table)
    row["known_at"] -= timedelta(days=1)
    insert_row(loose_store, table, row)
    check = next(
        c
        for c in integrity_checks(loose_store, T_END, settings)
        if c.rule == f"{table}_known_at_is_accepted_at"
    )
    assert not check.passed
    assert check.violations["accession"].to_list() == [row["accession"]]


@pytest.mark.parametrize("table", _SEC_TABLES)
@pytest.mark.parametrize("column", ("known_at", "accepted_at"))
def test_sec_form_naive_timestamp_fails(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings, table: str, column: str
) -> None:
    # A stored TIMESTAMP has no zone; DuckDB would otherwise silently cast it.
    loose_store.execute(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE TIMESTAMP")
    insert_row(loose_store, table, _sec_row(table))
    check = next(
        c
        for c in integrity_checks(loose_store, T_END, settings)
        if c.rule == f"{table}_timestamps_aware"
    )
    assert not check.passed
    assert check.violations["column"].to_list() == [column]


@pytest.mark.parametrize("table", _SEC_TABLES)
def test_sec_form_timestamp_type_ignores_attached_database(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings, table: str
) -> None:
    loose_store.execute(f"ALTER TABLE {table} ALTER COLUMN known_at TYPE TIMESTAMP")
    loose_store.execute("ATTACH ':memory:' AS other_store")
    loose_store.execute(
        f"CREATE TABLE other_store.{table} (known_at TIMESTAMPTZ, accepted_at TIMESTAMPTZ)"
    )
    insert_row(loose_store, table, _sec_row(table))
    check = next(
        c
        for c in integrity_checks(loose_store, T_END, settings)
        if c.rule == f"{table}_timestamps_aware"
    )
    assert check.violations["column"].to_list() == ["known_at"]


@pytest.mark.parametrize("table", _SEC_TABLES)
def test_sec_form_duplicate_identity_fails(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings, table: str
) -> None:
    row = _sec_row(table)
    insert_row(loose_store, table, row)
    insert_row(loose_store, table, row)
    check = next(
        c for c in integrity_checks(loose_store, T_END, settings) if c.rule == f"{table}_unique"
    )
    assert not check.passed
    assert check.violations["rows"].to_list() == [2]


@pytest.mark.parametrize("table", _SEC_TABLES)
@pytest.mark.parametrize("column_index", (0, 1, 2))
def test_sec_form_null_identity_fails(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings, table: str, column_index: int
) -> None:
    row = _sec_row(table)
    column = _SEC_IDENTITY[table][column_index]
    row[column] = None
    insert_row(loose_store, table, row)
    check = next(
        c
        for c in integrity_checks(loose_store, T_END, settings)
        if c.rule == f"{table}_identity_not_null"
    )
    assert not check.passed
    assert check.violations["column"].to_list() == [column]


@pytest.mark.parametrize("table", _SEC_TABLES)
def test_sec_form_violation_frame_has_identity_columns(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings, table: str
) -> None:
    """Each SEC forms violation frame includes the full identity columns."""
    row = _sec_row(table)
    row["known_at"] -= timedelta(days=1)
    insert_row(loose_store, table, row)
    check = next(
        c
        for c in integrity_checks(loose_store, T_END, settings)
        if c.rule == f"{table}_known_at_is_accepted_at"
    )
    assert not check.passed
    expected_identity = set(_SEC_IDENTITY[table])
    actual_columns = set(check.violations.columns)
    assert expected_identity.issubset(actual_columns), (
        f"Missing identity columns for {table}: {expected_identity - actual_columns}"
    )
    # Also check the unique rule violation frame has identity columns
    insert_row(loose_store, table, row)
    check = next(
        c for c in integrity_checks(loose_store, T_END, settings) if c.rule == f"{table}_unique"
    )
    assert not check.passed
    actual_columns = set(check.violations.columns)
    assert expected_identity.issubset(actual_columns), (
        f"Missing identity columns for {table} unique: {expected_identity - actual_columns}"
    )


def test_incremental_edgar_warnings_show_drift_with_its_ciks_and_changed_stamps(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    drift = drift_message(DriftReport(checked=40, drifted=("0000000007", "0000000009")))
    message = f"10 securities; {drift}, index_stamp_changed: 3; missing benchmarks: none"
    _run(fixture_store, "r-inc", "edgar_index", "ok", T_END - timedelta(hours=2), message=message)
    # A later run without the figures neither clears nor repeats the warning.
    _run(fixture_store, "r-later", "edgar", "failed", T_END - timedelta(hours=1), message="boom")
    block = health_report(fixture_store, T_END, _settings()).incremental_edgar
    assert block.counts == {"incremental_drift": 2, "index_stamp_changed": 3}
    assert block.drift_ciks == ("0000000007", "0000000009")
    assert block.warnings == (
        "incremental_drift: 2 (0000000007 0000000009)",
        "index_stamp_changed: 3",
    )


def test_incremental_edgar_is_quiet_without_counts_or_with_zero(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    assert health_report(fixture_store, T_END, _settings()).incremental_edgar.warnings == ()
    message = "incremental_drift: 0, index_stamp_changed: 0"
    _run(fixture_store, "r-inc0", "edgar", "ok", T_END - timedelta(hours=1), message=message)
    block = health_report(fixture_store, T_END, _settings()).incremental_edgar
    assert block.counts == {"incremental_drift": 0, "index_stamp_changed": 0}
    assert block.warnings == ()
    assert incremental_edgar_counts(None) == {}
    assert incremental_edgar_counts("statement_added: 3") == {}


def test_form4_compare_reports_the_latest_writer_runs_counts(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """T351 (#2714): `health` carries the rule 5 numerator, denominator, threshold and
    unresolved markers of the latest Form 4 writer message that names them."""
    assert health_report(fixture_store, T_END, _settings()).form4_compare is None
    message = (
        "1 subjects; Form 4 bulk: 3 selected; form4_compare_disagree=2; "
        "form4_compare_compared=8; form4_compare_threshold=0.30; form4_compare_markers=2; "
        "sec_forms_added: 3"
    )
    _run(fixture_store, "r-f4", "sec_forms", "ok", T_END - timedelta(hours=2), message=message)
    _run(fixture_store, "r-later", "edgar", "ok", T_END - timedelta(hours=1), message="nothing")
    block = health_report(fixture_store, T_END, _settings()).form4_compare
    assert block is not None
    assert (block.disagreeing, block.compared, block.threshold, block.markers) == (2, 8, "0.30", 2)
    assert block.share == 0.25
    unset = "form4_compare_disagree=0; form4_compare_compared=0; form4_compare_threshold=unset;"
    parsed = form4_compare_from_message(unset)
    assert parsed is not None and parsed.share is None and parsed.threshold == "unset"
    assert form4_compare_from_message(None) is None


# --- filing_index revisions (#2629, #2703, T318b) ----------------------------

_FI_RULES = (
    "filing_index_first_known_at_is_accepted_at",
    "filing_index_revision_known_at_after_accepted_at",
    "filing_index_revision_listed_on_ordered",
    "filing_index_revision_matches_first",
    "filing_index_revision_filed_on_changes",
    "filing_index_timestamps_aware",
)
_FI_ACCEPTED = datetime(2020, 3, 2, 21, tzinfo=UTC)


def _fi_first(accession: str = "ACC-FI-1") -> dict[str, Any]:
    return {
        "cik": "0001000011",
        "accession": accession,
        "form": "8-K",
        "company_name": "Acme Corp",
        "filed_on": date(2020, 3, 3),
        "accepted_at": _FI_ACCEPTED,
        "listed_on": date(2020, 3, 3),
        "known_at": _FI_ACCEPTED,
        "ingested_at": _FI_ACCEPTED,
        "source": "edgar",
        "provenance": "filing",
    }


def _fi_revision(first: dict[str, Any], **changes: Any) -> dict[str, Any]:
    known = datetime(2020, 3, 10, 22, tzinfo=UTC)
    row = first | {
        "filed_on": date(2020, 3, 4),
        "listed_on": date(2020, 3, 10),
        "known_at": known,
        "ingested_at": known,
    }
    return row | changes


def _fi_failed(conn: duckdb.DuckDBPyConnection, settings: Settings) -> dict[str, pl.DataFrame]:
    checks = integrity_checks(conn, T_END, settings)
    assert {c.rule for c in checks} >= set(_FI_RULES)
    return {c.rule: c.violations for c in checks if c.rule in _FI_RULES and not c.passed}


def test_filing_index_rules_pass_on_a_clean_store_with_a_revision(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    first = _fi_first()
    insert_row(fixture_store, "filing_index", first)
    insert_row(fixture_store, "filing_index", _fi_revision(first))
    second = _fi_first("ACC-FI-2")
    insert_row(fixture_store, "filing_index", second)
    assert _fi_failed(fixture_store, settings) == {}
    report = health_report(fixture_store, T_END, settings)
    assert report.ok, report.failures


def test_filing_index_rules_pass_without_the_table(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    fixture_store.execute("DROP TABLE filing_index")
    assert _fi_failed(fixture_store, settings) == {}


def test_filing_index_first_row_known_at_must_be_accepted_at(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    first = _fi_first()
    insert_row(loose_store, "filing_index", first | {"known_at": _FI_ACCEPTED + timedelta(hours=1)})
    failed = _fi_failed(loose_store, settings)
    assert set(failed) == {"filing_index_first_known_at_is_accepted_at"}
    assert failed["filing_index_first_known_at_is_accepted_at"]["accession"].to_list() == [
        "ACC-FI-1"
    ]


@pytest.mark.parametrize("delta", (timedelta(0), timedelta(hours=-1)))
def test_filing_index_revision_known_at_must_follow_acceptance(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings, delta: timedelta
) -> None:
    first = _fi_first()
    insert_row(loose_store, "filing_index", first)
    revision = _fi_revision(first, known_at=_FI_ACCEPTED + delta)
    insert_row(loose_store, "filing_index", revision | {"ingested_at": revision["known_at"]})
    # An earlier-stamped "revision" sorts first, so only the equal case is the
    # revision rule; the earlier one breaks the first-row rule instead.
    failed = _fi_failed(loose_store, settings)
    if delta == timedelta(0):
        assert "filing_index_revision_known_at_after_accepted_at" in failed
    else:
        assert "filing_index_first_known_at_is_accepted_at" in failed


def test_filing_index_revision_listed_on_must_not_go_back(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    first = _fi_first()
    insert_row(loose_store, "filing_index", first)
    insert_row(loose_store, "filing_index", _fi_revision(first, listed_on=date(2020, 3, 2)))
    assert set(_fi_failed(loose_store, settings)) == {"filing_index_revision_listed_on_ordered"}


@pytest.mark.parametrize(
    "change",
    (
        {"form": "8-K/A"},
        {"company_name": "Other Corp"},
        {"accepted_at": _FI_ACCEPTED - timedelta(hours=1)},
    ),
)
def test_filing_index_revision_must_match_the_first_row(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings, change: dict[str, Any]
) -> None:
    first = _fi_first()
    insert_row(loose_store, "filing_index", first)
    insert_row(loose_store, "filing_index", _fi_revision(first, **change))
    assert set(_fi_failed(loose_store, settings)) == {"filing_index_revision_matches_first"}


def test_filing_index_revision_must_change_filed_on_from_the_row_before(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    first = _fi_first()
    insert_row(loose_store, "filing_index", first)
    insert_row(loose_store, "filing_index", _fi_revision(first, filed_on=first["filed_on"]))
    assert set(_fi_failed(loose_store, settings)) == {"filing_index_revision_filed_on_changes"}


def test_filing_index_revision_may_return_to_an_earlier_filed_on(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """Only the row before it is compared, so A -> B -> A is clean."""
    first = _fi_first()
    second = _fi_revision(first)
    third = _fi_revision(
        first,
        filed_on=first["filed_on"],
        listed_on=date(2020, 3, 11),
        known_at=datetime(2020, 3, 11, 22, tzinfo=UTC),
        ingested_at=datetime(2020, 3, 11, 22, tzinfo=UTC),
    )
    for row in (first, second, third):
        insert_row(loose_store, "filing_index", row)
    assert _fi_failed(loose_store, settings) == {}


@pytest.mark.parametrize("column", ("known_at", "accepted_at", "ingested_at"))
def test_filing_index_naive_timestamp_fails(
    loose_store: duckdb.DuckDBPyConnection, settings: Settings, column: str
) -> None:
    loose_store.execute(f"ALTER TABLE filing_index ALTER COLUMN {column} TYPE TIMESTAMP")
    insert_row(loose_store, "filing_index", _fi_first())
    failed = _fi_failed(loose_store, settings)
    assert failed["filing_index_timestamps_aware"]["column"].to_list() == [column]


# --- spliced_series (#3056) ---------------------------------------------------

_SPLICED_RUN = datetime(2026, 10, 4, 18, tzinfo=UTC)


def _splice_bar(sid: str, session: date, close: float) -> dict[str, Any]:
    from tradepartner.calendar import session_close

    return {
        "security_id": sid,
        "session": session,
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": 1_000,
        "known_at": session_close(session),
        "ingested_at": _SPLICED_RUN,
        "source": "alpaca_sip",
        "provenance": "bar",
    }


@pytest.fixture
def splice_settings(tmp_path: Path) -> Settings:
    """`_settings()` on a fresh tmp store file."""
    return _settings().model_copy(
        update={"store": _settings().store.model_copy(update={"path": str(tmp_path / "s.duckdb")})}
    )


@pytest.fixture
def spliced_store(splice_settings: Settings) -> Iterator[duckdb.DuckDBPyConnection]:
    """GPOR's shape: the old common's last prints 2020-11-24/25, then the
    new equity's 72.95 on 2021-05-18 under the same id; a quiet name with a
    long gap and a small move; a big one-day move with no gap."""
    from tradepartner.store.schema import init_schema

    conn = duckdb.connect(splice_settings.store.path)
    configure_connection(conn)
    init_schema(conn)
    for row in (
        _splice_bar("GPOR", date(2020, 11, 24), 0.145),
        _splice_bar("GPOR", date(2020, 11, 25), 0.1383),
        _splice_bar("GPOR", date(2021, 5, 18), 72.95),
        _splice_bar("GPOR", date(2021, 5, 19), 68.01),
        _splice_bar("QUIET", date(2021, 1, 4), 10.0),
        _splice_bar("QUIET", date(2021, 3, 1), 12.0),
        _splice_bar("JUMP", date(2021, 1, 4), 1.0),
        _splice_bar("JUMP", date(2021, 1, 5), 9.0),
    ):
        insert_row(conn, "prices_daily", row)
    yield conn
    conn.close()


def test_a_jump_across_a_bar_gap_is_listed_as_spliced(
    spliced_store: duckdb.DuckDBPyConnection, splice_settings: Settings
) -> None:
    found = health.spliced_series(spliced_store, _SPLICED_RUN, splice_settings)
    assert found.frame.select("security_id", "prev_session", "session").rows() == [
        ("GPOR", date(2020, 11, 25), date(2021, 5, 18))
    ]
    row = found.frame.row(0, named=True)
    assert row["ratio"] == pytest.approx(72.95 / 0.1383)
    assert row["gap_sessions"] > splice_settings.master.transfer_window_sessions


def test_the_splice_bound_comes_from_config(
    spliced_store: duckdb.DuckDBPyConnection, splice_settings: Settings
) -> None:
    loose = splice_settings.model_copy(
        update={"health": splice_settings.health.model_copy(update={"splice_max_price_ratio": 1.1})}
    )
    found = health.spliced_series(spliced_store, _SPLICED_RUN, loose)
    assert found.frame["security_id"].to_list() == ["GPOR", "QUIET"]


def test_spliced_series_reads_only_bars_known_at_t(
    spliced_store: duckdb.DuckDBPyConnection, splice_settings: Settings
) -> None:
    # No look-ahead: before the new equity's first bar is known, no gap.
    from tradepartner.calendar import session_close

    before = session_close(date(2021, 5, 18)) - PROBE_EPSILON
    assert health.spliced_series(spliced_store, before, splice_settings).count == 0
    assert (
        health.spliced_series(
            spliced_store, session_close(date(2021, 5, 18)), splice_settings
        ).count
        == 1
    )


def test_the_health_report_carries_the_spliced_block(
    spliced_store: duckdb.DuckDBPyConnection, splice_settings: Settings
) -> None:
    report = health.health_report(spliced_store, _SPLICED_RUN, splice_settings)
    assert report.spliced.count == 1
    assert report.ok or "spliced_series" not in report.failures


# --- Delisting reasons (plan T329, #2670) -----------------------------------------

_REASON_RULE = "delisting_reasons_known_at_from_acceptance"
_MERGER_FILED = datetime(2018, 7, 25, 20, 30, tzinfo=UTC)
_TRANSFER_FILED = datetime(2018, 10, 23, 20, 30, tzinfo=UTC)


def _reason_row(
    security_id: str,
    filed_at: datetime,
    reason: str,
    known_at: datetime,
    *,
    source: str = "eightk_item",
    accession: str | None = "acc-reason",
    class_title: str = "Common Stock",
) -> dict[str, Any]:
    return {
        "security_id": security_id,
        "delisting_form": "25",
        "delisting_class_title": class_title,
        "delisting_exchange": "NYSE",
        "delisting_filed_at": filed_at,
        "reason": reason,
        "reason_evidence_form": "8-K" if source == "eightk_item" else "25",
        "reason_evidence_accession": accession,
        "reason_source": source,
        "reason_known_at": known_at,
        "known_at": known_at,
        "ingested_at": known_at,
        "source": "edgar",
        "provenance": "filing",
    }


def _eightk(cik: str, accession: str, items: str, accepted_at: datetime) -> dict[str, Any]:
    return {
        "cik": cik,
        "accession": accession,
        "form": "8-K",
        "items": items,
        "accepted_at": accepted_at,
        "known_at": accepted_at,
        "ingested_at": accepted_at,
        "source": "edgar",
        "provenance": "filing",
    }


def test_the_delisting_reason_rule_is_an_integrity_rule_and_the_fixture_block_is_empty(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    assert _REASON_RULE in INTEGRITY_RULES
    report = health_report(fixture_store, T_END, settings)
    assert report.ok, report.failures
    block = report.delisting_reasons
    assert block is not None
    assert block.by_reason_source == {}
    assert block.unknown.height == 8  # every fixture episode has no reason row
    assert block.conflicted.is_empty() and block.missing_consideration.is_empty()
    assert block.unmatched_items == {"1.03": 0, "2.01": 0, "3.01": 0}
    assert block.lines()[0] == (
        "delisting reasons: EMPTY (8 episodes, 0 reason rows): failure-return policies will refuse"
    )


def test_empty_reasons_line_is_absent_without_delistings(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    fixture_store.execute("DELETE FROM delistings")
    block = health_report(fixture_store, T_END, settings).delisting_reasons
    assert block is not None
    assert block.lines()[0] == "delisting reasons: none"


def test_future_reason_row_does_not_hide_empty_reasons_line(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    insert_row(
        fixture_store,
        "delisting_reasons",
        _reason_row("SEC_TRANSFER", _TRANSFER_FILED, "bankruptcy", T_END + timedelta(days=1)),
    )
    block = health_report(fixture_store, T_END, settings).delisting_reasons
    assert block is not None
    assert block.lines()[0] == (
        "delisting reasons: EMPTY (8 episodes, 0 reason rows): failure-return policies will refuse"
    )


def test_reasons_are_counted_by_reason_and_source_with_unknown_and_conflicted_episodes(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    merger_known = datetime(2018, 7, 26, 20, 0, tzinfo=UTC)
    transfer_known = datetime(2018, 10, 24, 20, 0, tzinfo=UTC)
    for row in (
        _reason_row(
            "SEC_CLEAN_MERGER",
            _MERGER_FILED,
            "merger_acquisition",
            merger_known,
            source="form25_text",
            accession="acc-25-merger",
        ),
        _reason_row("SEC_TRANSFER", _TRANSFER_FILED, "bankruptcy", transfer_known),
        # A second class of the same Form 25 key: the engine reads both, a conflict.
        _reason_row(
            "SEC_TRANSFER", _TRANSFER_FILED, "voluntary_other", transfer_known, class_title="B"
        ),
        _reason_row(
            "SEC_BOUNDARY_DELIST",
            datetime(2018, 10, 1, 20, 30, tzinfo=UTC),
            "unknown",
            transfer_known,
            source="unknown",
            accession=None,
        ),
        # Known after T: invisible.
        _reason_row(
            "SEC_REUSE_1",
            datetime(2018, 12, 26, 20, 30, tzinfo=UTC),
            "bankruptcy",
            T_END + timedelta(days=1),
        ),
    ):
        insert_row(fixture_store, "delisting_reasons", row)

    block = health_report(fixture_store, T_END, settings).delisting_reasons

    assert block is not None
    # The second class row has no `delistings` episode, so the reason read drops it.
    assert block.by_reason_source == {
        ("merger_acquisition", "form25_text"): 1,
        ("bankruptcy", "eightk_item"): 1,
        ("unknown", "unknown"): 1,
    }
    assert set(block.unknown["security_id"]) == {
        "SEC_25NSE",
        "SEC_BOUNDARY_DELIST",
        "SEC_DUAL_PFD",
        "SEC_REUSE_1",
        "SEC_TRUNC_DELIST",
        "SEC_WINDOW_DELIST",
    }
    assert block.conflicted.is_empty()
    # The merger has its cash row in the window: consideration is not missing.
    assert block.missing_consideration.is_empty()
    assert "merger_acquisition/form25_text 1" in block.lines()[0]


def test_two_reasons_for_one_engine_key_are_conflicted(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """Two episodes of one security sharing form, exchange and acceptance (two class
    titles) both answer the ended listing: the engine reads `unknown`."""
    filed = datetime(2018, 9, 24, 20, 30, tzinfo=UTC)
    known = datetime(2018, 9, 25, 20, 0, tzinfo=UTC)
    fixture_store.execute(
        "INSERT INTO delistings SELECT * REPLACE ('Common Stock' AS class_title) "
        "FROM delistings WHERE security_id = 'SEC_DUAL_PFD'"
    )
    for title, reason in (("6% Preferred Stock", "bankruptcy"), ("Common Stock", "unknown")):
        insert_row(
            fixture_store,
            "delisting_reasons",
            _reason_row("SEC_DUAL_PFD", filed, reason, known, class_title=title)
            | (
                {"reason_source": "unknown", "reason_evidence_accession": None}
                if reason == "unknown"
                else {}
            ),
        )
    block = health.delisting_reasons_report(
        fixture_store, T_END, health.listing_ends_as_of(fixture_store, T_END, settings)
    )
    [row] = block.conflicted.to_dicts()
    assert (row["security_id"], row["reasons"]) == ("SEC_DUAL_PFD", ["bankruptcy", "unknown"])


def test_missing_merger_consideration_is_listed(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """A `merger_acquisition` reason with no acquiree `mergers` row in the window is
    listed; one whose cash row is in it is not, nor one on a transferred listing (never
    an exit)."""
    known = datetime(2018, 10, 24, 20, 0, tzinfo=UTC)
    insert_row(
        fixture_store,
        "delisting_reasons",
        _reason_row("SEC_TRANSFER", _TRANSFER_FILED, "merger_acquisition", known),
    )
    insert_row(
        fixture_store,
        "delisting_reasons",
        _reason_row(
            "SEC_TRUNC_DELIST",
            datetime(2018, 6, 14, 20, 30, tzinfo=UTC),
            "merger_acquisition",
            datetime(2018, 6, 15, 20, 0, tzinfo=UTC),
        ),
    )
    insert_row(
        fixture_store,
        "delisting_reasons",
        _reason_row(
            "SEC_CLEAN_MERGER",
            _MERGER_FILED,
            "merger_acquisition",
            datetime(2018, 7, 26, 20, 0, tzinfo=UTC),
        ),
    )
    block = health_report(fixture_store, T_END, settings).delisting_reasons
    assert block is not None
    [row] = block.missing_consideration.to_dicts()
    assert (row["security_id"], row["detail"]) == (
        "SEC_TRUNC_DELIST",
        "0 merger rows in the window",
    )


def test_stock_merger_reports_a_forked_acquirer_without_reading_either_close(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    filed = datetime(2018, 6, 14, 20, 30, tzinfo=UTC)
    known = filed + timedelta(days=1)
    end = next(
        row["end_session"]
        for row in listing_ends_as_of(fixture_store, T_END, settings).iter_rows(named=True)
        if row["security_id"] == "SEC_TRUNC_DELIST" and row["delisting_form"] is not None
    )
    insert_row(
        fixture_store,
        "delisting_reasons",
        _reason_row("SEC_TRUNC_DELIST", filed, "merger_acquisition", known),
    )
    insert_row(
        fixture_store,
        "mergers",
        {
            "security_id": "SEC_TRUNC_DELIST",
            "kind": "stock",
            "acquirer_security_id": "SEC_SPLIT_PLAIN",
            "acquiree_symbol": "TRNC",
            "acquiree_cusip": "SYNTH-TRNC",
            "acquirer_symbol": "SPLT",
            "acquirer_cusip": "SYNTH-SPLT",
            "share_ratio": 0.75,
            "cash_per_share": None,
            "effective_date": end,
            "process_date": end,
            "payable_date": None,
            "source_action_id": "forked-acquirer",
            "known_at": known,
            "ingested_at": known,
            "source": "alpaca",
            "provenance": "action",
        },
    )
    insert_row(
        fixture_store,
        "successor_chains",
        _live_chain("SEC_SPLIT_PLAIN", "SEC_DUAL_A", known_at=known),
    )
    fork_known = T_END + timedelta(days=1)
    insert_row(
        fixture_store,
        "successor_chains",
        _live_chain("SEC_SPLIT_PLAIN", "SEC_DUAL_B", known_at=fork_known),
    )
    calls: list[list[str]] = []
    real = prices_as_of

    def spy(
        conn: duckdb.DuckDBPyConnection, at: datetime, ids: list[str], **kwargs: Any
    ) -> pl.DataFrame:
        calls.append(ids)
        return real(conn, at, ids, **kwargs)

    monkeypatch.setattr(health, "prices_as_of", spy)
    listings = listing_ends_as_of(fixture_store, T_END, settings)
    before = health.delisting_reasons_report(fixture_store, T_END, listings)
    assert calls == [["SEC_DUAL_A"]]
    assert before.missing_consideration.is_empty()

    calls.clear()
    after = health.delisting_reasons_report(fixture_store, fork_known, listings)
    assert after.missing_consideration["detail"].to_list() == [
        "acquirer chain forked: SEC_DUAL_A, SEC_DUAL_B"
    ]
    assert calls == []


def test_missing_eightk_reason_evidence_is_reported_only(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    known = datetime(2018, 10, 24, 20, tzinfo=UTC)
    insert_row(
        fixture_store,
        "delisting_reasons",
        _reason_row("SEC_TRANSFER", _TRANSFER_FILED, "bankruptcy", known, accession="missing-8k"),
    )
    block = health_report(fixture_store, T_END, settings).delisting_reasons
    assert block is not None
    assert block.missing_eightk_evidence.to_dicts() == [
        {"security_id": "SEC_TRANSFER", "reason_evidence_accession": "missing-8k"}
    ]
    assert "  missing 8-K evidence: 1" in block.lines()
    assert "SEC_TRANSFER (missing-8k)" in "\n".join(block.lines())

    insert_row(
        fixture_store, "filing_events", _eightk("CIK0001000007", "missing-8k", "1.03", known)
    )
    block = health_report(fixture_store, T_END, settings).delisting_reasons
    assert block is not None
    assert block.missing_eightk_evidence.is_empty()
    assert "  missing 8-K evidence: 0" in block.lines()


def test_future_filing_event_does_not_resolve_missing_eightk_evidence(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    insert_row(
        fixture_store,
        "delisting_reasons",
        _reason_row(
            "SEC_TRANSFER",
            _TRANSFER_FILED,
            "bankruptcy",
            datetime(2018, 10, 24, 20, tzinfo=UTC),
            accession="future-8k",
        ),
    )
    future = T_END + timedelta(days=1)
    insert_row(
        fixture_store, "filing_events", _eightk("CIK0001000007", "future-8k", "1.03", future)
    )
    at_t = health_report(fixture_store, T_END, settings).delisting_reasons
    after = health_report(fixture_store, future + timedelta(days=1), settings).delisting_reasons
    assert at_t is not None and after is not None
    assert at_t.missing_eightk_evidence.height == 1
    assert after.missing_eightk_evidence.is_empty()


def test_stock_merger_close_lookup_is_batched_with_same_report(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    episodes = (
        ("SEC_TRUNC_DELIST", datetime(2018, 6, 14, 20, 30, tzinfo=UTC)),
        ("SEC_BOUNDARY_DELIST", datetime(2018, 10, 1, 20, 30, tzinfo=UTC)),
        ("SEC_WINDOW_DELIST", datetime(2019, 6, 28, 20, 30, tzinfo=UTC)),
    )
    ends = {
        row["security_id"]: row["end_session"]
        for row in health.listing_ends_as_of(fixture_store, T_END, settings).iter_rows(named=True)
        if row["delisting_form"] is not None
    }
    seed = fixture_store.execute("SELECT * FROM mergers WHERE security_id = 'SEC_DIV_CANCELLED'")
    merger = dict(zip([column[0] for column in seed.description], seed.fetchone(), strict=True))
    for sid, filed in episodes:
        effective = ends[sid]
        insert_row(
            fixture_store,
            "delisting_reasons",
            _reason_row(sid, filed, "merger_acquisition", filed + timedelta(days=1)),
        )
        insert_row(
            fixture_store,
            "mergers",
            merger
            | {
                "security_id": sid,
                "source_action_id": f"stock-{sid}",
                "effective_date": effective,
                "process_date": effective,
                "known_at": filed + timedelta(days=1),
                "ingested_at": filed + timedelta(days=1, minutes=1),
            },
        )
    calls: list[tuple[datetime, tuple[str, ...], date | None]] = []
    real = health.prices_as_of

    def spy(
        conn: duckdb.DuckDBPyConnection, at: datetime, ids: list[str], **kwargs: Any
    ) -> pl.DataFrame:
        calls.append((at, tuple(ids), kwargs.get("sessions_from")))
        return real(conn, at, ids, **kwargs)

    monkeypatch.setattr(health, "prices_as_of", spy)
    block = health_report(fixture_store, T_END, settings).delisting_reasons
    assert block is not None
    assert block.missing_consideration.select("security_id", "detail").to_dicts() == [
        {
            "security_id": "SEC_TRUNC_DELIST",
            "detail": "no acquirer raw close on the effective date",
        },
    ]
    assert len(calls) == 1
    assert calls[0][0] == T_END


def test_reason_8k_items_outside_every_window_or_uncorroborated_are_unmatched(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    insert_row(
        fixture_store,
        "delisting_reasons",
        _reason_row(
            "SEC_TRANSFER", _TRANSFER_FILED, "bankruptcy", datetime(2018, 10, 24, 20, tzinfo=UTC)
        ),
    )
    for row in (
        # In the 1.03 window of SEC_TRANSFER's Form 25: matched.
        _eightk("CIK0001000007", "acc-1", "1.03", datetime(2018, 10, 1, 20, tzinfo=UTC)),
        # Two years before: outside every window.
        _eightk("CIK0001000007", "acc-2", "1.03,3.01", datetime(2016, 10, 1, 20, tzinfo=UTC)),
        # A 2.01 beside a bankruptcy reason: uncorroborated.
        _eightk("CIK0001000007", "acc-3", "2.01", datetime(2018, 10, 20, 20, tzinfo=UTC)),
        # A 2.01 beside the clean merger (no reason row): uncorroborated too.
        _eightk("CIK0001000003", "acc-4", "2.01", datetime(2018, 7, 20, 20, tzinfo=UTC)),
    ):
        insert_row(fixture_store, "filing_events", row)
    block = health_report(fixture_store, T_END, settings).delisting_reasons
    assert block is not None
    assert block.unmatched_items == {"1.03": 1, "2.01": 2, "3.01": 1}
    insert_row(
        fixture_store,
        "delisting_reasons",
        _reason_row(
            "SEC_CLEAN_MERGER",
            _MERGER_FILED,
            "merger_acquisition",
            datetime(2018, 7, 26, 20, tzinfo=UTC),
        ),
    )
    block = health_report(fixture_store, T_END, settings).delisting_reasons
    assert block is not None
    assert block.unmatched_items == {"1.03": 1, "2.01": 1, "3.01": 1}


@pytest.mark.parametrize(
    ("source", "known_at", "fails"),
    [
        ("eightk_item", datetime(2018, 10, 1, 20, tzinfo=UTC), False),
        ("eightk_item", datetime(2018, 10, 1, 19, tzinfo=UTC), True),
        ("form25_provision", _TRANSFER_FILED, False),
        ("form25_provision", datetime(2018, 10, 23, 20, tzinfo=UTC), True),
    ],
)
def test_a_reason_stamped_before_its_supporting_acceptance_fails(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    source: str,
    known_at: datetime,
    fails: bool,
) -> None:
    """An `eightk_item` reason known before its 8-K's acceptance, or a `form25_*` one
    before the Form 25's, fails `--check`."""
    accepted = datetime(2018, 10, 1, 20, tzinfo=UTC)
    insert_row(fixture_store, "filing_events", _eightk("CIK0001000007", "acc-8k", "1.03", accepted))
    accession = "acc-8k" if source == "eightk_item" else "acc-25"
    insert_row(
        fixture_store,
        "delisting_reasons",
        _reason_row(
            "SEC_TRANSFER",
            _TRANSFER_FILED,
            "bankruptcy",
            known_at,
            source=source,
            accession=accession,
        ),
    )
    report = health_report(fixture_store, T_END, settings)
    assert (_REASON_RULE in _failed(report.integrity)) == fails


# --- Bars left under an old id after its successor starts (#3251) ----------

_OLD = "0001825079:common-stock"
_NEW = "0001825079@2019-03-01"


def _old_id_check(conn: duckdb.DuckDBPyConnection, t: datetime = T_END) -> Any:
    return next(
        c for c in integrity_checks(conn, t, _settings()) if c.rule == OLD_ID_BARS_AFTER_SUCCESSOR
    )


def _vld_to_velo(conn: duckdb.DuckDBPyConnection) -> None:
    """VLD's old id and the successor id VELO, with old-id bars across the
    hand-over: two before, three on or after the successor's first session."""
    insert_row(conn, "listings", _listing_row(_OLD, "VLD", "NYSE", date(2018, 1, 2)))
    insert_row(conn, "listings", _listing_row(_NEW, "VELO", "NASDAQ", date(2019, 3, 1)))
    for day in (date(2019, 2, 27), date(2019, 2, 28), date(2019, 3, 1), date(2019, 3, 4)):
        insert_row(conn, "prices_daily", _bar(_OLD, day))
    insert_row(conn, "prices_daily", _bar(_OLD, date(2019, 3, 5)))


def test_old_id_bars_from_the_successors_first_session_fail_the_rule(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    _vld_to_velo(fixture_store)
    check = _old_id_check(fixture_store)
    assert not check.passed
    assert check.violations["session"].to_list() == [
        date(2019, 3, 1),
        date(2019, 3, 4),
        date(2019, 3, 5),
    ]
    assert set(check.violations["security_id"]) == {_OLD}
    assert set(check.violations["successor_id"]) == {_NEW}


def test_old_id_bars_once_moved_pass_the_rule(fixture_store: duckdb.DuckDBPyConnection) -> None:
    _vld_to_velo(fixture_store)
    fixture_store.execute(
        "DELETE FROM prices_daily WHERE security_id = ? AND session >= ?", [_OLD, date(2019, 3, 1)]
    )
    assert _old_id_check(fixture_store).passed


def test_another_classes_successor_does_not_silence_or_flag_an_old_id(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    _vld_to_velo(fixture_store)
    pref = "0001825079:preferred"
    insert_row(
        fixture_store,
        "listings",
        _listing_row(pref, "VLDP", "NYSE", date(2018, 1, 2), "Preferred Stock"),
    )
    # The preferred's own successor started earlier, and its old bars stay
    # under the preferred id: the common's bars are still flagged, and only
    # the preferred's own successor flags the preferred's bars.
    insert_row(
        fixture_store,
        "listings",
        _listing_row(
            "0001825079@2019-02-01", "VELP", "NASDAQ", date(2019, 2, 1), "Preferred Stock"
        ),
    )
    insert_row(fixture_store, "prices_daily", _bar(pref, date(2019, 2, 4)))
    check = _old_id_check(fixture_store)
    flagged = {(r["security_id"], r["successor_id"]) for r in check.violations.to_dicts()}
    assert flagged == {(_OLD, _NEW), (pref, "0001825079@2019-02-01")}
    # A common-only company: the preferred's bar is not the common successor's.
    fixture_store.execute("DELETE FROM prices_daily WHERE security_id = ?", [_OLD])
    flagged = {
        (r["security_id"], r["successor_id"])
        for r in _old_id_check(fixture_store).violations.to_dicts()
    }
    assert flagged == {(pref, "0001825079@2019-02-01")}


def test_old_id_rule_reads_only_rows_known_at_t(fixture_store: duckdb.DuckDBPyConnection) -> None:
    _vld_to_velo(fixture_store)
    # Before the successor's listing is known (its stamp is its start's close)
    # nothing is flagged; after it, only bars known by `t` count.
    assert _old_id_check(fixture_store, session_close(date(2019, 2, 28))).passed
    at_start = _old_id_check(fixture_store, session_close(date(2019, 3, 1)))
    assert at_start.violations["session"].to_list() == [date(2019, 3, 1)]


def test_old_id_rule_matches_reworded_titles_and_ignores_missing_ones(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    # VLD's two wordings of common stock are one class; a null title names none.
    insert_row(fixture_store, "listings", _listing_row(_OLD, "VLD", "NYSE", date(2018, 1, 2)))
    insert_row(
        fixture_store,
        "listings",
        _listing_row(_NEW, "VELO", "NASDAQ", date(2019, 3, 1), "Common Stock, $0.0001 par value"),
    )
    insert_row(fixture_store, "prices_daily", _bar(_OLD, date(2019, 3, 4)))
    assert not _old_id_check(fixture_store).passed
    fixture_store.execute("UPDATE listings SET class_title = NULL")
    assert _old_id_check(fixture_store).passed


def test_health_report_counts_clock_suspect_ownership_rows(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """#3864: the report carries the per-table count of rows read at the filing-date close."""
    report = health_report(fixture_store, T_END, _settings())
    assert report.clock_suspect_sec_forms == {
        "sec_filing_events": 0,
        "sec_form4_transactions": 0,
    }


def test_health_print_shows_excluded_buckets_on_their_own_lines(
    fixture_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#4106: `tradepartner health` prints each never-fetched bucket as its
    own line beside the coverage line, so nothing hides in the denominator."""
    from tradepartner import cli

    fixture_store.execute("UPDATE listings SET exchange = 'OTC' WHERE security_id = 'SEC_DUAL_B'")
    report = health.health_report(fixture_store, T_END, settings, with_coverage_reference=False)
    cov = report.coverage
    cli._print_report(report)
    out = capsys.readouterr().out
    assert f"coverage: {len(cov.live)} of {len(cov.live)} live names" in out
    assert "  not counted, OTC (1): off the ingest's exchange list" in out
