"""A paired 8-A keeps the same class live on its new exchange."""

from datetime import UTC, date, datetime, timedelta

import polars as pl
import pytest

from tradepartner.adapters.filings import DelistingFiling, ExchangeTransferRegistration
from tradepartner.store.delistings import (
    build_delistings,
    derive_listing_ends,
    transfer_listing_rows,
)
from tradepartner.store.master import MasterBuild

AT = datetime(2026, 12, 5, tzinfo=UTC)


@pytest.mark.parametrize(
    ("cik", "ticker", "filed", "registered", "start", "destination"),
    [
        ("0001467858", "GM", date(2026, 11, 16), date(2026, 11, 16), date(2026, 11, 17), "NASDAQ"),
        ("0001585689", "HLT", date(2026, 11, 4), date(2026, 11, 4), date(2026, 11, 5), "NASDAQ"),
        ("0000039263", "CFR", date(2026, 11, 9), date(2026, 11, 9), date(2026, 11, 12), "TXSE"),
    ],
)
def test_real_transfer_shapes_keep_common_live(
    cik: str, ticker: str, filed: date, registered: date, start: date, destination: str
) -> None:
    filing_at = datetime(filed.year, filed.month, filed.day, 20, tzinfo=UTC)
    registration_at = datetime(registered.year, registered.month, registered.day, 21, tzinfo=UTC)
    source_known = datetime(2019, 1, 2, tzinfo=UTC)
    listing = {
        "security_id": cik,
        "ticker": ticker,
        "exchange": "NYSE",
        "class_title": "Common Stock",
        "valid_from": date(2019, 1, 2),
        "known_at": source_known,
        "ingested_at": AT,
        "source": "edgar",
        "provenance": "filing",
        "retracted": False,
    }
    master = MasterBuild(
        securities=({"security_id": cik, "cik": cik, "known_at": listing["known_at"]},),
        listings=(listing,),
        unmatched_snapshot=(),
        missing_benchmarks=(),
    )
    filing = DelistingFiling(cik, "25-NSE", "Common Stock", "NYSE", "form25", filing_at)
    registration = ExchangeTransferRegistration(
        cik, "form25", "registration", registration_at, destination, start, "Common Stock", "NYSE"
    )
    build = build_delistings((filing,), master, ingested_at=AT)
    new_rows = transfer_listing_rows(master, build, (filing,), (registration,), ingested_at=AT)
    assert len(new_rows) == 1
    assert new_rows[0]["known_at"] == max(filing_at, registration_at, source_known)
    before = [row for row in (*master.listings, *new_rows) if row["known_at"] < registration_at]
    assert all(row["exchange"] != destination for row in before)
    ended = derive_listing_ends(
        pl.DataFrame([listing, *new_rows]),
        pl.DataFrame(build.delistings),
        pl.DataFrame(
            {"security_id": [], "session": []},
            schema={"security_id": pl.Utf8, "session": pl.Date},
        ),
        transfer_window_sessions=5,
    )
    assert ended.filter(pl.col("exchange") == "NYSE")["status"].to_list() == ["transferred"]
    assert ended.filter(pl.col("exchange") == destination)["status"].to_list() == ["listed"]


def test_notes_form_25_cannot_create_common_transfer() -> None:
    cik = "0000000001"
    master = MasterBuild(
        securities=({"security_id": cik, "cik": cik, "known_at": AT},),
        listings=(
            {
                "security_id": cik,
                "ticker": "AAA",
                "exchange": "NYSE",
                "class_title": "Common Stock",
                "valid_from": date(2026, 1, 2),
                "known_at": AT,
                "ingested_at": AT,
                "source": "edgar",
                "provenance": "filing",
            },
        ),
        unmatched_snapshot=(),
        missing_benchmarks=(),
    )
    filing = DelistingFiling(cik, "25", "2.375% Notes due 2028", "NYSE", "notes", AT)
    build = build_delistings((filing,), master, ingested_at=AT)
    assert build.delistings == ()
    registration = ExchangeTransferRegistration(
        cik,
        "notes",
        "registration",
        AT,
        "NASDAQ",
        date(2026, 12, 7),
        "2.375% Notes due 2028",
        "NYSE",
    )
    assert transfer_listing_rows(master, build, (filing,), (registration,), ingested_at=AT) == ()


def test_transfer_waits_until_the_copied_listing_is_known() -> None:
    cik = "0000000002"
    filed = datetime(2026, 11, 16, 20, tzinfo=UTC)
    registered = filed + timedelta(hours=1)
    late = registered + timedelta(days=2)
    first = {
        "security_id": cik,
        "ticker": "AAA",
        "exchange": "NYSE",
        "class_title": "Common Stock",
        "valid_from": date(2019, 1, 2),
        "known_at": datetime(2019, 1, 2, tzinfo=UTC),
        "ingested_at": AT,
        "source": "edgar",
        "provenance": "filing",
    }
    later = {**first, "valid_from": date(2020, 1, 2), "known_at": late}
    master = MasterBuild(
        securities=({"security_id": cik, "cik": cik, "known_at": first["known_at"]},),
        listings=(first, later),
        unmatched_snapshot=(),
        missing_benchmarks=(),
    )
    filing = DelistingFiling(cik, "25", "Common Stock", "NYSE", "form25", filed)
    registration = ExchangeTransferRegistration(
        cik,
        "form25",
        "registration",
        registered,
        "NASDAQ",
        date(2026, 11, 17),
        "Common Stock",
        "NYSE",
    )
    build = build_delistings((filing,), master, ingested_at=AT)
    rows = transfer_listing_rows(master, build, (filing,), (registration,), ingested_at=AT)
    assert len(rows) == 1
    assert rows[0]["known_at"] == late


def test_same_accession_transfer_only_creates_the_registered_class() -> None:
    cik = "0000000003"
    accepted = datetime(2026, 11, 16, 20, tzinfo=UTC)
    base = {
        "ticker": "AAA",
        "exchange": "NYSE",
        "valid_from": date(2019, 1, 2),
        "known_at": datetime(2019, 1, 2, tzinfo=UTC),
        "ingested_at": AT,
        "source": "edgar",
        "provenance": "filing",
    }
    common = {**base, "security_id": cik, "class_title": "Common Stock"}
    preferred = {
        **base,
        "security_id": f"{cik}:preferred-stock",
        "ticker": "AAA.P",
        "class_title": "Preferred Stock",
    }
    master = MasterBuild(
        securities=(
            {"security_id": cik, "cik": cik, "known_at": base["known_at"]},
            {"security_id": preferred["security_id"], "cik": cik, "known_at": base["known_at"]},
        ),
        listings=(common, preferred),
        unmatched_snapshot=(),
        missing_benchmarks=(),
    )
    filings = (
        DelistingFiling(cik, "25", "Common Stock", "NYSE", "same-accession", accepted),
        DelistingFiling(cik, "25", "Preferred Stock", "NYSE", "same-accession", accepted),
    )
    registration = ExchangeTransferRegistration(
        cik,
        "same-accession",
        "registration",
        accepted + timedelta(hours=1),
        "NASDAQ",
        date(2026, 11, 17),
        "Common Stock",
        "NYSE",
    )
    build = build_delistings(filings, master, ingested_at=AT)
    assert len(build.delistings) == 2
    rows = transfer_listing_rows(master, build, filings, (registration,), ingested_at=AT)
    assert [row["security_id"] for row in rows] == [cik]
