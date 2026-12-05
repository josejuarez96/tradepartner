"""The `work_units` ledger and the staleness scan (data processing v2, DP4b, #4056).

Spec `docs/specs/data-processing-v2.md`: req 1-3, req 7 (short reads), req 13 and the
"Stages, inputs and rules" decisions. The 100-night test runs the #2629 scenario of
`tests/lookahead/test_incremental_edgar.py` on one incremental store, keeps a ledger
as if every stale unit were rebuilt each night, and checks the scan's stale set
against the nightly's touched set.
"""

from __future__ import annotations

import json
import re
import time
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest
from lookahead.test_incremental_edgar import (
    EASTERN,
    SCENARIO,
    _ingest,
    _load,
    _night,
    _settings,
    _SimSource,
    _store_under_tmp,  # noqa: F401 (module-scoped autouse guard: stores stay under tmp)
    _with,
    _with_chain,
)

from tradepartner import ingest as ingest_module
from tradepartner.adapters import edgar_source
from tradepartner.config import Settings
from tradepartner.store import schema, work_units
from tradepartner.store.build_fingerprint import build_fingerprint
from tradepartner.store.db import open_for_write, open_read_only
from tradepartner.store.work_units import (
    PER_CIK_STAGES,
    RETRY_DIGEST,
    UNKNOWN_DIGEST,
    CikInputs,
    IndexSignal,
    ScanClock,
    UnitRow,
    classify,
)

NOW = datetime(2026, 12, 4, 23, 30, tzinfo=UTC)

# --- the table and its migration ------------------------------------------------------


def _versions(conn: duckdb.DuckDBPyConnection) -> list[int]:
    return [v for (v,) in conn.execute("SELECT version FROM schema_version ORDER BY 1").fetchall()]


def test_a_fresh_store_has_work_units_at_the_current_version() -> None:
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    columns = conn.execute(
        "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
        "WHERE table_name = 'work_units' ORDER BY ordinal_position"
    ).fetchall()
    assert [c[0] for c in columns] == [
        "stage",
        "unit_key",
        "input_digest",
        "rules_digest",
        "status",
        "rows_written",
        "run_id",
        "committed_at",
        "attempts",
        "last_error",
    ]
    assert columns[7][1] == "TIMESTAMP WITH TIME ZONE"
    assert [c[0] for c in columns if c[2] == "YES"] == ["last_error"]
    assert max(_versions(conn)) == schema.CURRENT_SCHEMA_VERSION
    assert "work_units" not in schema.TABLE_NAMES  # no known_at: the harness never truncates it


def test_the_migration_adds_work_units_to_a_previous_version_store() -> None:
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    conn.execute("DROP TABLE work_units")
    previous = schema._PRE_WORK_UNITS_VERSION
    assert previous == schema.CURRENT_SCHEMA_VERSION - 1
    conn.execute("DELETE FROM schema_version WHERE version > ?", [previous])
    conn.execute(
        "INSERT INTO filing_index VALUES "
        "('0000000001', 'a-1', '10-K', 'A', DATE '2026-01-02', "
        "TIMESTAMPTZ '2026-01-02 21:00:00+00', DATE '2026-01-02', 1, "
        "TIMESTAMPTZ '2026-01-03 03:00:00+00', TIMESTAMPTZ '2026-01-03 03:00:00+00', "
        "'edgar', 'filing')"
    )
    before = conn.execute("SELECT * FROM filing_index").fetchall()
    schema.init_schema(conn)
    assert max(_versions(conn)) == schema.CURRENT_SCHEMA_VERSION
    assert conn.execute("SELECT count(*) FROM work_units").fetchone() == (0,)
    assert conn.execute("SELECT * FROM filing_index").fetchall() == before
    schema.init_schema(conn)  # idempotent
    assert _versions(conn).count(schema.CURRENT_SCHEMA_VERSION) == 1


def _row(**update: Any) -> UnitRow:
    base = UnitRow(
        stage="master",
        unit_key="0000000001",
        input_digest="a" * 16,
        rules_digest="b" * 16,
        status="done",
        rows_written=3,
        run_id="run-1",
        committed_at=NOW - timedelta(days=1),
    )
    return replace(base, **update)


