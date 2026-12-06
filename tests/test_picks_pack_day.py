"""The pack's day columns, screen, sector, insider flow, staleness and statement trend (#3970).

Every column has a look-ahead test: a row known one second after the pack's as-of instant
(23:59:59 UTC on the as-of day) must not show."""

from __future__ import annotations

import csv
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest
from test_picks import _store_with_bars

from tradepartner.config import Settings
from tradepartner.picks import pack_cmd
from tradepartner.picks.pack import (
    Form4Row,
    PackConfig,
    ScreenRow,
    candidate_screen,
    exhausted,
    gap,
    insider_flow,
    quarter_trend,
    sic_division,
    staleness,
)
from tradepartner.store.statement_derivation import DerivedFact

DAY = date(2026, 12, 10)
EARLY = datetime(2020, 1, 1, tzinfo=UTC)
JUST_AFTER = datetime(2026, 12, 11, 0, 0, 0, tzinfo=UTC)  # one second after 23:59:59 on DAY
NOW = datetime(2026, 12, 12, 12, tzinfo=UTC)


def _settings(tmp_path: Path, forms: bool = True) -> Settings:
    return Settings(
        _env_file=None,
        store={"path": str(tmp_path / "s.duckdb")},
        events={"sec_forms_read_enabled": forms},
    )


def _build(st: Settings) -> None:
    _store_with_bars(st, ["AAA"], days=36)
    with duckdb.connect(st.store.path) as conn:
        conn.execute(
            "UPDATE prices_daily SET open = 55, close = 60, volume = 5000000 "
            "WHERE session = '2026-12-10'"
        )
        conn.execute(
            "INSERT INTO securities (security_id, cik, name, known_at, ingested_at, source, "
            "provenance) VALUES ('AAA', '0001', 'Aaa Inc', ?, ?, 'x', 'snapshot')",
            [EARLY, EARLY],
        )


def _run(st: Settings, tmp_path: Path) -> tuple[dict[str, str], str]:
    out = tmp_path / "pack.csv"
    pack_cmd.pack_picks(
        settings=lambda: st, clock=lambda: NOW, as_of=str(DAY), out=out, ticker=None,
        echo=lambda _: None, book="fast",
    )  # fmt: skip
    return next(csv.DictReader(out.open())), out.with_suffix(".md").read_text()


def test_day_columns_and_the_screen(tmp_path: Path) -> None:
    st = _settings(tmp_path)
    _build(st)
    row, md = _run(st, tmp_path)
    assert float(row["ret_1d"]) == pytest.approx(0.2)
    assert float(row["gap"]) == pytest.approx(0.1)
    assert float(row["volume_ratio"]) == pytest.approx(5.0)
    assert row["screen_rank"] == "1"
    assert "## Candidate screen" in md and "| 1 | AAA | move+volume | +20.0% | +10.0% | 5.0x" in md


def test_day_columns_never_use_a_bar_known_after_as_of(tmp_path: Path) -> None:
    st = _settings(tmp_path)
    _build(st)
    with duckdb.connect(st.store.path) as conn:  # the previous session's bar lands late
        conn.execute(
            "UPDATE prices_daily SET known_at = ?, ingested_at = ? WHERE session = '2026-12-09'",
            [JUST_AFTER, JUST_AFTER],
        )
    row, _ = _run(st, tmp_path)
    assert row["ret_1d"] == "" and row["gap"] == "" and row["volume_ratio"] == ""
    with duckdb.connect(st.store.path) as conn:  # the day's own bar lands late: no row at all
        conn.execute(
            "UPDATE prices_daily SET known_at = ?, ingested_at = ? WHERE session = '2026-12-10'",
            [JUST_AFTER, JUST_AFTER],
        )
    out = tmp_path / "p2.csv"
    pack_cmd.pack_picks(
        settings=lambda: st, clock=lambda: NOW, as_of=str(DAY), out=out, ticker=None,
        echo=lambda _: None, book="fast",
    )  # fmt: skip
    assert list(csv.DictReader(out.open())) == []


