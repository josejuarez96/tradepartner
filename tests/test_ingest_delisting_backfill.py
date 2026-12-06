"""#4104: one scoped Form 25 backfill batch writes only the missing rows,
known at the filing's acceptance, and is safe to run again."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from tradepartner import ingest_delisting_backfill as runner
from tradepartner.adapters.filings import DelistingFiling
from tradepartner.config import Settings
from tradepartner.store import filing_index, schema
from tradepartner.store.asof import listings_as_of
from tradepartner.store.db import configure_connection, insert_row, open_read_only
from tradepartner.store.delisting_backfill import security_ids_for_ciks
from tradepartner.store.master import MasterBuild, Succession, securities_as_of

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


def test_a_successor_cik_resolves_against_its_own_master_build(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CIK with a `<cik>@<date>` id (#820) resolves its Form 25 against the
    successions of a master build scoped to it: the original Form 25 after the
    succession ends the successor, never the retired predecessor."""
    successor = f"{CIK}@2024-01-02"
    known = datetime(2024, 1, 2, 21, tzinfo=UTC)
    conn = duckdb.connect(settings.store.path)
    common = {"known_at": known, "ingested_at": known, "source": "edgar", "provenance": "filing"}
    insert_row(conn, "securities", {"security_id": successor, "cik": CIK, "name": "X", **common})
    listing = {
        "security_id": successor,
        "ticker": "X",
        "exchange": "NYSE",
        "class_title": "United States Steel Corporation Common Stock",
        "valid_from": date(2024, 1, 3),
        **common,
    }
    insert_row(conn, "listings", listing)
    conn.close()
    seen: list[list[str]] = []

    def built(
        settings: Settings, now: datetime, ciks: list[str]
    ) -> tuple[MasterBuild, frozenset[str]]:
        seen.append(list(ciks))
        with open_read_only(settings) as read:
            ids = security_ids_for_ciks(read, ciks, now)
            master = MasterBuild(
                securities=tuple(securities_as_of(read, now, ids).to_dicts()),
                listings=tuple(listings_as_of(read, now, ids).to_dicts()),
                unmatched_snapshot=(),
                missing_benchmarks=(),
                # A build-only id is never carried into rows the store lacks.
                successions=(
                    Succession(CIK, successor, known),
                    Succession(successor, f"{CIK}@2025-09-01", known),
                ),
            )
        return master, frozenset()

    monkeypatch.setattr(runner, "EdgarFilingSource", _FakeSource)
    monkeypatch.setattr(runner, "successor_master", built)
    out = runner.run_batch(settings, NOW, limit=10)
    assert seen == [[CIK]]
    assert out["successor_ciks"] == [ACCESSION]
    assert (out["derived"], out["added"]) == (1, 1)
    conn = duckdb.connect(settings.store.path, read_only=True)
    rows = conn.execute("SELECT security_id FROM delistings").fetchall()
    conn.close()
    assert rows == [(successor,)]


