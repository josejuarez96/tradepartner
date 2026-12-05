"""Coupling components (DP4c, #4049; spec `data-processing-v2.md` req 4): the
CIKs a batch must build together so a batched build matches a full one."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import duckdb
import pytest

from tradepartner.config import Settings
from tradepartner.store import coupling, filing_index, schema
from tradepartner.store.coupling import (
    close,
    components,
    coupling_edges,
    largest_component,
    pack,
    pair_holders,
)
from tradepartner.store.db import insert_row

KNOWN = datetime(2015, 1, 5, 21, tzinfo=UTC)
AT = datetime(2026, 12, 1, tzinfo=UTC)

A, B, C, D, E, F = (f"{n:010d}" for n in range(1, 7))


def _settings(**master: Any) -> Settings:
    return Settings(_env_file=None, benchmarks=[], master=master)  # type: ignore[arg-type]


def _common(known: datetime = KNOWN, provenance: str = "filing") -> dict[str, Any]:
    return {"known_at": known, "ingested_at": known, "source": "edgar", "provenance": provenance}


@pytest.fixture
def conn() -> duckdb.DuckDBPyConnection:
    c = duckdb.connect(":memory:")
    schema.init_schema(c)
    return c


def _security(
    conn: duckdb.DuckDBPyConnection, sid: str, cik: str, *, benchmark: bool = False
) -> None:
    insert_row(
        conn,
        "securities",
        {"security_id": sid, "cik": cik, "name": "Co", "benchmark": benchmark} | _common(),
    )


def _listing(
    conn: duckdb.DuckDBPyConnection,
    sid: str,
    ticker: str,
    valid_from: date,
    *,
    exchange: str = "NYSE",
    known: datetime = KNOWN,
    provenance: str = "filing",
) -> None:
    insert_row(
        conn,
        "listings",
        {
            "security_id": sid,
            "ticker": ticker,
            "exchange": exchange,
            "class_title": "Common Stock",
            "valid_from": valid_from,
        }
        | _common(known, provenance),
    )


def _delisting(conn: duckdb.DuckDBPyConnection, sid: str, effective: date) -> None:
    filed = datetime(effective.year, effective.month, effective.day, 21, tzinfo=UTC)
    insert_row(
        conn,
        "delistings",
        {
            "security_id": sid,
            "form": "25-NSE",
            "class_title": "Common Stock",
            "exchange": "NYSE",
            "filed_at": filed - timedelta(days=10),
            "effective_on": effective,
        }
        | _common(filed),
    )


def _sighting(conn: duckdb.DuckDBPyConnection, cik: str, ticker: str, at: datetime) -> None:
    conn.execute(
        "INSERT INTO snapshot_sightings VALUES (?, ?, 'NYSE', ?, ?)", [cik, ticker, at, at]
    )


def _chain(conn: duckdb.DuckDBPyConnection, pred: str, succ: str, known: datetime) -> None:
    insert_row(
        conn,
        "successor_chains",
        {
            "predecessor_id": pred,
            "successor_id": succ,
            "evidence_accession": "0000000002-24-000001",
            "evidence_form": "8-K12B",
            "retracted": False,
            "withdrawn_known_at": None,
        }
        | _common(known),
    )


def _filing(
    conn: duckdb.DuckDBPyConnection,
    ciks: tuple[str, ...],
    accession: str,
    *,
    form: str = "10-K",
    accepted: datetime = KNOWN,
) -> None:
    filing_index.insert_listings(
        conn,
        [
            filing_index.Listing(
                cik, accession, form, "Co", accepted.date(), accepted, accepted.date(), True
            )
            for cik in ciks
        ],
        accepted + timedelta(days=1),
    )


def _of(found: list[frozenset[str]], cik: str) -> frozenset[str]:
    (component,) = [c for c in found if cik in c]
    return component


# --- each coupling kind ---------------------------------------------------------------


def test_uncoupled_ciks_stand_alone(conn: duckdb.DuckDBPyConnection) -> None:
    found = components(conn, [B, A], _settings(), at=AT)
    assert found == [frozenset({A}), frozenset({B})]


def test_config_chain_pair_joins(conn: duckdb.DuckDBPyConnection) -> None:
    settings = _settings(chains=[f"{A}->{B}:class-a@0000000002-24-000001"])
    assert _of(components(conn, [A], settings, at=AT), A) == {A, B}


def test_stored_chain_pair_joins_and_is_read_as_of(conn: duckdb.DuckDBPyConnection) -> None:
    _chain(conn, A, f"{B}@2024-03-01", KNOWN)
    assert _of(components(conn, [B], _settings(), at=AT), B) == {A, B}
    assert components(conn, [B], _settings(), at=KNOWN - timedelta(seconds=1)) == [frozenset({B})]


def test_reused_ticker_inside_the_relisting_window_joins_and_outside_does_not(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    # A listed XYZ from 2010 until its Form 25 took effect 2020-01-10; B
    # starts XYZ 22 days later (inside 30); C starts it 43 days after B's
    # only day (outside), and D holds it in 2010 only on a sighting, years
    # before B (outside) but overlapping A.
    _listing(conn, A, "XYZ", date(2010, 1, 4))
    _delisting(conn, A, date(2020, 1, 10))
    # Each on its own exchange, so only the window can couple them (one
    # pair's `filing` rows on one exchange are a split-off pair at any gap).
    _listing(conn, B, "XYZ", date(2020, 2, 1), exchange="NASDAQ")
    _listing(conn, C, "XYZ", date(2020, 3, 15), exchange="NYSE American")
    _sighting(conn, D, "XYZ", datetime(2014, 6, 2, 22, tzinfo=UTC))
    found = components(conn, [A, B, C, D], _settings(), at=AT)
    assert _of(found, A) == {A, B, D}
    assert _of(found, C) == {C}
    # A narrower window splits A from B: the window, not the ticker, couples.
    narrow = components(conn, [A, B, C, D], _settings(snapshot_relisting_lag_days=10), at=AT)
    assert _of(narrow, B) == {B}


def test_reused_ticker_on_a_snapshot_fetch_day_joins(conn: duckdb.DuckDBPyConnection) -> None:
    # B's snapshot row starts in 2015 but was fetched (known) in 2021: its
    # span reaches the fetch day, 20 days before C starts the ticker.
    fetched = datetime(2021, 5, 3, 22, tzinfo=UTC)
    _listing(conn, B, "QQ", date(2015, 1, 5), known=fetched, provenance="snapshot_static")
    _listing(conn, C, "QQ", date(2021, 5, 23))
    assert _of(components(conn, [C], _settings(), at=AT), C) == {B, C}


def test_split_off_pair_joins_at_any_gap(conn: duckdb.DuckDBPyConnection) -> None:
    # LLYVA's shape: the old issuer's filing row in 2023, the new issuer's in
    # 2025, far outside the relisting window, on the same ticker and exchange.
    _listing(conn, A, "LLYVA", date(2023, 8, 4), exchange="NASDAQ")
    _listing(conn, B, "LLYVA", date(2025, 12, 16), exchange="NASDAQ")
    # Another exchange, or a snapshot row, is no split-off pair.
    _listing(conn, C, "LLYVA", date(2019, 1, 2), exchange="NYSE")
    _listing(conn, D, "LLYVA", date(2010, 1, 4), exchange="NASDAQ", provenance="snapshot")
    found = components(conn, [A, C, D], _settings(), at=AT)
    assert found == [frozenset({A, B}), frozenset({C}), frozenset({D})]


def test_co_registrant_accession_joins_and_other_forms_do_not(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    _filing(conn, (A, B), "0000000001-20-000001")
    _filing(conn, (C, D), "0000000001-20-000002", form="SC 13D")
    found = components(conn, [A, C], _settings(), at=AT)
    assert found == [frozenset({A, B}), frozenset({C})]


def test_benchmark_ciks_join_one_component(conn: duckdb.DuckDBPyConnection) -> None:
    _security(conn, "BENCH:SPY", E, benchmark=True)
    _listing(conn, "BENCH:SPY", "SPY", date(2000, 1, 3))
    _sighting(conn, F, "MTUM", datetime(2024, 1, 2, 22, tzinfo=UTC))
    _sighting(conn, A, "AAPL", datetime(2024, 1, 2, 22, tzinfo=UTC))
    settings = Settings(_env_file=None, benchmarks=["SPY", "MTUM"])
    found = components(conn, [A, E], settings, at=AT)
    assert found == [frozenset({A}), frozenset({E, F})]


def test_benchmark_listing_resolves_to_its_securities_cik(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    # `BENCH:SPY` names no CIK: its ticker span belongs to the trust's CIK.
    _security(conn, "BENCH:SPY", E, benchmark=True)
    _listing(conn, "BENCH:SPY", "SPY", date(2000, 1, 3))
    _listing(conn, B, "SPY", date(2000, 1, 20))
    assert _of(components(conn, [B], _settings(), at=AT), B) == {B, E}


# --- closure, reporting and packing ----------------------------------------------------


def test_transitivity_across_kinds(conn: duckdb.DuckDBPyConnection) -> None:
    _chain(conn, A, B, KNOWN)
    _filing(conn, (B, C), "0000000001-20-000003")
    _listing(conn, C, "TT", date(2012, 1, 3))
    _listing(conn, D, "TT", date(2012, 1, 20))
    found = components(conn, [A], _settings(), at=AT)
    assert found == [frozenset({A, B, C, D})]
    assert components(conn, [D, A], _settings(), at=AT) == found


def test_components_are_deterministic_and_partition_the_input(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    _chain(conn, C, A, KNOWN)
    _filing(conn, (E, D), "0000000001-20-000004")
    ciks = [F, E, D, C, B, A]
    found = components(conn, ciks, _settings(), at=AT)
    assert found == components(conn, list(reversed(ciks)), _settings(), at=AT)
    assert found == [frozenset({A, C}), frozenset({B}), frozenset({D, E}), frozenset({F})]
    assert sorted(cik for c in found for cik in c) == sorted(ciks)


def test_close_is_pure_and_keeps_partners_outside_the_input() -> None:
    groups = [("1", "2"), ("2", "3"), ("7", "8", "9")]
    assert close(["3"], groups) == [frozenset({"1", "2", "3"})]
    assert close(["9", "5"], groups) == [frozenset({"5"}), frozenset({"7", "8", "9"})]
    assert close([], groups) == []


def test_no_look_ahead_rows_known_after_at_do_not_couple(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    later = KNOWN + timedelta(days=30)
    _filing(conn, (A, B), "0000000001-20-000005", accepted=later)
    _listing(conn, C, "LL", date(2015, 1, 5), known=later)
    _listing(conn, D, "LL", date(2015, 1, 6), known=later)
    _sighting(conn, E, "LL", later)
    before = components(conn, [A, C, E], _settings(), at=KNOWN + timedelta(days=1))
    assert before == [frozenset({A}), frozenset({C}), frozenset({E})]
    after = components(conn, [A, C, E], _settings(), at=AT)
    assert after == [frozenset({A, B}), frozenset({C, D, E})]


def test_at_must_be_tz_aware(conn: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(TypeError):
        coupling_edges(conn, _settings(), at=date(2026, 1, 1))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        coupling_edges(conn, _settings(), at=datetime(2026, 1, 1))  # noqa: DTZ001


def test_largest_component_is_reported() -> None:
    found = [frozenset({"1"}), frozenset({"2", "3", "4"}), frozenset({"5", "6"})]
    assert largest_component(found) == 3
    assert largest_component([]) == 0


def test_an_oversized_component_stands_alone_and_order_is_kept() -> None:
    small = [frozenset({str(n)}) for n in range(3)]
    big = frozenset({"a", "b", "c", "d", "e"})
    pair = frozenset({"x", "y"})
    batches = pack([small[0], small[1], big, pair, small[2]], 3)
    assert batches == [(small[0], small[1]), (big,), (pair, small[2])]
    assert pack([], 3) == []
    with pytest.raises(ValueError):
        pack(small, 0)


def test_a_component_is_never_split_across_batches() -> None:
    found = [frozenset({"1", "2"}), frozenset({"3", "4"}), frozenset({"5"})]
    batches = pack(found, 3)
    assert batches == [(found[0],), (found[1], found[2])]


# --- pass-1 review (#4053): exchange copies, renames, built pairs --------------------


def test_exchange_copy_of_a_25_nse_couples_nothing(conn: duckdb.DuckDBPyConnection) -> None:
    # The exchange X files a 25-NSE for A and one for B; each is listed under
    # the issuer and under X (the accession prefix): two copies, no pair.
    x = "0000876661"
    _filing(conn, (A, x), f"{x}-20-000001", form="25-NSE")
    _filing(conn, (B, x), f"{x}-20-000002", form="25-NSE")
    assert components(conn, [A, B], _settings(), at=AT) == [frozenset({A}), frozenset({B})]
    # A real co-registrant pair on a 25-NSE still couples, without the copy.
    _filing(conn, (C, D, x), f"{x}-20-000003", form="25-NSE")
    assert _of(components(conn, [C], _settings(), at=AT), C) == {C, D}


#: `_SHARED_ACCESSIONS` before #4075's candidate prefilter: the reference it must equal.
_NAIVE_SHARED = f"""
    SELECT accession, coalesce(list(DISTINCT cik) FILTER (WHERE {coupling._EXCHANGE_COPY}), [])
    FROM filing_index WHERE known_at <= $at
    GROUP BY accession
    HAVING count(DISTINCT cik) FILTER (WHERE NOT {coupling._EXCHANGE_COPY}) >= 2
       AND bool_or(list_contains($forms::VARCHAR[], form))