def _ev(conn: duckdb.DuckDBPyConnection, acc: str, known: datetime) -> None:
    conn.execute(
        "INSERT INTO filing_events VALUES ('0001', ?, '8-K', '2.02', ?, ?, ?, 'x', 'filing')",
        [acc, known, known, known],
    )


def test_n_8k_today_counts_after_the_previous_close_and_not_later(tmp_path: Path) -> None:
    st = _settings(tmp_path)
    _build(st)
    with duckdb.connect(st.store.path) as conn:
        _ev(conn, "a-old", datetime(2026, 12, 9, 15, tzinfo=UTC))  # before the previous close
        _ev(conn, "a-after-close", datetime(2026, 12, 9, 22, tzinfo=UTC))
        _ev(conn, "a-today", datetime(2026, 12, 10, 13, tzinfo=UTC))
        _ev(conn, "a-future", JUST_AFTER)
    row, md = _run(st, tmp_path)
    assert row["n_8k_today"] == "2" and row["n_8k_30d"] == "3"
    assert "come from: filing_events" in md


def test_n_8k_falls_back_to_the_filing_index_counts_and_says_so(tmp_path: Path) -> None:
    st = _settings(tmp_path)
    _build(st)
    with duckdb.connect(st.store.path) as conn:
        for acc, known in (
            ("i-today", datetime(2026, 12, 10, 13, tzinfo=UTC)),
            ("i-f", JUST_AFTER),
        ):
            conn.execute(
                "INSERT INTO filing_index (cik, accession, form, company_name, filed_on, "
                "accepted_at, listed_on, known_at, ingested_at, source, provenance) "
                "VALUES ('0001', ?, '8-K', 'Aaa', ?, ?, ?, ?, ?, 'x', 'filing')",
                [acc, known.date(), known, known.date(), known, known],
            )
    row, md = _run(st, tmp_path)
    assert row["n_8k_today"] == "1" and row["items_8k_30d"] == ""
    assert "counts only" in md and "8-K (items not stored)" in md


def test_sic_is_the_one_known_by_as_of(tmp_path: Path) -> None:
    st = _settings(tmp_path)
    _build(st)
    with duckdb.connect(st.store.path) as conn:
        for sic, known in ((7372, EARLY), (2834, JUST_AFTER)):
            conn.execute(
                "INSERT INTO classifications (security_id, sic, security_type, rule, known_at, "
                "ingested_at, source, provenance) VALUES ('AAA', ?, 'common', 'r', ?, ?, 'x', "
                "'snapshot')",
                [sic, known, known],
            )
    row, _ = _run(st, tmp_path)
    assert row["sic"] == "7372" and row["sic_division"] == "services"


def _f4(
    conn: duckdb.DuckDBPyConnection,
    acc: str,
    code: str,
    ad: str,
    tdate: str,
    known: datetime,
    form: str = "4",
):
    conn.execute(
        "INSERT INTO sec_form4_transactions VALUES (?, '0001', 'ins1', 0, TRUE, FALSE, FALSE, "
        "FALSE, ?, NULL, ?, ?, 100, 10, NULL, 'D', 'Common', NULL, ?, ?, ?, 'x', 'filing')",
        [acc, tdate, code, ad, known, known, known],
    )
    conn.execute(
        "INSERT INTO sec_filing_events VALUES (?, ?, ?, ?, '0001', 'ins1', ?, ?, 'x', 'filing')",
        [acc, form, known, tdate, known, known],
    )