def test_a_build_that_disagrees_with_the_store_leaves_the_form25_out(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An id the scoped build derives that the store lacks, known before the
    Form 25, could change its resolution: the Form 25 is left out, unwritten."""
    extra = f"{CIK}@2023-05-01"

    def built(
        settings: Settings, now: datetime, ciks: list[str]
    ) -> tuple[MasterBuild, frozenset[str]]:
        known = datetime(2023, 5, 1, 21, tzinfo=UTC)
        with open_read_only(settings) as read:
            ids = security_ids_for_ciks(read, ciks, now)
            securities = securities_as_of(read, now, ids).to_dicts()
            listings = listings_as_of(read, now, ids).to_dicts()
        securities.append({**securities[0], "security_id": extra, "known_at": known})
        return MasterBuild(
            securities=tuple(securities),
            listings=tuple(listings),
            unmatched_snapshot=(),
            missing_benchmarks=(),
            successions=(Succession(CIK, extra, known),),
        ), frozenset()

    conn = duckdb.connect(settings.store.path)
    known = datetime(2024, 1, 2, 21, tzinfo=UTC)
    common = {"known_at": known, "ingested_at": known, "source": "edgar", "provenance": "filing"}
    insert_row(
        conn, "securities", {"security_id": f"{CIK}@2024-01-02", "cik": CIK, "name": "X", **common}
    )
    conn.close()
    monkeypatch.setattr(runner, "EdgarFilingSource", _FakeSource)
    monkeypatch.setattr(runner, "successor_master", built)
    out = runner.run_batch(settings, NOW, limit=10)
    assert out["mismatched_ids"] == [extra]
    assert out["left_out"] == [ACCESSION]
    assert (out["derived"], out["added"]) == (0, 0)


def test_a_disagreeing_id_known_after_the_form25_leaves_it_in(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_resolve` reads only ids known at the Form 25's acceptance: an id on
    one side only, known later, cannot change it, so the Form 25 stays in."""
    later = f"{CIK}@2026-01-05"

    def built(
        settings: Settings, now: datetime, ciks: list[str]
    ) -> tuple[MasterBuild, frozenset[str]]:
        known = datetime(2026, 1, 5, 21, tzinfo=UTC)
        with open_read_only(settings) as read:
            ids = security_ids_for_ciks(read, ciks, now)
            securities = securities_as_of(read, now, ids).to_dicts()
            listings = listings_as_of(read, now, ids).to_dicts()
        securities.append({**securities[0], "security_id": later, "known_at": known})
        return MasterBuild(
            securities=tuple(securities),
            listings=tuple(listings),
            unmatched_snapshot=(),
            missing_benchmarks=(),
        ), frozenset()

    conn = duckdb.connect(settings.store.path)
    known = datetime(2024, 1, 2, 21, tzinfo=UTC)
    common = {"known_at": known, "ingested_at": known, "source": "edgar", "provenance": "filing"}
    insert_row(
        conn, "securities", {"security_id": f"{CIK}@2024-01-02", "cik": CIK, "name": "X", **common}
    )
    conn.close()
    monkeypatch.setattr(runner, "EdgarFilingSource", _FakeSource)
    monkeypatch.setattr(runner, "successor_master", built)
    out = runner.run_batch(settings, NOW, limit=10)
    assert out["mismatched_ids"] == [later]
    assert out["left_out"] == []
    assert (out["derived"], out["added"]) == (1, 1)


def test_a_fenced_successor_cik_leaves_its_form25s_out(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CIK the fetch pass fenced (#3550) has an incomplete scoped build: its
    Form 25s are left out, never resolved against it."""
    conn = duckdb.connect(settings.store.path)
    known = datetime(2024, 1, 2, 21, tzinfo=UTC)
    common = {"known_at": known, "ingested_at": known, "source": "edgar", "provenance": "filing"}
    insert_row(
        conn, "securities", {"security_id": f"{CIK}@2024-01-02", "cik": CIK, "name": "X", **common}
    )
    conn.close()

    def built(
        settings: Settings, now: datetime, ciks: list[str]
    ) -> tuple[MasterBuild, frozenset[str]]:
        with open_read_only(settings) as read:
            ids = security_ids_for_ciks(read, ciks, now)
            master = MasterBuild(
                securities=tuple(securities_as_of(read, now, ids).to_dicts()),
                listings=tuple(listings_as_of(read, now, ids).to_dicts()),
                unmatched_snapshot=(),
                missing_benchmarks=(),
            )
        return master, frozenset({CIK})

    monkeypatch.setattr(runner, "EdgarFilingSource", _FakeSource)
    monkeypatch.setattr(runner, "successor_master", built)
    out = runner.run_batch(settings, NOW, limit=10)
    assert out["left_out"] == [ACCESSION]
    assert (out["derived"], out["added"]) == (0, 0)