def test_a_unit_row_is_replaced_in_place_and_status_is_checked() -> None:
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    work_units.record_units(conn, [_row()])
    work_units.record_units(conn, [_row(input_digest="c" * 16, attempts=2)])
    rows = work_units.read_units(conn, "master")
    assert list(rows) == ["0000000001"]
    assert rows["0000000001"].input_digest == "c" * 16
    assert rows["0000000001"].attempts == 2
    with pytest.raises(duckdb.ConstraintException):
        work_units.record_units(conn, [_row(unit_key="0000000002", status="partial")])


# --- classify -------------------------------------------------------------------------


def test_classify_pending_current_and_stale() -> None:
    row = _row()
    assert classify(None, "a" * 16, "b" * 16, NOW) == "pending"
    assert classify(row, "a" * 16, "b" * 16, NOW) == "current"
    assert classify(row, "x" * 16, "b" * 16, NOW) == "stale"  # input moved
    assert classify(row, "a" * 16, "x" * 16, NOW) == "stale"  # rules moved


@pytest.mark.parametrize("sentinel", (UNKNOWN_DIGEST, RETRY_DIGEST))
def test_classify_sentinel_input_digests_are_never_current(sentinel: str) -> None:
    row = _row(input_digest=sentinel)
    assert classify(row, sentinel, "b" * 16, NOW) == "stale"


def test_classify_fenced_waits_for_its_input_or_rules() -> None:
    row = _row(status="fenced", last_error="#3550 fence")
    assert classify(row, "a" * 16, "b" * 16, NOW) == "fenced"
    assert classify(row, "x" * 16, "b" * 16, NOW) == "stale"
    assert classify(row, "a" * 16, "x" * 16, NOW) == "stale"


def test_classify_failed_backs_off_two_to_the_attempts_sessions_capped_at_seven() -> None:
    friday = datetime(2026, 12, 4, 23, 30, tzinfo=UTC)  # a Friday session, Eastern 18:30
    one = _row(status="failed", attempts=1, committed_at=friday)
    monday = friday + timedelta(days=3)
    tuesday = friday + timedelta(days=4)
    assert classify(one, "a" * 16, "b" * 16, friday + timedelta(days=1)) == "failed"  # weekend
    assert classify(one, "a" * 16, "b" * 16, monday) == "failed"  # 1 session of 2
    assert classify(one, "a" * 16, "b" * 16, tuesday) == "stale"  # 2 sessions
    many = _row(status="failed", attempts=10, committed_at=friday)
    assert classify(many, "a" * 16, "b" * 16, friday + timedelta(days=10)) == "failed"  # 6
    assert classify(many, "a" * 16, "b" * 16, friday + timedelta(days=11)) == "stale"  # 7


def test_classify_refuses_a_naive_clock_and_an_unknown_status() -> None:
    with pytest.raises(ValueError):
        classify(_row(), "a" * 16, "b" * 16, datetime(2026, 12, 4, 12))  # noqa: DTZ001 (naive on purpose)
    with pytest.raises(ValueError):
        classify(_row(status="partial"), "a" * 16, "b" * 16, NOW)


# --- the scan's reads -----------------------------------------------------------------


def test_zip_members_reads_the_central_directory_and_no_member_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "companyfacts.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("CIK0000000001.json", b'{"facts": 1}' * 100)
        archive.writestr("CIK0000000002.json", b'{"facts": 2}')

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the scan read a member's bytes")

    monkeypatch.setattr(zipfile.ZipFile, "open", refuse)
    monkeypatch.setattr(zipfile.ZipFile, "read", refuse)
    monkeypatch.setattr(zipfile.ZipExtFile, "read", refuse)
    members = work_units.zip_members(path)
    assert set(members) == {"CIK0000000001.json", "CIK0000000002.json"}
    assert members["CIK0000000001.json"][1] == 1200
    assert work_units.zip_members(tmp_path / "absent.zip") == {}


def test_stat_signature_is_one_stat_and_moves_with_an_atomic_rewrite(tmp_path: Path) -> None:
    path = tmp_path / "0000000001.json"
    assert work_units.stat_signature(path) is None
    path.write_text("{}")
    first = work_units.stat_signature(path)
    replacement = tmp_path / "tmp.json"
    replacement.write_text("{}")
    replacement.replace(path)  # same size, the adapter's atomic rewrite
    import os

    os.utime(path, ns=(first[0] + 1_000_000, first[0] + 1_000_000))  # type: ignore[index]
    assert work_units.stat_signature(path) != first


