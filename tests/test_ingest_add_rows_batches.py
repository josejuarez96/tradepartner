"""`_add_rows` loads stored history in security batches (#4028); its output
must equal the one-pass original's, row for row.

`_add_rows_reference` is the pre-#4028 function, kept verbatim as the oracle.
"""

from __future__ import annotations

import random
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

import duckdb
import pytest

from tradepartner import ingest as ingest_module
from tradepartner.ingest import (
    _TABLES,
    _VALUE_DEFAULTS,
    Row,
    _add_rows,
    _current,
    _filed,
    _refiled,
)
from tradepartner.store.db import insert_row
from tradepartner.store.schema import init_schema


def _add_rows_reference(
    conn: duckdb.DuckDBPyConnection,
    table: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    ingested_at: datetime,
    current: bool,
    where: str = "",
    params: Sequence[Any] = (),
) -> int:
    """Insert each row of `rows` that changes an as-of read (module
    docstring); return how many were inserted."""
    key_cols, value_cols = _TABLES[table]

    def key(row: Mapping[str, Any]) -> tuple[Any, ...]:
        return tuple(row[c] for c in key_cols)

    def value(row: Mapping[str, Any], column: str) -> Any:
        return (
            row.get(column, _VALUE_DEFAULTS[column]) if column in _VALUE_DEFAULTS else row[column]
        )

    def same(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
        return all(value(a, c) == value(b, c) for c in value_cols)

    ids = sorted({row["security_id"] for row in rows})
    cursor = conn.execute(
        f"SELECT * FROM {table} WHERE security_id IN (SELECT unnest(?)) {where}", [ids, *params]
    )
    names = [d[0] for d in cursor.description]
    history: dict[tuple[Any, ...], list[Row]] = defaultdict(list)
    for values in cursor.fetchall():
        stored = dict(zip(names, values, strict=True))
        history[key(stored)].append(stored)
    for stored_rows in history.values():
        stored_rows.sort(key=lambda r: r["known_at"])

    incoming: dict[tuple[Any, ...], list[Mapping[str, Any]]] = defaultdict(list)
    for row in sorted(rows, key=lambda r: (key(r), r["known_at"])):
        incoming[key(row)].append(row)
    written: list[Row] = []
    for row_key, built in incoming.items():
        past = history[row_key]
        if current:  # the source's latest record per key is its value now
            new_rows = _current(built[-1], past, ingested_at, same)
        else:
            new_rows = _filed(built, past, ingested_at, same)
        for new in new_rows:
            if new["known_at"] > ingested_at:
                raise ValueError(
                    f"{table} {row_key}: known_at {new['known_at'].isoformat()} is after "
                    f"ingested_at {ingested_at.isoformat()}; it is not knowable yet"
                )
            insert_row(conn, table, new)
            written.append(new)
    if table == "facts":
        for new in _refiled(rows, history, written, ingested_at):
            insert_row(conn, table, new)
            written.append(new)
    return len(written)


BASE = datetime(2019, 1, 2, tzinfo=UTC)


def _fact(
    sec: str, name: str, day: date, value: float, accession: str, known: datetime, at: datetime
) -> dict[str, Any]:
    return {
        "security_id": sec,
        "fact_name": name,
        "as_of_date": day,
        "class_member": "",
        "value": value,
        "filing_accession": accession,
        "known_at": known,
        "ingested_at": at,
        "source": "edgar",
        "provenance": "filing",
    }


def _scenario(seed: int) -> list[tuple[datetime, list[dict[str, Any]]]]:
    """Several ingest runs over a dozen securities: accessions re-dated back
    and forth, restated values, two accessions sharing a date (shadowing),
    securities present in some runs only."""
    rng = random.Random(seed)
    days = [date(2018, 12, 31) - timedelta(days=15 * n) for n in range(4)]
    runs = []
    for run in range(5):
        at = BASE + timedelta(days=10 * (run + 1))
        rows = []
        for s in range(12):
            if rng.random() < 0.25:
                continue
            sec = f"{s:010d}"
            for acc in range(rng.randint(1, 3)):
                for day in rng.sample(days, rng.randint(1, 3)):
                    known = BASE + timedelta(days=acc)
                    rows.append(
                        _fact(
                            sec,
                            rng.choice(["shares_outstanding", "revenue"]),
                            day,
                            float(rng.choice([1, 2, 3])),
                            f"{sec}-18-{acc:06d}",
                            known,
                            at,
                        )
                    )
        runs.append((at, rows))
    return runs


def _store() -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(":memory:")
    init_schema(conn)
    return conn


def _play(
    add: Callable[..., int], runs: Sequence[tuple[datetime, list[dict[str, Any]]]]
) -> tuple[list[object], list[tuple[Any, ...]]]:
    conn = _store()
    outcomes: list[object] = []
    for at, rows in runs:
        try:
            outcomes.append(add(conn, "facts", rows, ingested_at=at, current=False))
        except ValueError as exc:
            outcomes.append(("raised", str(exc)))
            break
    stored = conn.execute("SELECT * FROM facts ORDER BY ALL").fetchall()
    return outcomes, stored


@pytest.mark.parametrize("seed", range(8))
@pytest.mark.parametrize("batch", [1, 3, 100])
def test_batched_add_rows_equals_the_one_pass_original(
    seed: int, batch: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ingest_module, "_ADD_ROWS_BATCH", batch)
    runs = _scenario(seed)
    expected = _play(_add_rows_reference, runs)
    assert _play(_add_rows, runs) == expected
    # the scenario must exercise refiling, not only per-key writes
    assert len(expected[1]) > sum(1 for _ in runs[0][1]) // 2


def test_back_dated_revision_raises_the_same_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest_module, "_ADD_ROWS_BATCH", 2)
    a, b = date(2018, 12, 31), date(2018, 12, 15)
    late, early = BASE + timedelta(days=5), BASE + timedelta(days=4)
    runs = [
        (
            late,
            [
                _fact(f"{n:010d}", "revenue", d, 1.0, "acc", BASE, late)
                for n in range(5)
                for d in (a, b)
            ],
        ),
        (early, [_fact(f"{n:010d}", "revenue", a, 1.0, "acc", BASE, early) for n in range(5)]),
    ]
    # Which back-dated accession is named first, and what the aborted run
    # had already written, may differ: the write is one rolled-back
    # transaction. The run's first outcome and the raise itself must not.
    for add in (_add_rows_reference, _add_rows):
        outcomes, _ = _play(add, runs)
        assert outcomes[0] == 10
        assert outcomes[1][0] == "raised"
        assert "revision at" in outcomes[1][1] and "is back-dated" in outcomes[1][1]


