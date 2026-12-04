"""Officer titles survive Form 4 parsing, storage, and point-in-time reads."""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zipfile import ZipFile

from tradepartner.adapters.edgar import parse_form4
from tradepartner.adapters.edgar_insider_bulk import read_insider_bulk
from tradepartner.adapters.filings import SecFormFiling
from tradepartner.config import Settings
from tradepartner.ingest import write_sec_form_accession
from tradepartner.picks.pack import Form4Row, insider_net
from tradepartner.repair_form4_officer_titles import build_manifest, repair_form4_officer_titles
from tradepartner.store import registry
from tradepartner.store.asof import sec_form4_transactions_as_of
from tradepartner.store.db import insert_row, open_for_write
from tradepartner.store.schema import init_schema

XML = Path("tests/fixtures/edgar/sec_forms/form4_purchase_gift_indirect.xml").read_text()


def test_xml_title_and_empty_title() -> None:
    with_title = XML.replace(
        "<officerTitle>CEO</officerTitle>",
        "<officerTitle>  Chief Executive Officer  </officerTitle>",
        1,
    )
    assert parse_form4(with_title).transactions[0].officer_title == "Chief Executive Officer"
    assert (
        parse_form4(XML.replace("<officerTitle>CEO</officerTitle>", ""))
        .transactions[0]
        .officer_title
        is None
    )


def test_bulk_reporting_owner_title(tmp_path: Path) -> None:
    directory = Path("tests/fixtures/edgar/sec_forms/insider_bulk_2026q1")
    archive_path = tmp_path / "bulk.zip"
    with ZipFile(archive_path, "w") as archive:
        for table in ("SUBMISSION", "REPORTINGOWNER", "NONDERIV_TRANS"):
            archive.write(directory / f"{table}.tsv", f"{table}.tsv")
    bulk = read_insider_bulk(archive_path)
    assert any(
        transaction.officer_title == "President & COO"
        for filing in bulk.accessions.values()
        for transaction in filing.transactions
    )


def test_desk_counts_only_open_market_officer_buys() -> None:
    traded = date(2025, 3, 3)
    rows = [
        Form4Row("ceo", "P", "A", 10, 2, traded, "CEO"),
        Form4Row("cfo", "P", "A", 10, 2, traded, "Chief Financial Officer"),
        Form4Row("director", "P", "A", 10, 2, traded, None),
        Form4Row("ceo", "S", "D", 10, 2, traded, "CEO"),
    ]
    result = insider_net(rows, date(2025, 3, 5))
    assert result["ceo_buys_90d"] == 1
    assert result["cfo_buys_90d"] == 1


def test_fresh_store_and_asof_title(settings: Settings) -> None:
    settings = settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_read_enabled": True})}
    )
    with open_for_write(settings) as conn:
        init_schema(conn)
        assert "officer_title" in {
            row[1] for row in conn.execute("PRAGMA table_info('sec_form4_transactions')").fetchall()
        }
        known = datetime(2025, 3, 5, tzinfo=UTC)
        parsed = parse_form4(
            XML.replace(
                "<officerTitle>CEO</officerTitle>",
                "<officerTitle>Chief Executive Officer</officerTitle>",
            )
        )
        filing = SecFormFiling(
            "0000000001-25-000001",
            "4",
            known,
            known.date(),
            (parsed.issuer_cik,),
            parsed.filer_ciks,
            parsed.transactions,
        )
        write_sec_form_accession(conn, filing, ingested_at=known)
        no_title = parse_form4(XML.replace("<officerTitle>CEO</officerTitle>", ""))
        write_sec_form_accession(
            conn,
            SecFormFiling(
                "0000000001-25-000002",
                "4",
                known,
                known.date(),
                (no_title.issuer_cik,),
                no_title.filer_ciks,
                no_title.transactions,
            ),
            ingested_at=known,
        )
        assert sec_form4_transactions_as_of(
            conn, known - timedelta(microseconds=1), settings=settings
        ).is_empty()
        rows = sec_form4_transactions_as_of(conn, known, settings=settings)
        assert set(rows["officer_title"].to_list()) == {"Chief Executive Officer", None}


def test_migrated_store_matches_fresh(settings: Settings) -> None:
    with open_for_write(settings) as conn:
        init_schema(conn)
        fresh = conn.execute("PRAGMA table_info('sec_form4_transactions')").fetchall()
        conn.execute("ALTER TABLE sec_form4_transactions DROP COLUMN officer_title")
        conn.execute("DELETE FROM schema_version WHERE version = 50")
        init_schema(conn)
        assert conn.execute("PRAGMA table_info('sec_form4_transactions')").fetchall() == fresh