"""


def test_the_shared_accession_prefilter_keeps_exactly_the_naive_rows(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """#4075: the hash-keyed candidate prefilter changes no row. Mixed forms in one
    accession (the issuer form under one CIK only), exchange copies, a single-CIK
    accession, a non-issuer form and a co-registrant known only after `at`."""
    x = "0000876661"
    _filing(conn, (A, B), "0000000001-20-000001")
    _filing(conn, (A,), "0000000001-20-000002", form="8-K")
    _filing(conn, (A,), "0000000001-20-000003", form="10-Q")
    _filing(conn, (C,), "0000000001-20-000003", form="SC 13D")
    _filing(conn, (C, D), "0000000001-20-000004", form="SC 13D")
    _filing(conn, (A, x), f"{x}-20-000001", form="25-NSE")
    _filing(conn, (C, D, x), f"{x}-20-000003", form="25-NSE")
    _filing(conn, (E, F), "0000000001-20-000005", accepted=AT + timedelta(days=3))
    params = {"at": AT, "forms": sorted(_settings().master.issuer_forms)}

    def read(sql: str) -> list[tuple[str, list[str]]]:
        rows = conn.execute(sql, params).fetchall()
        return sorted((accession, sorted(copies)) for accession, copies in rows)

    expected = read(_NAIVE_SHARED)
    assert read(coupling._SHARED_ACCESSIONS) == expected
    assert [a for a, _ in expected] == [
        "0000000001-20-000001",
        "0000000001-20-000003",
        f"{x}-20-000003",
    ]
    assert _of(components(conn, [C], _settings(), at=AT), C) == {A, B, C, D}


def test_rename_holder_joins_at_any_gap(conn: duckdb.DuckDBPyConnection) -> None:
    # B listed NEW in 2005 and never ended it; A renames to NEW in 2024.
    _listing(conn, B, "NEW", date(2005, 1, 3), exchange="NASDAQ")
    _listing(conn, A, "OLD", date(2010, 1, 4))
    known = datetime(2024, 3, 1, 22, tzinfo=UTC)
    insert_row(
        conn,
        "symbol_changes",
        {
            "security_id": A,
            "old_symbol": "OLD",
            "new_symbol": "NEW",
            "old_cusip": "000000000",
            "new_cusip": "000000001",
            "process_date": date(2024, 3, 1),
            "source_action_id": "",
            "known_at": known,
            "ingested_at": known,
            "source": "alpaca",
            "provenance": "action",
        },
    )
    assert _of(components(conn, [A], _settings(), at=AT), A) == {A, B}
    assert components(conn, [A], _settings(), at=known - timedelta(seconds=1)) == [frozenset({A})]


def test_split_off_end_sentinel_couples_nothing(conn: duckdb.DuckDBPyConnection) -> None:
    _listing(conn, A, "N/A", date(2023, 1, 3))
    _listing(conn, B, "N/A", date(2023, 1, 4))
    assert components(conn, [A, B], _settings(), at=AT) == [frozenset({A}), frozenset({B})]


def test_benchmark_id_without_a_securities_row_names_no_cik(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    _listing(conn, "BENCH:SPY", "SPY", date(2000, 1, 3))
    _sighting(conn, F, "SPY", datetime(2024, 1, 2, 22, tzinfo=UTC))
    settings = Settings(_env_file=None, benchmarks=["SPY"])
    edges = coupling_edges(conn, settings, at=AT)
    assert all(cik.isdigit() for group in edges for cik in group)


def test_pair_holders_finds_the_old_issuer_of_a_built_pair(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    # A new issuer B has no stored rows yet; its first built row reuses A's
    # filing pair, which the stored-row edge cannot see.
    _listing(conn, A, "LLYVA", date(2023, 8, 4), exchange="NASDAQ")
    _listing(conn, C, "LLYVA", date(2023, 8, 4), exchange="NYSE", provenance="snapshot")
    assert components(conn, [B], _settings(), at=AT) == [frozenset({B})]
    assert pair_holders(conn, [("LLYVA", "NASDAQ")], at=AT) == {A}
    assert pair_holders(conn, [("LLYVA", "NYSE")], at=AT) == frozenset()
    assert pair_holders(conn, [], at=AT) == frozenset()
    assert pair_holders(conn, [("LLYVA", "NASDAQ")], at=KNOWN - timedelta(days=1)) == frozenset()