def test_settled_through_follows_the_eastern_quarter_end_plus_settle_days() -> None:
    settle = 3
    before = datetime(2026, 1, 3, 23, 0, tzinfo=EASTERN)  # 2 days past 2025Q4's end
    after = datetime(2026, 1, 4, 0, 0, tzinfo=EASTERN)
    assert work_units.settled_through(before, settle) == date(2025, 9, 30)
    assert work_units.settled_through(after, settle) == date(2025, 12, 31)


def _store(tmp_path: Path, ciks: int) -> Settings:
    settings = Settings(
        _env_file=None, store={"path": str(tmp_path / "store.duckdb"), "lock_retry_seconds": 1}
    )
    with open_for_write(settings) as conn:
        schema.init_schema(conn)
        conn.executemany(
            "INSERT INTO filing_index VALUES (?, ?, '10-Q', 'Co', ?, ?, ?, 1, ?, ?, "
            "'edgar', 'filing')",
            [
                (
                    f"{n:010d}",
                    f"{n:010d}-26-{k:06d}",
                    date(2026, 1 + k, 10),
                    datetime(2026, 1 + k, 10, 21, tzinfo=UTC),
                    date(2026, 1 + k, 10),
                    datetime(2026, 1 + k, 11, 3, tzinfo=UTC),
                    datetime(2026, 1 + k, 11, 3, tzinfo=UTC),
                )
                for n in range(1, ciks + 1)
                for k in range(3)
            ],
        )
    return settings


def _reader(settings: Settings) -> work_units.Connect:
    return lambda: open_read_only(settings)


def test_the_scan_reads_in_cik_slices_each_on_its_own_short_connection(tmp_path: Path) -> None:
    settings = _store(tmp_path, 50)
    opened: list[int] = []

    @contextmanager
    def counted() -> Iterator[duckdb.DuckDBPyConnection]:
        opened.append(1)
        with open_read_only(settings) as conn:
            yield conn

    clock = ScanClock(NOW, date(2026, 3, 31))
    result = work_units.scan_index(counted, clock, slice_ciks=7)
    assert len(result.signals) == 50
    assert len(opened) == 1 + 8  # the CIK list, then ceil(50 / 7) slices
    assert len(result.read_holds) == len(opened)
    assert max(result.read_holds) < 5.0  # req 7: each read hold under 5 s
    whole = work_units.scan_index(_reader(settings), clock, slice_ciks=10_000)
    assert whole.signals == result.signals
    signal = result.signals["0000000001"]
    assert (signal.settled_rows, signal.known_rows, signal.lag_rows) == (3, 3, 0)


def test_the_scan_loads_no_filing_index_row_into_python(tmp_path: Path) -> None:
    """One aggregate per CIK comes back, never the rows: 50 CIKs of 3 rows each."""
    settings = _store(tmp_path, 50)
    fetched: list[int] = []

    @contextmanager
    def watched() -> Iterator[Any]:
        with open_read_only(settings) as conn:

            class Proxy:
                def execute(self, sql: str, params: Any = None) -> Any:
                    cursor = conn.execute(sql, params) if params is not None else conn.execute(sql)
                    rows = cursor.fetchall()
                    fetched.append(len(rows))

                    class Rows:
                        def fetchall(self) -> list[Any]:
                            return rows

                    return Rows()

            yield Proxy()

    work_units.scan_index(watched, ScanClock(NOW, None), slice_ciks=25)  # type: ignore[arg-type]
    assert sum(fetched) <= 50 + 50 + 2  # the CIK list and one aggregate per CIK


def test_the_scan_reads_only_named_ciks(tmp_path: Path) -> None:
    settings = _store(tmp_path, 10)
    result = work_units.scan_index(
        _reader(settings), ScanClock(NOW, None), ciks={"0000000002", "0000000009"}
    )
    assert set(result.signals) == {"0000000002", "0000000009"}


