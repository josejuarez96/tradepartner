"""Scoped Form 25 replay selection."""

from datetime import UTC, date, datetime, timedelta

import duckdb

from tradepartner.config import Settings
from tradepartner.store import filing_index, schema
from tradepartner.store.db import configure_connection, insert_row
from tradepartner.store.delisting_backfill import candidate_accessions

NOW = datetime(2026, 12, 5, tzinfo=UTC)
CIK = "0000000001"


def test_candidate_accessions_are_live_missing_and_point_in_time() -> None:
    conn = configure_connection(duckdb.connect(":memory:"))
    schema.init_schema(conn)
    insert_row(
        conn,
        "listings",
        {
            "security_id": CIK,
            "ticker": "AAA",
            "exchange": "NYSE",
            "class_title": "Common Stock",
            "valid_from": date(2026, 1, 2),
            "known_at": datetime(2026, 1, 2, tzinfo=UTC),
            "ingested_at": NOW,
            "source": "edgar",
            "provenance": "filing",
        },
    )
    insert_row(
        conn,
        "listings",
        {
            "security_id": CIK + ":preferred",
            "ticker": "AAA.P",
            "exchange": "NYSE",
            "class_title": "Preferred Stock",
            "valid_from": date(2026, 1, 2),
            "known_at": datetime(2026, 1, 2, tzinfo=UTC),
            "ingested_at": NOW,
            "source": "edgar",
            "provenance": "filing",
        },
    )
    rows = [
        filing_index.Listing(
            CIK,
            accession,
            "25-NSE",
            "Issuer",
            accepted.date(),
            accepted,
            accepted.date(),
            True,
        )
        for accession, accepted in (
            ("old", datetime(2026, 11, 1, tzinfo=UTC)),
            ("new", datetime(2026, 12, 4, tzinfo=UTC)),
            ("future", datetime(2026, 12, 6, tzinfo=UTC)),
        )
    ]
    filing_index.insert_listings(conn, rows[:2], NOW)
    filing_index.insert_listings(conn, rows[2:], NOW + timedelta(days=2))
    insert_row(
        conn,
        "delistings",
        {
            "security_id": CIK + ":preferred",
            "form": "25-NSE",
            "class_title": "Preferred Stock",
            "exchange": "NYSE",
            "filed_at": rows[0].accepted_at,
            "effective_on": date(2026, 11, 11),
            "known_at": rows[0].accepted_at,
            "ingested_at": NOW,
            "source": "edgar",
            "provenance": "filing",
        },
    )
    settings = Settings(_env_file=None)
    assert candidate_accessions(conn, settings, NOW, limit=10) == ("new",)
    assert candidate_accessions(conn, settings, NOW, after="new", limit=10) == ()


def test_any_cik_selection_includes_names_already_ended() -> None:
    conn = configure_connection(duckdb.connect(":memory:"))
    schema.init_schema(conn)
    insert_row(
        conn,
        "listings",
        {
            "security_id": CIK,
            "ticker": "AAA",
            "exchange": "OTC",
            "class_title": "Common Stock",
            "valid_from": date(2026, 1, 2),
            "known_at": datetime(2026, 1, 2, tzinfo=UTC),
            "ingested_at": NOW,
            "source": "edgar",
            "provenance": "filing",
        },
    )
    accepted = datetime(2026, 11, 1, tzinfo=UTC)
    filing_index.insert_listings(
        conn,
        [
            filing_index.Listing(
                CIK, "acc", "25", "Issuer", accepted.date(), accepted, accepted.date(), True
            )
        ],
        NOW,
    )
    settings = Settings(_env_file=None)
    assert candidate_accessions(conn, settings, NOW, limit=10) == ()
    assert candidate_accessions(conn, settings, NOW, limit=10, live_only=False) == ("acc",)