def test_cached_xml_backfill_changes_only_title(settings: Settings, tmp_path: Path) -> None:
    accession = "0000000001-25-000001"
    xml_path = tmp_path / "filing.xml"
    xml_path.write_text(XML)
    transactions = parse_form4(XML).transactions
    transaction = transactions[0]
    known = datetime(2025, 3, 5, tzinfo=UTC)
    with open_for_write(settings) as conn:
        init_schema(conn)
        insert_row(
            conn,
            "sec_form4_transactions",
            {
                "accession": accession,
                **asdict(transaction),
                "officer_title": None,
                "accepted_at": known,
                "known_at": known,
                "ingested_at": known,
                "source": "sec_form4_xml",
                "provenance": "filing",
            },
        )
        insert_row(
            conn,
            "sec_form4_transactions",
            {
                "accession": accession,
                **asdict(transactions[1]),
                "accepted_at": known,
                "known_at": known,
                "ingested_at": known,
                "source": "sec_form4_xml",
                "provenance": "filing",
            },
        )
        registry.open_data_release(
            conn, conn, name="titles-3973", backup_path="b.duckdb", reason="#3973"
        )
        before = conn.execute("SELECT * FROM sec_form4_transactions ORDER BY line_no").fetchall()
    manifest = tmp_path / "officer-titles.json"
    summary = build_manifest(settings, [], {accession: xml_path}, manifest)
    assert summary["would_fill"] == 1
    assert repair_form4_officer_titles(settings, manifest, "titles-3973", 1) == 1
    with open_for_write(settings) as conn:
        assert (
            conn.execute("SELECT * FROM sec_form4_transactions ORDER BY line_no").fetchall()
            == before
        )
    assert repair_form4_officer_titles(settings, manifest, "titles-3973", 1, apply=True) == 1
    with open_for_write(settings) as conn:
        after = conn.execute("SELECT * FROM sec_form4_transactions ORDER BY line_no").fetchall()
        columns = [
            column[0] for column in conn.execute("SELECT * FROM sec_form4_transactions").description
        ]
    assert after[1] == before[1]
    assert {
        name: value
        for name, value in zip(columns, after[0], strict=True)
        if name not in ("officer_title", "ingested_at")
    } == {
        name: value
        for name, value in zip(columns, before[0], strict=True)
        if name not in ("officer_title", "ingested_at")
    }
    assert after[0][columns.index("officer_title")] == "CEO"
    assert after[0][columns.index("ingested_at")] > known


def _buy(filer: str, title: str | None) -> Form4Row:
    return Form4Row(filer, "P", "A", 10, 2, date(2025, 3, 3), title)


def test_title_matching_is_conservative() -> None:
    cases = {
        "Chief Executive Officer": 1,
        "CEO": 1,
        "ceo": 1,
        "C.E.O.": 1,
        "President & CEO": 1,
        "Chief  Executive  Officer, Director": 1,
        "Chief Executive Officer and President": 1,
        "Co-CEO": 0,
        "Former CEO": 0,
        "Interim CEO": 0,
        "CEO of Subsidiary X": 0,
        "Assistant to the CEO": 0,
        "Principal Financial Officer": 0,
        "": 0,
        None: 0,
    }
    for title, expected in cases.items():
        result = insider_net([_buy("a", title)], date(2025, 3, 5))
        assert result["ceo_buys_90d"] == expected, title
    for title, expected in {"EVP & CFO": 1, "Chief Financial Officer and Treasurer": 1}.items():
        assert insider_net([_buy("a", title)], date(2025, 3, 5))["cfo_buys_90d"] == expected


def test_counts_distinct_buyers_and_flags_untitled() -> None:
    rows = [_buy("a", "CEO"), _buy("a", "CEO"), _buy("b", None), _buy("c", "")]
    result = insider_net(rows, date(2025, 3, 5))
    assert result["ceo_buys_90d"] == 1
    assert result["untitled_buys_90d"] == 2


def test_title_is_outside_compare_and_digest() -> None:
    from dataclasses import replace

    from tradepartner.adapters.form4_archive import row_digest
    from tradepartner.adapters.form4_route import rows_agree

    row = parse_form4(XML).transactions[0]
    assert rows_agree([row], [replace(row, officer_title=None)])
    stored = {"a": 1, "ingested_at": 1}
    assert row_digest(stored) == row_digest({**stored, "officer_title": None})
    assert row_digest(stored) == row_digest({**stored, "officer_title": "CEO"})


def test_version_50_migrates_a_version_49_store_keeping_rows(settings: Settings) -> None:
    from tradepartner.store import schema

    known = datetime(2025, 3, 5, tzinfo=UTC)
    transaction = parse_form4(XML).transactions[0]
    with open_for_write(settings) as conn:
        init_schema(conn)
        insert_row(
            conn,
            "sec_form4_transactions",
            {
                "accession": "0000000001-25-000001",
                **asdict(transaction),
                "officer_title": None,
                "accepted_at": known,
                "known_at": known,
                "ingested_at": known,
                "source": "sec_form4_xml",
                "provenance": "filing",
            },
        )
        conn.execute("ALTER TABLE sec_form4_transactions DROP COLUMN officer_title")
        conn.execute("DELETE FROM schema_version")
        conn.execute("INSERT INTO schema_version VALUES (49, TIMESTAMPTZ '2026-12-01 00:00:00+00')")
        before = conn.execute("SELECT * FROM sec_form4_transactions").fetchall()
        assert schema.stored_version(conn) == schema._PRE_FORM4_OFFICER_TITLE_VERSION == 49
        init_schema(conn)
        init_schema(conn)
        after = conn.execute("SELECT * FROM sec_form4_transactions").fetchall()
        assert [row[:-1] for row in after] == before
        assert after[0][-1] is None
        assert conn.execute("SELECT max(version) FROM schema_version").fetchone() == (50,)
        assert conn.execute(
            "SELECT count(*) FROM schema_version WHERE version = 50"
        ).fetchone() == (1,)


def test_rederive_ignores_the_title_column() -> None:
    from tradepartner.store import raw_rederive

    assert "officer_title" not in raw_rederive._FORM4_FIELDS