#: A wide store for #4083: CIKs 1..WIDE_CIKS, WIDE_ROWS index rows each (200k rows).
WIDE_CIKS, WIDE_ROWS = 20_000, 10


def wide_store(path: Path, **overrides: Any) -> Settings:
    """A `filing_index` with 200k rows over 20k CIKs, written in one statement."""
    settings = Settings(
        _env_file=None, store={"path": str(path), "lock_retry_seconds": 1}, **overrides
    )
    with open_for_write(settings) as conn:
        schema.init_schema(conn)
        conn.execute(
            "INSERT INTO filing_index SELECT lpad(CAST(c AS VARCHAR), 10, '0'), "
            "lpad(CAST(c AS VARCHAR), 10, '0') || '-26-' || lpad(CAST(k AS VARCHAR), 6, '0'), "
            "'10-Q', 'Co', DATE '2026-01-10', TIMESTAMPTZ '2026-01-10 21:00:00+00', "
            "DATE '2026-01-10', 1, TIMESTAMPTZ '2026-01-11 03:00:00+00', "
            "TIMESTAMPTZ '2026-01-11 03:00:00+00', 'edgar', 'filing' "
            "FROM range(1, ?) t(c), range(?) s(k)",
            [WIDE_CIKS + 1, WIDE_ROWS],
        )
    return settings


def test_a_batch_spanning_distant_ciks_reads_only_its_own_rows_under_the_cap(
    tmp_path: Path,
) -> None:
    """#4083: a priority-ordered batch spans the whole CIK space. Its scan reads its
    own CIKs' rows, never a CIK range covering nearly all of `filing_index`, so its
    per-CIK aggregate fits a memory cap the whole table's aggregate does not."""
    settings = wide_store(tmp_path / "wide.duckdb")
    batch = {f"{1:010d}", f"{WIDE_CIKS // 2:010d}", f"{WIDE_CIKS:010d}"}

    @contextmanager
    def capped() -> Iterator[duckdb.DuckDBPyConnection]:
        with open_read_only(settings) as conn:
            work_units.configure_budget(conn, memory_limit="16MB", threads=1, temp_limit="1GB")
            yield conn

    with capped() as conn, pytest.raises(duckdb.OutOfMemoryException):
        # The control: the per-CIK aggregate over the whole table does not fit the cap.
        conn.execute(
            work_units._INDEX_SLICE_SQL,
            [date.min, NOW, NOW, f"{1:010d}", f"{WIDE_CIKS:010d}"],
        ).fetchall()
    clock = ScanClock(NOW, date(2026, 3, 31))
    result = work_units.scan_index(capped, clock, ciks=batch)
    assert set(result.signals) == batch
    whole = work_units.scan_index(_reader(settings), clock, ciks=batch)
    assert result.signals == whole.signals
    assert result.signals[f"{1:010d}"].known_rows == WIDE_ROWS


def test_a_named_cik_scan_slices_the_list_and_skips_absent_ciks(tmp_path: Path) -> None:
    """With `ciks`, each slice of the sorted list is one connection, and a CIK with no
    index row has no signal (as the full scan has none for it). Name changes and
    sightings are read by the same list."""
    settings = _store(tmp_path, 10)
    at = datetime(2026, 2, 1, tzinfo=UTC)
    with open_for_write(settings) as conn:
        for n in (2, 3, 9):
            conn.execute(
                "INSERT INTO symbol_changes (security_id, old_symbol, new_symbol, old_cusip, "
                "new_cusip, process_date, known_at, ingested_at, source, provenance) "
                "VALUES (?, 'A', 'B', 'x', 'y', DATE '2026-01-30', ?, ?, 'alpaca', 'action')",
                [f"{n:010d}-01", at, at],
            )
            conn.execute(
                "INSERT INTO snapshot_sightings VALUES (?, 'T', 'NYSE', ?, ?)",
                [f"{n:010d}", at, at],
            )
    opened: list[int] = []

    @contextmanager
    def counted() -> Iterator[duckdb.DuckDBPyConnection]:
        opened.append(1)
        with open_read_only(settings) as conn:
            yield conn

    named = {f"{n:010d}" for n in (1, 3, 5, 7, 9)} | {"0000000099"}
    clock = ScanClock(NOW, date(2026, 3, 31))
    result = work_units.scan_index(counted, clock, ciks=named, slice_ciks=2)
    full = work_units.scan_index(_reader(settings), clock).signals
    assert result.signals == {cik: full[cik] for cik in named if cik in full}
    assert result.signals["0000000003"].symbol_changes_known == 1
    assert result.signals["0000000003"].sightings[0] == 1
    assert result.signals["0000000005"].sightings == (0, None)
    assert len(opened) == 3  # ceil(6 / 2) slices, no whole-table CIK list
    assert len(result.read_holds) == len(opened)


