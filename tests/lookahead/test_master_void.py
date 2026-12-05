"""T425 (#4024, #3526 option A): `master-retract --apply` voids a never-true master row
for every T.

A fixture shaped as #826 found it: a false successor `securities` and `listings` row
known at 2019-05-01, which the current rules never derive. After the apply:

- no as-of read at any `t` returns the row, before its `known_at` or after the run;
- a read of the full store at `t` equals a read of the store truncated to `t`, on both
  sides of the row's `known_at` (the void adds no knowledge a read can lean on);
- nothing is deleted outright: `repair restore` puts the row back with its original
  `known_at`, and a read before that `known_at` still lacks it.
"""

from __future__ import annotations

import shutil
from datetime import UTC, date, datetime
from pathlib import Path

import duckdb
import polars as pl
from test_retract import (
    AFTER,
    CHECK,
    FALSE_ID,
    FALSE_KNOWN,
    INGEST,
    RETRACT_AT,
    _apply,
    _read,
    store,  # noqa: F401  (the fixture)
)

from lookahead.harness import TruncatedStore
from tradepartner.config import Settings
from tradepartner.repair_restore import repair_restore
from tradepartner.store import registry, reproduce
from tradepartner.store.asof import listings_as_of
from tradepartner.store.db import open_for_write
from tradepartner.store.master import securities_as_of

LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)
#: Before the row's `known_at`, at it, between it and the run, at the run, after it.
PROBES = [INGEST.replace(month=1), FALSE_KNOWN, CHECK, RETRACT_AT, AFTER, LONG_AGO]
RESTORE_REL = "restore-test"


def _reads(conn: duckdb.DuckDBPyConnection, t: datetime) -> tuple[pl.DataFrame, pl.DataFrame]:
    return listings_as_of(conn, t), securities_as_of(conn, t)


def test_a_voided_listing_is_absent_at_every_t(store: Settings) -> None:  # noqa: F811
    with _read(store) as conn:  # the defect: the false row is live before the run
        assert FALSE_ID in listings_as_of(conn, AFTER)["security_id"].to_list()
    _apply(store, RETRACT_AT)
    with _read(store) as conn:
        for t in PROBES:
            listed, known = _reads(conn, t)
            assert FALSE_ID not in listed["security_id"].to_list(), t
            assert FALSE_ID not in known["security_id"].to_list(), t


def test_a_read_of_the_full_store_equals_a_read_of_the_store_truncated_to_t(
    store: Settings,  # noqa: F811
) -> None:
    _apply(store, RETRACT_AT)
    with _read(store) as conn:
        truncated = TruncatedStore(conn)
        try:
            for t in PROBES:
                full = _reads(conn, t)
                cut = _reads(truncated.at(t), t)
                assert full[0].to_dicts() == cut[0].to_dicts(), t
                assert full[1].to_dicts() == cut[1].to_dicts(), t
        finally:
            truncated.close()


def test_repair_restore_puts_the_row_back_with_its_original_known_at(
    store: Settings,  # noqa: F811
) -> None:
    _apply(store, RETRACT_AT)
    with open_for_write(store) as conn:
        registry.close_data_release(
            conn, name="retract-test", sessions_from=date(2019, 5, 1), sessions_to=date(2019, 7, 3)
        )
        registry.open_data_release(
            conn, conn, name=RESTORE_REL, backup_path="b2.duckdb", reason="#4024"
        )
    clock = datetime(2019, 8, 1, tzinfo=UTC)
    dry = repair_restore(
        store, release=RESTORE_REL, from_release="retract-test", dry_run=True, clock=lambda: clock
    )
    assert len(dry.rows) == 2
    repair_restore(
        store,
        release=RESTORE_REL,
        from_release="retract-test",
        expect=len(dry.rows),
        clock=lambda: clock,
    )
    with _read(store) as conn:
        listed, known = _reads(conn, LONG_AGO)
        assert FALSE_ID in listed["security_id"].to_list()
        assert FALSE_ID in known["security_id"].to_list()
        before_listed, before_known = _reads(conn, FALSE_KNOWN.replace(day=30, month=4))
        assert FALSE_ID not in before_listed["security_id"].to_list()
        assert FALSE_ID not in before_known["security_id"].to_list()
        stamps = conn.execute(
            "SELECT known_at FROM securities WHERE security_id = ?", [FALSE_ID]
        ).fetchall()
        assert stamps == [(FALSE_KNOWN,)]
        counts = conn.execute("SELECT count(restored_at), count(*) FROM retracted_rows")
        assert counts.fetchone() == (2, 2)


def test_a_trial_started_before_the_void_gets_the_row_back_on_its_reproduction_copy(
    store: Settings,  # noqa: F811
    tmp_path: Path,
) -> None:
    _apply(store, RETRACT_AT)
    copy = tmp_path / "copy.duckdb"
    shutil.copy(store.store.path, copy)
    trial = reproduce.TrialFacts(
        trial_id=1,
        hypothesis_id=1,
        kind="in_sample",
        started_at=CHECK,
        start_session=date(2019, 5, 1),
        end_session=date(2019, 6, 28),
        data_cutoff=CHECK,
        store_max_ingested_at=CHECK,
        data_vintage=None,
        code_tree_sha256=None,
        synthetic=False,
        status=None,
    )
    with duckdb.connect(str(copy)) as conn:
        summary = reproduce.restore_for_trial(conn, trial)
        assert summary.reinserted == 2
        listed, known = _reads(conn, AFTER)
        assert FALSE_ID in listed["security_id"].to_list()
        assert FALSE_ID in known["security_id"].to_list()
