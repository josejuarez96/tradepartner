"""#4104: one scoped Form 25 backfill batch writes only the missing rows,
known at the filing's acceptance, and is safe to run again."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from tradepartner import backfill_delistings as runner
from tradepartner.adapters.filings import DelistingFiling
from tradepartner.config import Settings
from tradepartner.store import filing_index, schema
from tradepartner.store.db import configure_connection, insert_row

NOW = datetime(2026, 12, 5, 23, tzinfo=UTC)
CIK = "0001163302"
ACCEPTED = datetime(2025, 6, 18, 13, 39, 14, tzinfo=UTC)
ACCESSION = "0000876661-25-000453"


class _FakeSource:
    """The adapter surface `run_batch` uses, with the document already parsed."""

    def __init__(self, settings: Settings, *, clock: Any) -> None:
        del settings, clock
        self.pre_floor_delistings = self.pre_xml_delistings = 0
        self.unstamped_delistings = self.unread_html_delistings = self.quarantined = 0

    def use_index(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn

    def delistings(self, accessions: set[str]) -> list[DelistingFiling]:
        assert accessions == {ACCESSION}
        return [DelistingFiling(CIK, "25-NSE", "Common Stock", "NYSE", ACCESSION, ACCEPTED)]

    def transfer_registrations(self, filings: object) -> list[object]:
        return []

    def failed_filings_this_run(self) -> frozenset[str]:
        return frozenset()

    def close(self) -> None:
        pass


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    path = tmp_path / "store.duckdb"
    conn = configure_connection(duckdb.connect(str(path)))
    schema.init_schema(conn)
    known = datetime(2019, 8, 2, 17, 31, tzinfo=UTC)
    common = {"known_at": known, "ingested_at": known, "source": "edgar", "provenance": "filing"}
    insert_row(conn, "securities", {"security_id": CIK, "cik": CIK, "name": "X", **common})
    insert_row(
        conn,
        "listings",
        {
            "security_id": CIK,
            "ticker": "X",
            "exchange": "NYSE",
            "class_title": "United States Steel Corporation Common Stock",
            "valid_from": date(2019, 8, 2),
            **common,
        },
    )
    filing_index.insert_listings(
        conn,
        [
            filing_index.Listing(
                CIK, ACCESSION, "25-NSE", "X", ACCEPTED.date(), ACCEPTED, ACCEPTED.date(), True
            )
        ],
        datetime(2025, 6, 19, tzinfo=UTC),
    )
    conn.close()
    return Settings(_env_file=None, store={"path": str(path), "lock_retry_seconds": 1})  # type: ignore[arg-type]


def test_a_batch_writes_the_missing_row_once(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "EdgarFilingSource", _FakeSource)
    first = runner.run_batch(settings, NOW, limit=10)
    assert (first["selected"], first["derived"], first["added"]) == (1, 1, 1)
    assert first["next_after"] == ACCESSION
    conn = duckdb.connect(settings.store.path, read_only=True)
    conn.execute("SET TimeZone='UTC'")
    rows = conn.execute(
        "SELECT security_id, filed_at, known_at, effective_on FROM delistings"
    ).fetchall()
    runs = conn.execute(
        "SELECT status, chunk_cursor FROM ingestion_runs WHERE source = 'edgar_delisting_backfill'"
    ).fetchall()
    conn.close()
    # Point in time: the row is known at the 25-NSE's acceptance, effective 10 days on.
    assert rows == [(CIK, ACCEPTED, ACCEPTED, date(2025, 6, 28))]
    assert runs == [("ok", ACCESSION)]
    # The accession now has its row: nothing left to select.
    again = runner.run_batch(settings, NOW, limit=10)
    assert again["selected"] == 0
    # An explicit rerun derives the same row and adds nothing.
    explicit = runner.run_batch(settings, NOW, limit=10, accessions=(ACCESSION,))
    assert (explicit["derived"], explicit["added"]) == (1, 0)


def test_a_failed_read_writes_nothing(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Failing(_FakeSource):
        def failed_filings_this_run(self) -> frozenset[str]:
            return frozenset({ACCESSION})

    monkeypatch.setattr(runner, "EdgarFilingSource", _Failing)
    with pytest.raises(RuntimeError, match="batch incomplete"):
        runner.run_batch(settings, NOW, limit=10)
    conn = duckdb.connect(settings.store.path, read_only=True)
    assert conn.execute("SELECT count(*) FROM delistings").fetchone() == (0,)
    conn.close()