def test_insider_flow_windows_freshness_and_no_look_ahead(tmp_path: Path) -> None:
    st = _settings(tmp_path)
    _build(st)
    with duckdb.connect(st.store.path) as conn:
        _f4(conn, "b", "P", "A", "2026-12-09", datetime(2026, 12, 9, 15, tzinfo=UTC))
        _f4(conn, "s-old", "S", "D", "2026-11-20", datetime(2026, 11, 21, 15, tzinfo=UTC))
        _f4(conn, "s-future", "S", "D", "2026-12-10", JUST_AFTER)
    row, md = _run(st, tmp_path)
    assert float(row["insider_buy_usd_5d"]) == 1000.0 and float(row["insider_sell_usd_5d"]) == 0
    assert float(row["insider_buy_usd_30d"]) == 1000.0
    assert float(row["insider_sell_usd_30d"]) == 1000.0  # the 11-20 sale, not the future one
    assert row["form4_latest_known_at"] == "2026-12-09" and row["form4_stale"] == ""
    assert "STALE" not in md.split("sec_form4_transactions:")[1].splitlines()[0]


def test_a_form4_amendment_is_not_counted_as_a_second_trade(tmp_path: Path) -> None:
    """A 4/A restates its original's lines; counting both doubles the insider flow
    (explore/frame.py already reads originals only)."""
    st = _settings(tmp_path)
    _build(st)
    with duckdb.connect(st.store.path) as conn:
        _f4(conn, "b", "P", "A", "2026-12-09", datetime(2026, 12, 9, 15, tzinfo=UTC))
        known = datetime(2026, 12, 10, 15, tzinfo=UTC)
        conn.execute(  # the 4/A copy of the same purchase
            "INSERT INTO sec_form4_transactions VALUES ('b-amend', '0001', 'ins1', 0, TRUE, "
            "FALSE, FALSE, FALSE, '2026-12-09', NULL, 'P', 'A', 100, 10, NULL, 'D', 'Common', "
            "'2026-12-09', ?, ?, ?, 'x', 'filing')",
            [known, known, known],
        )
        conn.execute(
            "INSERT INTO sec_filing_events VALUES ('b-amend', '4/A', ?, '2026-12-09', '0001', "
            "'ins1', ?, ?, 'x', 'filing')",
            [known, known, known],
        )
    row, _ = _run(st, tmp_path)
    assert float(row["insider_buy_usd_5d"]) == 1000.0
    assert float(row["insider_net_shares_30d"]) == 100.0
    assert float(row["insider_net_usd_90d"]) == 1000.0


def test_a_4a_with_no_original_date_is_not_counted_as_a_second_trade(tmp_path: Path) -> None:
    """The filing's form type says 4/A; `dateOfOriginalSubmission` may be missing (#4107)."""
    st = _settings(tmp_path)
    _build(st)
    with duckdb.connect(st.store.path) as conn:
        _f4(conn, "b", "P", "A", "2026-12-09", datetime(2026, 12, 9, 15, tzinfo=UTC))
        known = datetime(2026, 12, 10, 15, tzinfo=UTC)
        _f4(conn, "b-amend", "P", "A", "2026-12-09", known, form="4/A")
    row, _ = _run(st, tmp_path)
    assert float(row["insider_buy_usd_5d"]) == 1000.0
    assert float(row["insider_net_shares_30d"]) == 100.0
    assert float(row["insider_net_usd_90d"]) == 1000.0


def test_old_form4_data_is_marked_stale(tmp_path: Path) -> None:
    st = _settings(tmp_path)
    _build(st)
    with duckdb.connect(st.store.path) as conn:
        _f4(conn, "b", "P", "A", "2026-10-30", datetime(2026, 10, 31, 15, tzinfo=UTC))
    row, md = _run(st, tmp_path)
    assert row["form4_latest_known_at"] == "2026-10-31" and row["form4_stale"] == "stale"
    assert "STALE" in md.split("sec_form4_transactions:")[1].splitlines()[0]


