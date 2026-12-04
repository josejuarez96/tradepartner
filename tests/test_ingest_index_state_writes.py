"""#3959: the index state tables are written with set-based statements, and the
stored rows equal what the old row-at-a-time loops wrote. The values are
unchanged, so no look-ahead check applies."""

from __future__ import annotations

import time
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import duckdb
import pytest

from tradepartner import ingest as ingest_module
from tradepartner.store import schema

MOD = datetime(2026, 1, 2, 22, tzinfo=UTC)


def _pending(cik: str, n: int, form: str = "10-K", pos: int | None = 1) -> Any:
    return SimpleNamespace(
        cik=cik,
        accession=f"{cik}-26-{n:06d}",
        form=form,
        company_name=f"Co {cik}",
        filed_on=date(2026, 1, 2),
        listed_on=date(2026, 1, 3),
        list_position=pos,
    )


def _legacy(conn: Any, proposal: Any, files: Any, run_id: str) -> None:
    """The row loops this change replaced, verbatim."""
    desired = {(row.cik, row.accession): row for row in proposal.pending}
    old_keys = set(conn.execute("SELECT cik, accession FROM filing_index_pending").fetchall())
    for cik, accession in old_keys - desired.keys():
        conn.execute(
            "DELETE FROM filing_index_pending WHERE cik = ? AND accession = ?", [cik, accession]
        )
    for row in desired.values():
        conn.execute(
            "INSERT OR REPLACE INTO filing_index_pending "
            "(cik, accession, form, company_name, filed_on, listed_on, list_position) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                row.cik,
                row.accession,
                row.form,
                row.company_name,
                row.filed_on,
                row.listed_on,
                row.list_position,
            ],
        )
    for cik, (first, last) in proposal.filers.items():
        conn.execute(
            "INSERT OR REPLACE INTO edgar_filers (cik, first_quarter, last_quarter) "
            "VALUES (?, ?, ?)",
            [cik, f"{first[0]}Q{first[1]}", f"{last[0]}Q{last[1]}"],
        )
    for path, modified, size, digest in files:
        conn.execute(
            "INSERT OR REPLACE INTO edgar_index_files "
            "(path, last_modified, size, sha256, run_id) VALUES (?, ?, ?, ?, ?)",
            [path, modified, size, digest, run_id],
        )


def _seeded() -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    old = SimpleNamespace(
        pending=[_pending("1", 1), _pending("1", 2), _pending("2", 1), _pending("3", 1)],
        filers={
            "1": ((2020, 1), (2025, 4)),
            "2": ((2021, 2), (2025, 4)),
            "3": ((2022, 3), (2022, 3)),
        },
    )
    _legacy(
        conn,
        old,
        [("a.idx", MOD, 10, "aa"), ("b.idx", None, 20, "bb"), ("c.idx", MOD, 30, "cc")],
        "r0",
    )
    return conn


def _proposal() -> Any:
    return SimpleNamespace(
        # 1:1 kept and changed, 1:2 removed, 2:1 unchanged, 3:1 removed, 4:1 new
        pending=[_pending("1", 1, form="10-K/A", pos=None), _pending("2", 1), _pending("4", 1)],
        filers={
            "1": ((2020, 1), (2026, 1)),  # changed last_quarter
            "2": ((2021, 2), (2025, 4)),  # unchanged
            "3": ((2022, 3), (2022, 3)),  # unchanged, no pending left
            "4": ((2026, 1), (2026, 1)),  # new
        },
    )


FILES = [
    ("a.idx", MOD, 10, "aa"),  # unchanged path, new run id
    ("b.idx", MOD, 21, "bb2"),  # changed
    ("d.idx", None, 5, "dd"),  # new
    ("a.idx", MOD, 11, "aa3"),  # duplicate path: last wins
]


def _dump(conn: Any) -> dict[str, list[tuple[Any, ...]]]:
    return {
        "filing_index_pending": conn.execute(
            "SELECT * FROM filing_index_pending ORDER BY cik, accession"
        ).fetchall(),
        "edgar_filers": conn.execute("SELECT * FROM edgar_filers ORDER BY cik").fetchall(),
        "edgar_index_files": conn.execute(
            "SELECT * FROM edgar_index_files ORDER BY path"
        ).fetchall(),
    }


@pytest.mark.parametrize("empty", [False, True])
def test_set_based_write_equals_row_loops(empty: bool) -> None:
    proposal = SimpleNamespace(pending=[], filers={}) if empty else _proposal()
    files = [] if empty else FILES
    old, new = _seeded(), _seeded()
    _legacy(old, proposal, files, "r1")
    ingest_module._write_index_tables(new, proposal, files, "r1")
    assert _dump(new) == _dump(old)
    assert new.execute(
        "SELECT count(*) FROM duckdb_views() WHERE view_name LIKE '%t3959%'"
    ).fetchone() == (0,)


def test_tables_unregistered_after_failure() -> None:
    conn = _seeded()
    bad = SimpleNamespace(pending=[], filers={"9": ((2026, 1), (2026, 1))})
    conn.execute("DROP TABLE edgar_index_files")
    with pytest.raises(duckdb.Error):
        ingest_module._write_index_tables(conn, bad, [("x", MOD, 1, "h")], "r")
    conn.execute("CREATE TABLE _t3959_filers (x INT)")  # name is free again


class _Counting:
    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self.statements = 0

    def execute(self, sql: str, params: Any = None) -> Any:
        self.statements += 1
        return self._conn.execute(sql, params or [])

    def register(self, name: str, table: Any) -> None:
        self._conn.register(name, table)

    def unregister(self, name: str) -> None:
        self._conn.unregister(name)


def test_statement_count_does_not_grow_with_unchanged_filers() -> None:
    def run(n: int) -> int:
        conn = duckdb.connect(":memory:")
        schema.init_schema(conn)
        filers = {f"{i:010d}": ((2020, 1), (2025, 4)) for i in range(n)}
        proposal = SimpleNamespace(pending=[_pending("1", 1)], filers=filers)
        ingest_module._write_index_tables(conn, proposal, FILES, "r0")
        counting = _Counting(conn)
        start = time.perf_counter()
        ingest_module._write_index_tables(counting, proposal, FILES, "r1")
        assert time.perf_counter() - start < 10
        assert conn.execute("SELECT count(*) FROM edgar_filers").fetchone() == (n,)
        return counting.statements

    assert run(10) == run(50_000)