def _predicted_tables(ciks: int) -> duckdb.DuckDBPyConnection:
    """The three tables `predicted_rows` counts, with only the columns it reads: CIK
    n has n `filing_index` rows, n % 3 `statement_facts` rows, and n % 4 `facts` rows
    over two share classes; CIKs 1-5 of each table also hold rows of other CIKs."""
    conn = duckdb.connect()
    conn.execute("CREATE TABLE facts (security_id VARCHAR)")
    conn.execute("CREATE TABLE statement_facts (cik VARCHAR)")
    conn.execute("CREATE TABLE filing_index (cik VARCHAR)")
    for n in range(1, ciks + 1):
        cik = f"{n:010d}"
        conn.executemany("INSERT INTO filing_index VALUES (?)", [(cik,)] * n)
        if n % 3:
            conn.executemany("INSERT INTO statement_facts VALUES (?)", [(cik,)] * (n % 3))
        for k in range(n % 4):
            conn.execute("INSERT INTO facts VALUES (?)", [f"{cik}:{'AB'[k % 2]}"])
    return conn


def test_predicted_rows_equal_the_per_cik_counts_of_the_three_tables() -> None:
    conn = _predicted_tables(40)
    wanted = [f"{n:010d}" for n in range(3, 41, 2)] + ["0000099999"]
    got = work_units.predicted_rows(conn, wanted)
    expected = {f"{n:010d}": n + n % 3 + n % 4 for n in range(3, 41, 2)} | {"0000099999": 0}
    assert got == expected
    assert work_units.predicted_rows(conn, []) == {}


def test_predicted_rows_is_one_grouped_read_per_table_with_no_cik_list_parameter() -> None:
    """#4075: a `list_contains($ciks, ...)` filter cannot prune, so each slice re-read
    every table (2.4 s x 170 slices on the 340k-CIK store). The read is one grouped
    pass per table whatever the number of CIKs asked for, and no statement carries
    the CIK list."""
    conn = _predicted_tables(30)
    executed: list[tuple[str, Any]] = []

    class Watched:
        def execute(self, sql: str, params: Any = None) -> Any:
            executed.append((sql, params))
            return conn.execute(sql, params) if params is not None else conn.execute(sql)

    every = [f"{n:010d}" for n in range(1, 31)]
    whole = work_units.predicted_rows(Watched(), every)  # type: ignore[arg-type]
    calls = len(executed)
    assert 1 <= calls <= 3
    sliced: dict[str, int] = {}
    for i in range(0, len(every), 7):
        sliced.update(work_units.predicted_rows(conn, every[i : i + 7]))
    assert whole == sliced
    executed.clear()
    work_units.predicted_rows(Watched(), every[:2])  # type: ignore[arg-type]
    assert len(executed) == calls
    for sql, params in executed:
        assert "list_contains" not in sql
        assert not params


# --- input digests and propagation ----------------------------------------------------

_SIGNAL = IndexSignal("m" * 32, 2, 3, 0, datetime(2026, 3, 11, 3, tzinfo=UTC))


def _digests(signal: IndexSignal = _SIGNAL, **inputs: Any) -> dict[str, str]:
    out = work_units.input_digests(
        {"0000000001": signal}, {"0000000001": CikInputs(**inputs)}, ScanClock(NOW, None)
    )
    return {stage: out[stage]["0000000001"] for stage in PER_CIK_STAGES}


def _moved(a: dict[str, str], b: dict[str, str]) -> set[str]:
    return {stage for stage in a if a[stage] != b[stage]}