def test_a_statement_known_at_is_dated_in_utc_not_the_shell(tmp_path: Path) -> None:
    """#4163 nit: a statement fact's `_known_at` column is the UTC date. A fact known at
    2026-10-16 01:30 UTC is 2026-10-15 21:30 in New York; `known_at.date()` (a naive date from
    the shell-local datetime) would say 2026-10-15, the wrong day."""
    st = _settings(tmp_path)
    _build(st)
    known = datetime(2026, 10, 16, 1, 30, tzinfo=UTC)
    with duckdb.connect(st.store.path) as conn:
        _fact(conn, "revenue", "2026-07-01", "2026-09-29", 120.0, known)
        _fact(conn, "revenue", "2026-04-01", "2026-06-28", 100.0, datetime(2026, 7, 15, tzinfo=UTC))
    row, _ = _run(st, tmp_path)
    assert row["revenue_quarter_known_at"] == "2026-10-16", row["revenue_quarter_known_at"]


def _fact(conn: duckdb.DuckDBPyConnection, name: str, start: str, end: str, v: float, known):
    conn.execute(
        "INSERT INTO statement_facts VALUES ('0001', ?, 'tag', ?, ?, 90, ?, 'USD', '10-Q', ?, "
        "'reported', FALSE, ?, ?, 'x', 'filing')",
        [name, start, end, v, f"{name}-{end}", known, known],
    )


def test_statement_trend_uses_known_quarters_and_missing_facts_stay_blank(tmp_path: Path) -> None:
    st = _settings(tmp_path)
    _build(st)
    k1, k2 = datetime(2026, 7, 15, tzinfo=UTC), datetime(2026, 10, 15, tzinfo=UTC)
    with duckdb.connect(st.store.path) as conn:
        for name, a, b, c in (("revenue", 100, 120, 999), ("operating_cash_flow", 50, 30, 777)):
            _fact(conn, name, "2026-04-01", "2026-06-29", a, k1)
            _fact(conn, name, "2026-06-30", "2026-09-28", b, k2)
            _fact(conn, name, "2026-09-29", "2026-12-27", c, JUST_AFTER)  # not known yet
    row, md = _run(st, tmp_path)
    assert float(row["revenue_qoq"]) == pytest.approx(0.2)
    assert float(row["operating_cash_flow_qoq_change"]) == -20.0
    assert row["net_income_quarter"] == "" and row["eps_diluted_annual"] == ""  # never 0
    assert "net_income" in md.split("not in the store at all:")[1].splitlines()[0]


def test_pure_pieces() -> None:
    assert gap({date(2026, 12, 10): 55.0}, {date(2026, 12, 9): 50.0}, DAY) == pytest.approx(0.1)
    assert gap({date(2026, 12, 10): 55.0}, {date(2026, 12, 8): 50.0}, DAY) is None  # gap in bars
    assert exhausted(-0.01, 0.8, 0.02, 0.5) == "exhausted"
    assert exhausted(-0.2, 0.8, 0.02, 0.5) == "" and exhausted(None, 0.8, 0.02, 0.5) == ""
    assert exhausted(0.0, 0.4, 0.02, 0.5) == ""
    assert sic_division(7372) == "services" and sic_division(2834) == "manufacturing"
    assert sic_division(None) == "" and sic_division(6770) == "finance/insurance/real estate"
    assert staleness(None, DAY, 7) == ("none", True)
    assert staleness(datetime(2026, 12, 3, 9, tzinfo=UTC), DAY, 7) == ("2026-12-03", False)
    assert staleness(datetime(2026, 12, 2, 9, tzinfo=UTC), DAY, 7) == ("2026-12-02", True)
    rows = [
        Form4Row("f", "P", "A", 10, 2.0, date(2026, 12, 9)),
        Form4Row("f", "S", "D", 5, 2.0, date(2026, 12, 11)),  # after as-of
        Form4Row("f", "A", "A", 99, 2.0, date(2026, 12, 9)),  # not open-market
    ]
    assert insider_flow(rows, DAY, 5) == {"insider_buy_usd_5d": 20.0, "insider_sell_usd_5d": 0.0}