def test_a_security_with_no_rows_this_run_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest_module, "_ADD_ROWS_BATCH", 1)
    conn = _store()
    at = BASE + timedelta(days=1)
    d = date(2018, 12, 31)
    _add_rows(
        conn,
        "facts",
        [_fact("A", "revenue", d, 1.0, "A-1", BASE, at)],
        ingested_at=at,
        current=False,
    )
    later = at + timedelta(days=1)
    added = _add_rows(
        conn,
        "facts",
        [_fact("B", "revenue", d, 1.0, "B-1", BASE, later)],
        ingested_at=later,
        current=False,
    )
    assert added == 1
    assert conn.execute("SELECT count(*) FROM facts").fetchone() == (2,)


def _bar(sec: str, session: date, close: float, known: datetime, at: datetime) -> dict[str, Any]:
    return {
        "security_id": sec,
        "session": session,
        "open": close,
        "high": close + 1,
        "low": close - 1,
        "close": close,
        "volume": 100,
        "known_at": known,
        "ingested_at": at,
        "source": "alpaca",
        "provenance": "bar",
    }


@pytest.mark.parametrize("batch", [1, 3, 100])
def test_prices_daily_current_with_a_where_window_equals_the_original(
    batch: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`current=True` plus the price writers' session window, over many securities."""
    monkeypatch.setattr(ingest_module, "_ADD_ROWS_BATCH", batch)
    sessions = [date(2019, 3, 4) + timedelta(days=n) for n in range(5)]
    first, last = sessions[1], sessions[3]

    def play(add: Callable[..., int]) -> tuple[list[int], list[tuple[Any, ...]]]:
        conn = _store()
        local = random.Random(7)
        counts = []
        for run in range(4):
            at = BASE + timedelta(days=run + 1)
            rows = [
                _bar(f"{s:010d}", d, float(local.choice([10, 11, 12])), at, at)
                for s in range(8)
                for d in sessions
                if first <= d <= last
            ]
            counts.append(
                add(
                    conn,
                    "prices_daily",
                    rows,
                    ingested_at=at,
                    current=True,
                    where="AND session BETWEEN ? AND ?",
                    params=[first, last],
                )
            )
        return counts, conn.execute("SELECT * FROM prices_daily ORDER BY ALL").fetchall()

    expected = play(_add_rows_reference)
    assert sum(expected[0]) > 8  # first run writes, later runs revise
    assert play(_add_rows) == expected