def test_a_master_input_moves_every_per_cik_stage() -> None:
    base = _digests()
    everything = set(PER_CIK_STAGES)
    assert _moved(base, _digests(replace(_SIGNAL, rows_md5="n" * 32))) == everything
    assert _moved(base, _digests(replace(_SIGNAL, settled_rows=3))) == everything
    assert _moved(base, _digests(replace(_SIGNAL, known_rows=4))) == everything
    assert _moved(base, _digests(replace(_SIGNAL, symbol_changes_known=1))) == everything
    assert _moved(base, _digests(replace(_SIGNAL, sightings=(1, 5)))) == everything
    assert (
        _moved(
            _digests(replace(_SIGNAL, sightings=(1, 5))),
            _digests(replace(_SIGNAL, sightings=(2, 9))),
        )
        == everything
    )
    assert _moved(base, _digests(snapshot=frozenset({("ABC", "NYSE")}))) == everything
    assert _moved(base, _digests(per_name=frozenset({("master.chains", "e", "v")}))) == everything
    assert _moved(base, _digests(failures=frozenset({("a-1", False, False)}))) == everything
    assert _moved(base, _digests(unread_reached=True)) == everything


def test_a_cache_file_moves_only_the_stages_that_read_it(tmp_path: Path) -> None:
    paths = {
        name: tmp_path / f"{name}.json" for name in ("submissions", "stamps", "facts", "statements")
    }
    for path in paths.values():
        path.write_text("{}")
    base = _digests(caches=paths)
    import os

    def bump(name: str) -> dict[str, str]:
        info = paths[name].stat()
        os.utime(paths[name], ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
        return _digests(caches=paths)

    after_facts = bump("facts")
    assert _moved(base, after_facts) == {"facts"}
    after_statements = bump("statements")
    assert _moved(after_facts, after_statements) == {"statements"}
    assert _moved(after_statements, bump("stamps")) == set(PER_CIK_STAGES)  # a master input
    latest = _digests(caches=paths)
    assert _moved(latest, _digests(caches=paths, bulk_member=(123, 456))) == {"facts"}


def test_cross_input_digest_moves_with_master_and_facts_digests() -> None:
    master, facts = {"0000000001": "a" * 16}, {"0000000001": "b" * 16}
    base = work_units.cross_input_digest(master, facts)
    assert work_units.cross_input_digest({"0000000001": "c" * 16}, facts) != base
    assert work_units.cross_input_digest(master, {"0000000001": "c" * 16}) != base
    assert work_units.cross_input_digest(dict(master), dict(facts)) == base


# --- unit_status, complete_ciks, census -----------------------------------------------


def test_half_the_facts_units_pending_leaves_exactly_the_other_half_complete() -> None:
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    ciks = [f"{n:010d}" for n in range(1, 11)]
    digests = {
        stage: {cik: f"{stage[:1]}{cik[-1]}" * 8 for cik in ciks} for stage in PER_CIK_STAGES
    }
    rules = {stage: "r" * 16 for stage in PER_CIK_STAGES}
    rows = [
        _row(
            stage="master", unit_key=cik, input_digest=digests["master"][cik], rules_digest="r" * 16
        )
        for cik in ciks
    ] + [
        _row(stage="facts", unit_key=cik, input_digest=digests["facts"][cik], rules_digest="r" * 16)
        for cik in ciks[:5]
    ]
    work_units.record_units(conn, rows)
    complete = work_units.complete_ciks(conn, ("master", "facts"), digests, rules, NOW)
    assert complete == frozenset(ciks[:5])
    states = {
        s.key: s.state
        for s in work_units.unit_status(conn, "facts", digests["facts"], "r" * 16, NOW)
    }
    assert {k for k, v in states.items() if v == "pending"} == set(ciks[5:])
    assert work_units.stale_units(conn, "facts", digests["facts"], "r" * 16, NOW) == frozenset(
        ciks[5:]
    )
    assert work_units.census(conn) == {
        "master": {("done", "r" * 16): 10},
        "facts": {("done", "r" * 16): 5},
    }


def test_a_ledger_key_the_scan_no_longer_lists_is_never_current() -> None:
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    work_units.record_units(conn, [_row()])
    [status] = work_units.unit_status(conn, "master", {}, "b" * 16, NOW)
    assert status.state == "stale"


# --- the 100-night scenario: the stale set and the touched set ------------------------


def _per_cik_names(settings: Settings) -> dict[str, frozenset[tuple[str, str, str]]]:
    out: dict[str, set[tuple[str, str, str]]] = {}
    entries = ingest_module._per_name_entries(build_fingerprint(settings).per_name)
    for name, listed in entries.items():
        for label, entry in listed.items():
            for cik in entry.ciks:
                out.setdefault(cik, set()).add((name, label, entry.value))
    return {cik: frozenset(values) for cik, values in out.items()}


def _scan(settings: Settings, source: _SimSource, now: datetime) -> dict[str, dict[str, str]]:
    """The night's per-CIK input digests, gathered the way a batch would: one stat per
    cache file, the snapshot and per-name lists, the failure store, the clock."""
    periods = source._cached_fsn_periods()
    clock = ScanClock(
        now,
        work_units.settled_through(now, settings.edgar.index_settle_days),
        tuple(edgar_source._fsn_period_start(p) for p in periods),
    )
    signals = work_units.scan_index(_reader(settings), clock, slice_ciks=4).signals
    snapshot = ingest_module._snapshot_values(source.companies_snapshot())
    names = _per_cik_names(settings)
    failing: dict[str, set[tuple[str, bool, bool]]] = {}
    store = source._failure_store()
    if store:
        with open_read_only(settings) as conn:
            listed = ingest_module._stored_ciks_of(conn, list(store))
        for accession, entry in store.items():
            quarantined = (
                entry.get("kind") not in ("collision", "transient")
                and int(entry.get("count", 0)) >= settings.edgar.max_filing_failures
            )
            state = (accession, quarantined, bool(entry.get("accepted", False)))
            for cik in listed.get(accession, set()) | {accession[:10]}:
                failing.setdefault(cik, set()).add(state)
    inputs = {
        cik: CikInputs(
            caches={
                "stamps": source._stamps_path(cik),
                "facts": source._cache
                / "facts"
                / f"v{edgar_source.PARSER_VERSION}"
                / f"{cik}.json",
                "statements": source._statement_cache_path(cik),
            },
            snapshot=snapshot.get(cik, frozenset()),
            per_name=names.get(cik, frozenset()),
            failures=frozenset(failing.get(cik, ())),
        )
        for cik in signals
    }
    return work_units.input_digests(signals, inputs, clock)


def _retry_ciks(settings: Settings, source: _SimSource, ciks: frozenset[str]) -> set[str]:
    """CIKs a writer marks `RETRY_DIGEST` after its build: an incomplete cache, a live
    unquarantined failure, an incomplete filename fetch, an unread-run count at the
    SGML fallback threshold, a `master.chains` CIK (#2629's every-night rules)."""
    facts, statements = ingest_module._cache_completeness(source, ciks)
    retry = {cik for cik, done in facts.items() if not done}
    retry |= {cik for cik, done in statements.items() if not done}
    for accession, entry in source._failure_store().items():
        if int(entry.get("count", 0)) < settings.edgar.max_filing_failures:
            retry.add(accession[:10])
            with open_read_only(settings) as conn:
                retry |= ingest_module._stored_ciks_of(conn, [accession])[accession]
    retry |= set(source.filename_incomplete_ciks)
    retry |= {
        cik
        for cik, count in source._unread_runs().items()
        if count >= settings.edgar.stamp_sgml_fallback_runs
    }
    for chain in settings.master.chains:
        retry.update(re.findall(r"(?<!\d)\d{10}(?!\d)", chain))
    return retry


@dataclass
class _Nights:
    touched: dict[date, frozenset[str]] = field(default_factory=dict)
    rotation: dict[date, frozenset[str]] = field(default_factory=dict)
    stale: dict[date, frozenset[str]] = field(default_factory=dict)
    pending: dict[date, frozenset[str]] = field(default_factory=dict)
    #: `_touched_for_index` alone: the input-change rules, before the sightings rule.
    index_touched: dict[date, frozenset[str]] = field(default_factory=dict)
    seconds: float = 0.0


@pytest.fixture(scope="module")
def hundred_nights(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Nights]:
    scenario = _load(json.loads(SCENARIO.read_text()))
    sec = scenario.sec
    base = _settings(tmp_path_factory.mktemp("units-nights"), "incremental", scenario.first_year)
    nights = _Nights()
    touched_for_index = ingest_module._touched_for_index

    pending_snapshot = ingest_module._pending_snapshot_ciks

    def record(*args: Any, **kwargs: Any) -> Any:
        touched, rotation = touched_for_index(*args, **kwargs)
        day = sec.now.astimezone(EASTERN).date()
        nights.touched[day], nights.rotation[day] = touched, rotation
        nights.index_touched[day] = touched
        return touched, rotation

    def record_pending(*args: Any, **kwargs: Any) -> frozenset[str]:
        """The nightly's touched set also takes the unconfirmed snapshot sightings."""
        pending = pending_snapshot(*args, **kwargs)
        day = sec.now.astimezone(EASTERN).date()
        nights.touched[day] = nights.touched.get(day, frozenset()) | pending
        nights.rotation[day] = nights.rotation.get(day, frozenset()) - pending
        nights.pending[day] = pending
        return pending

    started = time.monotonic()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ingest_module, "_touched_for_index", record)
        patch.setattr(ingest_module, "_pending_snapshot_ciks", record_pending)
        for number, night in enumerate(scenario.nights):
            sec.now = _night(night)
            settings = base
            if night >= scenario.chain_night:
                settings = _with_chain(settings, scenario.chain_entry)
            gap = scenario.key_off[0] <= night <= scenario.key_off[1]
            _ingest(_with(settings, incremental_index=not gap), sec, rebuild=number == 0)
            source = _SimSource(settings, sec)
            try:
                now = sec.now
                digests = _scan(settings, source, now)
                rules = work_units.stage_rules_digests(settings)
                if night in nights.touched:
                    with open_read_only(settings) as conn:
                        nights.stale[night] = frozenset().union(
                            *(
                                work_units.stale_units(conn, s, digests[s], rules[s], now)
                                for s in PER_CIK_STAGES
                            )
                        )
                retry = _retry_ciks(settings, source, frozenset(digests["master"]))
            finally:
                source.close()
            if gap:
                # The key-off nights are no incremental runs, so the touched set's base
                # (the last successful incremental run) does not move; neither does the
                # ledger, so both compare against the same night.
                continue
            # The ledger as if every stale unit were rebuilt tonight (DP5's writer).
            rows = [
                UnitRow(
                    stage,
                    cik,
                    RETRY_DIGEST if cik in retry else digest,
                    rules[stage],
                    "done",
                    0,
                    f"night-{number}",
                    now,
                )
                for stage in PER_CIK_STAGES
                for cik, digest in digests[stage].items()
            ]
            with open_for_write(settings) as conn:
                work_units.record_units(conn, rows)
    nights.seconds = time.monotonic() - started
    yield nights