def test_screen_takes_the_biggest_in_each_list_and_ties_break_on_ticker() -> None:
    rows = [
        ScreenRow("A", 0.01, 1.0, 0), ScreenRow("B", -0.30, 1.1, 1), ScreenRow("C", 0.05, 9.0, 0),
        ScreenRow("D", 0.20, 1.0, 2), ScreenRow("E", None, None, 0), ScreenRow("F", 0.2, 1.0, 0),
    ]  # fmt: skip
    got = candidate_screen(rows, 1)
    assert got == [("B", "move+8-K"), ("C", "volume")]
    assert [t for t, _ in candidate_screen(rows, 2)] == ["B", "D", "C"]
    assert PackConfig().screen_per_list == 25


def test_quarter_trend_needs_two_abutting_quarters() -> None:
    def q(end: date, start: date, v: float | None) -> DerivedFact:
        return DerivedFact("revenue", v, start, end, 90, "quarter", EARLY)

    a = q(date(2026, 6, 30), date(2026, 4, 1), 100.0)
    b = q(date(2026, 9, 30), date(2026, 7, 1), 120.0)
    assert quarter_trend([a, b], "revenue") == (120.0, 100.0)
    gapped = q(date(2026, 9, 30), date(2026, 7, 15), 120.0)
    assert quarter_trend([a, gapped], "revenue") is None
    assert quarter_trend([a], "revenue") is None
    older = q(date(2026, 3, 31), date(2026, 1, 1), 90.0)
    assert (
        quarter_trend([older, a, q(date(2026, 9, 30), date(2026, 7, 1), None)], "revenue") is None
    )
    assert quarter_trend([a, q(date(2026, 9, 30), date(2026, 7, 1), None)], "revenue") is None


