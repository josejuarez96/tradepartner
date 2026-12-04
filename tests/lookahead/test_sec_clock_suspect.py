"""A clock-suspect ownership filing is invisible before its filing date's close (#3864)."""

from datetime import UTC, date, datetime, timedelta

import duckdb

from tradepartner.config import EventsConfig, Settings
from tradepartner.store import asof, schema
from tradepartner.store.sec_clock import effective_known_at

SETTINGS = Settings(_env_file=None, events=EventsConfig(sec_forms_read_enabled=True))
# Filed Wed 2026-10-28, but stamped 2026-10-27 15:00 UTC (11:00 New York the day before).
FILED = date(2026, 10, 28)
SUSPECT_AT = datetime(2026, 10, 27, 15, 0, tzinfo=UTC)
GOOD_AT = datetime(2026, 10, 27, 15, 0, tzinfo=UTC)


def _store(accepted: datetime, filed: date, accession: str = "a1") -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    conn.execute(
        "INSERT INTO sec_filing_events VALUES "
        "(?, '4', ?, ?, 'issuer', 'owner', ?, ?, 'edgar', 'filing')",
        [accession, accepted, filed, accepted, accepted],
    )
    conn.execute(
        "INSERT INTO sec_form4_transactions VALUES (" + ", ".join(["?"] * 23) + ")",
        [
            *[accession, "issuer", "owner", 0, False, True, False, False],
            *[accepted.date(), None, "P", "A", 10, 2, 10, "D", "Common", None],
            *[accepted, accepted, accepted, "edgar", "filing"],
        ],
    )
    return conn


def test_effective_known_at_rules() -> None:
    close = datetime(2026, 10, 29, 2, 0, tzinfo=UTC)  # 22:00 New York (EDT) on FILED
    assert effective_known_at(SUSPECT_AT, FILED) == close
    assert effective_known_at(SUSPECT_AT, date(2026, 10, 27)) == SUSPECT_AT  # not suspect
    late = datetime(2026, 10, 29, 3, 0, tzinfo=UTC)  # 23:00 NY on 10-28, dated 10-27: late
    assert effective_known_at(late, date(2026, 10, 27)) == late  # close of 10-27 is earlier
    sat = date(2026, 10, 31)  # a filing date that is not a session: next session's close
    assert effective_known_at(SUSPECT_AT, sat) == datetime(
        2026, 11, 3, 3, 0, tzinfo=UTC
    )  # 22:00 EST


def test_filing_dates_outside_the_calendar_never_crash_a_read() -> None:
    old = date(1980, 1, 2)
    odd = datetime(1980, 1, 1, 15, 0, tzinfo=UTC)  # stamped a day early: needs the calendar
    late = datetime(1980, 1, 4, 15, 0, tzinfo=UTC)  # accepted after its filing date: suspect
    assert effective_known_at(odd, old) == odd
    assert effective_known_at(late, old) == late
    conn = _store(odd, old)
    assert len(asof.sec_filing_events_as_of(conn, odd, ["4"], settings=SETTINGS)) == 1
    asof.sec_form4_transactions_as_of(conn, odd, settings=SETTINGS)  # no DateOutOfBounds


def test_suspect_rows_invisible_before_filing_date_close() -> None:
    conn = _store(SUSPECT_AT, FILED)
    close = datetime(2026, 10, 29, 2, 0, tzinfo=UTC)  # 22:00 New York (EDT) on FILED
    before = close - timedelta(minutes=1)
    for t in (SUSPECT_AT, before):
        assert asof.sec_filing_events_as_of(conn, t, ["4"], settings=SETTINGS).is_empty()
        assert asof.sec_form4_transactions_as_of(conn, t, settings=SETTINGS).is_empty()
        rows, excluded = asof.sec_form4_transactions_as_of(
            conn, t, settings=SETTINGS, with_excluded_count=True
        )
        assert rows.is_empty() and excluded == 0
    events = asof.sec_filing_events_as_of(conn, close, ["4"], settings=SETTINGS)
    f4 = asof.sec_form4_transactions_as_of(conn, close, settings=SETTINGS)
    assert events["known_at"].to_list() == [close] == f4["known_at"].to_list()
    assert events["accepted_at"].to_list() == [SUSPECT_AT]  # the stored stamp is untouched


def test_non_suspect_row_keeps_its_acceptance_instant() -> None:
    conn = _store(GOOD_AT, date(2026, 10, 27))
    assert len(asof.sec_filing_events_as_of(conn, GOOD_AT, ["4"], settings=SETTINGS)) == 1
    assert len(asof.sec_form4_transactions_as_of(conn, GOOD_AT, settings=SETTINGS)) == 1


def test_health_counts_suspect_rows() -> None:
    conn = _store(SUSPECT_AT, FILED)
    assert asof.count_clock_suspect_sec_forms(conn) == {
        "sec_filing_events": 1,
        "sec_form4_transactions": 1,
    }