def test_the_stale_set_contains_every_touched_cik_every_night(hundred_nights: _Nights) -> None:
    """Spec "The scan never misses work": stale ⊇ touched_ciks(), every night."""
    assert len(hundred_nights.stale) >= 80  # every incremental night but the seed and gap
    missed = {
        night: sorted(hundred_nights.touched[night] - stale)
        for night, stale in hundred_nights.stale.items()
        if hundred_nights.touched[night] - stale
    }
    assert missed == {}
    assert any(hundred_nights.touched[night] for night in hundred_nights.stale)
    # The unconfirmed-sighting rule (#2295) fires on the scenario's nights, so it is
    # checked, not assumed.
    assert sum(1 for night in hundred_nights.stale if hundred_nights.pending.get(night)) >= 10


def test_a_no_change_night_is_stale_only_inside_touched_and_rotation(
    hundred_nights: _Nights,
) -> None:
    """No input changed: `_touched_for_index` is empty (an unconfirmed sighting may still
    re-touch its CIK, which is in the touched set the stale set is compared with)."""
    quiet = [night for night, touched in hundred_nights.index_touched.items() if not touched]
    assert len(quiet) >= 30
    assert date(2025, 11, 29) in quiet
    extra = {
        night: sorted(
            hundred_nights.stale[night]
            - hundred_nights.touched[night]
            - hundred_nights.rotation[night]
        )
        for night in quiet
        if night in hundred_nights.stale
    }
    assert {night: ciks for night, ciks in extra.items() if ciks} == {}