def test_the_pack_builds_from_a_new_york_shell_with_borrow_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4140: the desk runs `picks pack` from a New York-time shell. The pack's connection
    pins the session to UTC, so a stored borrow snapshot (with its `ok` assets run) reads
    and the pack builds instead of raising a polars time-zone `TypeError`."""
    import time

    st = _settings(tmp_path)
    _build(st)
    known = datetime(2026, 12, 4, 22, 10, tzinfo=UTC)
    with duckdb.connect(st.store.path) as conn:
        conn.execute(
            "INSERT INTO borrow_status VALUES ('id-AAA', 'AAA', 'NYSE', 'active', TRUE, TRUE, "
            "TRUE, FALSE, 'x', TRUE, TRUE, ?, ?, 'x', 'snapshot')",
            [known, known],
        )
        conn.execute(
            "INSERT INTO ingestion_runs (run_id, started_at, finished_at, status, source, mode, "
            "rows_added, chunk_cursor, message) VALUES ('r1', ?, ?, 'ok', 'alpaca_assets', "
            "'daily', 1, ?, 'x')",
            [known, known, known.isoformat()],
        )
    zones: list[str] = []
    real = pack_cmd.borrow_status_as_of

    def spy(conn: duckdb.DuckDBPyConnection, *args: Any, **kwargs: Any) -> Any:
        zones.append(str(conn.execute("SELECT current_setting('TimeZone')").fetchone()[0]))  # type: ignore[index]
        return real(conn, *args, **kwargs)

    monkeypatch.setattr(pack_cmd, "borrow_status_as_of", spy)
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        row, _ = _run(st, tmp_path)
    finally:
        monkeypatch.undo()
        time.tzset()
    assert zones == ["UTC"]  # the pack's own connection is pinned, not only the reader
    assert row["shortable"] == "True" and row["easy_to_borrow"] == "False"


def _index(
    conn: duckdb.DuckDBPyConnection,
    cik: str,
    acc: str,
    form: str,
    at: datetime,
    known: datetime | None = None,
) -> None:
    known = known or at
    conn.execute(
        "INSERT INTO filing_index (cik, accession, form, company_name, filed_on, accepted_at, "
        "listed_on, known_at, ingested_at, source, provenance) "
        "VALUES (?, ?, ?, 'x', ?, ?, ?, ?, ?, 'x', 'filing')",
        [cik, acc, form, at.date(), at, known.date(), known, known],
    )


def _sec_event(
    conn: duckdb.DuckDBPyConnection,
    acc: str,
    form: str,
    accepted: datetime,
    filed: date,
    subject: str = "0001",
) -> None:
    conn.execute(
        "INSERT INTO sec_filing_events VALUES (?, ?, ?, ?, ?, '0000000999', ?, ?, 'x', 'filing')",
        [acc, form, accepted, filed, subject, accepted, accepted],
    )


def _run_states(st: Settings, tmp_path: Path) -> tuple[str, str, str]:
    out = tmp_path / "pack.csv"
    pack_cmd.pack_picks(
        settings=lambda: st, clock=lambda: NOW, as_of=str(DAY), out=out, ticker=None,
        echo=lambda _: None, book="fast",
    )  # fmt: skip
    return (
        next(csv.DictReader(out.open())).get("n_13d_90d", ""),
        out.with_suffix(".md").read_text(),
        out.with_suffix(".columns.md").read_text(),
    )


def test_the_13d_staleness_read_runs_with_the_reader_on(tmp_path: Path) -> None:
    """#4163: the pack's 13d staleness read (in `_source_states`) must run with
    `events.sec_forms_read_enabled` on. #4113 removed `_13D` and this read kept using it, a
    NameError on main before #4160: a missing name and a stale/source note must never look
    the same, so a row known by the as-of day must give the column no STALE / SOURCE OFF note."""
    st = _settings(tmp_path, forms=True)
    _build(st)
    with duckdb.connect(st.store.path) as conn:
        _sec_event(conn, "0000000999-26-000001", "SC 13D", datetime(2026, 12, 9, 15, tzinfo=UTC),
                   date(2026, 12, 9))  # fmt: skip
    n, _, full = _run_states(st, tmp_path)
    assert n == "1"
    line = next(ln for ln in full.splitlines() if ln.startswith("- n_13d_90d "))
    assert "STALE" not in line and "SOURCE OFF" not in line, line


def test_the_13d_staleness_read_flags_an_old_row(tmp_path: Path) -> None:
    """#4163, the other half: with the reader on, the same read says STALE for an old row."""
    st = _settings(tmp_path, forms=True)
    _build(st)
    with duckdb.connect(st.store.path) as conn:
        _sec_event(conn, "0000000999-26-000001", "SC 13D",
                   datetime(2026, 10, 1, 15, tzinfo=UTC), date(2026, 10, 1))  # fmt: skip
    _, _, full = _run_states(st, tmp_path)
    line = next(ln for ln in full.splitlines() if ln.startswith("- n_13d_90d "))
    assert "STALE" in line and "2026-10-01" in line, line


def test_the_13d_staleness_read_applies_the_clock_suspect_override(tmp_path: Path) -> None:
    """#4143 item 3: `_source_states` applies the #3864 clock-suspect override, like the as-of
    readers and `_source_ages`. A 13D stamped 2026-12-09 15:00 UTC but filed 2026-12-10 (a
    clock-suspect stamp) reads at the close of its filing date (22:00 New York on 2026-12-10,
    03:00 UTC on 2026-12-11, past the 23:59:59 UTC as-of instant), so at the 2026-12-10 as-of
    it is not readable yet: the 13d source is STALE (no row stored at `t`), not fresh at its
    acceptance stamp. Without the override the raw `max(known_at)` is 12-09, inside `t`."""
    st = _settings(tmp_path, forms=True)
    _build(st)
    with duckdb.connect(st.store.path) as conn:
        _sec_event(conn, "0000000999-26-000001", "SC 13D",
                   datetime(2026, 12, 9, 15, tzinfo=UTC), date(2026, 12, 10))  # fmt: skip
    _, _, full = _run_states(st, tmp_path)
    line = next(ln for ln in full.splitlines() if ln.startswith("- n_13d_90d "))
    assert "STALE: no row stored" in line, line


def test_n_13d_falls_back_to_the_filing_index_for_the_subject_only(tmp_path: Path) -> None:
    """#4108: with the parsed 13D read off, the index counts each 13D accession once, under
    the subject company; the row listed under the submitting CIK (the accession number's
    prefix) is the filer's, not counted."""
    st = _settings(tmp_path, forms=False)
    _build(st)
    nov = datetime(2026, 11, 1, 14, tzinfo=UTC)
    with duckdb.connect(st.store.path) as conn:
        _index(conn, "0001", "0000000999-26-000001", "SC 13D", nov)  # AAA is the subject
        _index(conn, "0000000999", "0000000999-26-000001", "SC 13D", nov)  # the filer's row
        _index(conn, "0001", "0000000001-26-000002", "SC 13D/A", nov)  # AAA filed it: filer
        _index(conn, "0001", "0000000999-26-000003", "SC 13D/A", nov)  # a second subject row
        _index(conn, "0001", "0000000999-26-000004", "SC 13D", datetime(2026, 8, 1, tzinfo=UTC))
        _index(conn, "0001", "0000000999-26-000005", "8-K", nov)
    row, md = _run(st, tmp_path)
    assert row["n_13d_90d"] == "2"
    assert "n_13d_90d" in md and "filing_index" in md.split("n_13d_90d")[1].splitlines()[0]


def test_n_13d_from_the_index_never_sees_a_filing_known_after_the_as_of(tmp_path: Path) -> None:
    st = _settings(tmp_path, forms=False)
    _build(st)
    with duckdb.connect(st.store.path) as conn:
        _index(conn, "0001", "0000000999-26-000001", "SC 13D", JUST_AFTER)
        late = datetime(2026, 12, 9, tzinfo=UTC)  # accepted before, listed after the as-of
        _index(conn, "0001", "0000000999-26-000002", "SC 13D", late, known=JUST_AFTER)
    row, _ = _run(st, tmp_path)
    assert row["n_13d_90d"] == ""


def test_n_13d_counts_a_parsed_accession_once(tmp_path: Path) -> None:
    """A parsed 13D with two reporting persons, also in the index, is one filing."""
    st = _settings(tmp_path)
    _build(st)
    nov = datetime(2026, 11, 1, 14, tzinfo=UTC)
    with duckdb.connect(st.store.path) as conn:
        for filer in ("0000000999", "0000000888"):
            conn.execute(
                "INSERT INTO sec_filing_events VALUES ('0000000999-26-000001', 'SC 13D', ?, ?, "
                "'0001', ?, ?, ?, 'x', 'filing')",
                [nov, nov.date(), filer, nov, nov],
            )
        _index(conn, "0001", "0000000999-26-000001", "SC 13D", nov)
    row, _ = _run(st, tmp_path)
    assert row["n_13d_90d"] == "1"


def test_n_13d_merges_parsed_and_index_accessions(tmp_path: Path) -> None:
    """quant-auditor on #4113: an old parsed 13D must not hide a recent index-only one, and a
    parsed accession whose subject is another company is not counted from the index."""
    st = _settings(tmp_path)
    _build(st)
    old, nov = datetime(2026, 6, 1, 14, tzinfo=UTC), datetime(2026, 11, 1, 14, tzinfo=UTC)
    with duckdb.connect(st.store.path) as conn:
        for acc, subject, at in (
            ("0000000999-26-000001", "0001", old),  # AAA's, outside 90 days
            ("0000000999-26-000002", "0000000777", nov),  # parsed: AAA is a filer here
        ):
            conn.execute(
                "INSERT INTO sec_filing_events VALUES (?, 'SC 13D', ?, ?, ?, '0000000999', "
                "?, ?, 'x', 'filing')",
                [acc, at, at.date(), subject, at, at],
            )
        _index(conn, "0001", "0000000999-26-000001", "SC 13D", old)
        _index(conn, "0001", "0000000999-26-000002", "SC 13D", nov)
        _index(conn, "0001", "0000000999-26-000003", "SC 13D/A", nov)  # index only, recent
    row, _ = _run(st, tmp_path)
    assert row["n_13d_90d"] == "1"
